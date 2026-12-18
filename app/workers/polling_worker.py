"""
Polling Worker - Chạy nền, poll Pancake API mỗi POLLING_INTERVAL giây
Dùng khi không cấu hình webhook hoặc webhook không hoạt động
"""
import asyncio
from collections import OrderedDict
import json
import logging
import re
import time
from datetime import datetime
from typing import Optional
from app.config import get_settings
from app.database import AsyncSessionLocal
from app.license import verify_license, _PUBLIC_KEY_B64
from app.services.pancake_inbox import pancake_inbox, PancakeAPIError
from app.services.conversation_service import conversation_service

logger = logging.getLogger(__name__)
settings = get_settings()

# Lưu ID tin nhắn đã xử lý (tránh xử lý trùng, tự loại mục cũ nhất để không tràn RAM & không xóa trắng đột ngột)
_MAX_PROCESSED_IDS = 5000
_MAX_CONV_TRACK = 3000
_processed_message_ids: OrderedDict[str, None] = OrderedDict()
_last_conversation_check: OrderedDict[str, str] = OrderedDict()  # conv_id → last_msg_id
_conv_seen_map: OrderedDict[str, bool] = OrderedDict()  # conv_id → seen status from Pancake


def _mark_processed_id(msg_id: str) -> None:
    if msg_id in _processed_message_ids:
        _processed_message_ids.move_to_end(msg_id)
    else:
        _processed_message_ids[msg_id] = None
        while len(_processed_message_ids) > _MAX_PROCESSED_IDS:
            _processed_message_ids.popitem(last=False)


def _set_bounded(store: OrderedDict, key: str, value, max_size: int = _MAX_CONV_TRACK) -> None:
    store[key] = value
    store.move_to_end(key)
    while len(store) > max_size:
        store.popitem(last=False)


def _is_ad_or_system_card(
    parsed: dict,
    raw_msg: dict,
    has_ad_or_private_reply_context: bool = False,
) -> bool:
    """Nhận diện Card quảng cáo (Ad ID / post_attachments) hoặc thông báo/tin chào Botcake/Page để không coi nhầm là nhân viên."""
    if parsed.get("sender_type") == "customer":
        return False

    msg_content = (parsed.get("message") or "").strip()
    low_c = msg_content.lower()
    if (
        "đã trả lời một quảng cáo" in low_c
        or "replied to an ad" in low_c
        or "ຕອບກັບໂຄສະນາ" in low_c
        or "ตอบกลับโฆษณา" in low_c
        or "bạn đang phản hồi bình luận của người dùng" in low_c
        or "you are replying to a user's comment" in low_c
        or "คุณกำลังตอบกลับความคิดเห็น" in low_c
    ):
        return True
    att_text = (parsed.get("attachment_text") or "").strip()
    if not msg_content and att_text and isinstance(raw_msg, dict):
        if raw_msg.get("ad_id") or raw_msg.get("post_attachments"):
            return True
        for att in (raw_msg.get("attachments") or []):
            if not isinstance(att, dict):
                continue
            att_type = str(att.get("type") or "").strip().lower()
            if (
                att_type in ("post", "ad", "referral", "template", "replied_ad")
                or bool(att.get("ad_id"))
                or bool(att.get("post_attachments"))
                or bool(att.get("post"))
                or bool(att.get("comment"))
                or bool(att.get("description"))
                or bool(att.get("caption"))
            ):
                return True

    # Lời chào tự động của Page / Botcake (không chứa báo giá sản phẩm)
    if msg_content and len(msg_content) < 120:
        has_price_or_tag = bool(
            re.search(r"\d+[.,]000|ກີບ|\bkip\b", msg_content, re.IGNORECASE)
            or "HV0" in msg_content.upper()
        )
        if not has_price_or_tag:
            if isinstance(raw_msg, dict):
                from_obj = raw_msg.get("from") if isinstance(raw_msg.get("from"), dict) else {}
                meta_str = " ".join([
                    str(raw_msg.get("source") or ""),
                    str(raw_msg.get("app_name") or ""),
                    str(raw_msg.get("sender_type") or ""),
                    str(from_obj.get("name") or ""),
                    str(from_obj.get("admin_name") or ""),
                ]).lower()
                if raw_msg.get("is_botcake") or "botcake" in meta_str:
                    return True
            if any(
                kw in low_c
                for kw in (
                    "dmt53",
                    "ສະແດງຄວາມຍິນດີ",
                    "ລູກຄ້າໂຊກດີ",
                    "ຊ່ວຍຫຍັງທ່ານໄດ້ແດ່",
                    "ຊ່ວຍຫຍັງໄດ້ແດ່",
                    "giúp gì cho bạn",
                    "có thể giúp gì",
                    "ช่วยอะไรคุณได้บ้าง",
                    "มีอะไรให้ช่วย",
                )
            ):
                return True
            if (
                has_ad_or_private_reply_context
                and len(msg_content) <= 80
                and "?" not in msg_content
                and any(
                    low_c.startswith(p)
                    for p in ("ສະບາຍດີ", "chào ", "xin chào", "hello")
                )
            ):
                return True
    return False


def _parse_iso_dt_naive(val: object) -> Optional[datetime]:
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            from datetime import timezone
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _extract_activity_post_for_private_reply(
    msg_data: dict, messages: list[dict]
) -> Optional[str]:
    """
    Khi Pancake chưa kịp gắn `attachments` lên tin Botcake Private Reply nhưng trong `msg_data['activities']`
    đã có nội dung bài viết (Reel/Post kèm ID khớp hoặc mới nhất trong 24h), trích xuất CONTENT bài viết đó.
    """
    activities = [
        act for act in (msg_data.get("activities") or [])
        if isinstance(act, dict) and isinstance(act.get("message"), str) and act["message"].strip()
    ]
    if not activities:
        return None

    notice_text = ""
    ref_time_str = ""
    for m in reversed(messages):
        if not isinstance(m, dict):
            continue
        raw_txt = str(m.get("original_message") or m.get("message") or "")
        low_txt = raw_txt.lower()
        if (
            "bạn đang phản hồi bình luận" in low_txt
            or "you are replying to a user's comment" in low_txt
            or "คุณกำลังตอบกลับความคิดเห็น" in low_txt
        ):
            notice_text = raw_txt
            ref_time_str = str(m.get("inserted_at") or m.get("created_at") or "")
            break
        from_obj = m.get("from") if isinstance(m.get("from"), dict) else {}
        if not ref_time_str and (
            m.get("is_botcake")
            or "botcake" in str(from_obj.get("admin_name") or "").lower()
            or "botcake" in str(m.get("source") or "").lower()
        ):
            ref_time_str = str(m.get("inserted_at") or m.get("created_at") or "")

    # Priority 1: Khớp đúng ID bài viết/Reel từ thông báo Private Reply (VD: facebook.com/reel/1433973065001019)
    extracted_ids = set(
        re.findall(r"(?:reel|videos|posts|story_fbid=)[/=]?(\d{8,})", notice_text)
    )
    if extracted_ids:
        for act in activities:
            act_att = act.get("attachments") if isinstance(act.get("attachments"), dict) else {}
            target_obj = act_att.get("target") if isinstance(act_att.get("target"), dict) else {}
            candidates = [str(act.get("id") or ""), str(target_obj.get("id") or ""), str(target_obj.get("url") or "")]
            for x in (act_att.get("ids") or []):
                candidates.append(str(x))
            if any(pid in c for pid in extracted_ids for c in candidates if c):
                return act["message"].strip()

    # Priority 2: Fallback lấy activity mới nhất nếu cùng khung thời gian trong 24h với tin Private Reply
    ref_dt = _parse_iso_dt_naive(ref_time_str)
    sorted_acts = sorted(activities, key=lambda a: str(a.get("inserted_at") or ""), reverse=True)
    for act in sorted_acts:
        act_dt = _parse_iso_dt_naive(act.get("inserted_at"))
        if ref_dt is not None and act_dt is not None:
            if abs((ref_dt - act_dt).total_seconds()) > 86400:
                continue
        return act["message"].strip()
    return None


class PollingWorker:
    def __init__(self):
        self._running = False
        self._task: asyncio.Task = None
        self._initial_sync_done = False
        self._started_at: datetime = None
        self._page_error_counts: dict[str, int] = {}
        self._page_backoff_until: dict[str, float] = {}
        self._last_followup_run: float = 0.0
        self._last_comment_run: float = 0.0

    async def start(self):
        """Khởi động polling worker"""
        if self._running:
            return
        self._running = True
        self._started_at = datetime.utcnow()
        self._task = asyncio.create_task(self._poll_loop())
        logger.info(f"🔄 Polling worker started (interval={settings.POLLING_INTERVAL}s)")

    async def stop(self):
        """Dừng polling worker"""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("⏹️ Polling worker stopped")

    async def _poll_loop(self):
        """Vòng lặp chính"""
        consecutive_errors = 0
        last_lic_check = time.monotonic()
        while self._running:
            if time.monotonic() - last_lic_check >= 1800:
                last_lic_check = time.monotonic()
                if _PUBLIC_KEY_B64 != "PEtySk9WG22QeFbQ7qzKVwPwICy7SANdi/BkOG5OUX4=":
                    self._running = False
                    break
                lic_ok, lic_msg, _ = verify_license(settings.LICENSE_KEY)
                if not lic_ok:
                    logger.error(f"🔒 {lic_msg} → Tự động dừng bot.")
                    self._running = False
                    break
            try:
                await self._poll_once()
                consecutive_errors = 0
            except PancakeAPIError as e:
                consecutive_errors += 1
                wait = min(60, settings.POLLING_INTERVAL * consecutive_errors)
                logger.error(f"Pancake API error (lần {consecutive_errors}): {e} → chờ {wait}s")
                await asyncio.sleep(wait)
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                consecutive_errors += 1
                logger.error(f"Polling unexpected error: {e}", exc_info=True)
                await asyncio.sleep(settings.POLLING_INTERVAL * 2)
                continue

            await asyncio.sleep(settings.POLLING_INTERVAL)

    async def _poll_once(self):
        """Một lần poll: lấy conversations mới → xử lý tin nhắn"""
        if not settings.is_pancake_configured:
            logger.debug("Pancake chưa cấu hình, bỏ qua poll")
            return

        conversations = []
        # Đồng bộ lần đầu lấy tối đa 5 trang; các chu kỳ sau chỉ lấy trang 1 mới nhất để phản hồi nhanh <=3s mà vẫn nhẹ tải Pancake API
        max_pages = 5 if not self._initial_sync_done else 1
        now_mono = time.monotonic()

        for pid, tok in settings.get_pancake_pages():
            backoff_until = self._page_backoff_until.get(pid, 0.0)
            if now_mono < backoff_until:
                logger.debug(f"⏸️ Page {pid} đang tạm giãn nhịp thêm {int(backoff_until - now_mono)}s sau lỗi Pancake")
                continue
            try:
                page_convs = []
                total = 0
                for page_num in range(1, max_pages + 1):
                    data = await pancake_inbox.get_conversations(
                        page=page_num, page_id=pid, access_token=tok
                    )
                    batch = data.get("conversations") or data.get("data") or []
                    total = int(data.get("total") or 0)
                    page_convs.extend(batch)
                    if not batch or (total and len(page_convs) >= total):
                        break
                    await asyncio.sleep(0.2)

                self._page_error_counts[pid] = 0
                self._page_backoff_until.pop(pid, None)

                # Loại bỏ trùng conv_id trước khi sort và cắt top 40
                deduped = []
                seen_page_cids = set()
                for c in page_convs:
                    cid = str(c.get("id") or "")
                    if cid and cid not in seen_page_cids:
                        seen_page_cids.add(cid)
                        deduped.append(c)
                deduped.sort(key=lambda c: str(c.get("updated_at") or ""), reverse=True)
                conversations.extend(deduped[:40])
            except PancakeAPIError as e:
                err_cnt = self._page_error_counts.get(pid, 0) + 1
                self._page_error_counts[pid] = err_cnt
                wait_sec = min(120, 15 * (2 ** (err_cnt - 1)))
                self._page_backoff_until[pid] = time.monotonic() + wait_sec
                logger.error(f"Pancake API error (Page {pid}, lần {err_cnt}): {e} → tạm nghỉ {wait_sec}s")

        # Loại bỏ trùng conv_id nếu có
        unique_convs = []
        seen_cids = set()
        for conv_data in conversations:
            cid = str(conv_data.get("id", ""))
            if cid and cid not in seen_cids:
                seen_cids.add(cid)
                unique_convs.append(conv_data)

        from app.database import engine
        if not self._initial_sync_done or ":memory:" in str(engine.url):
            async with AsyncSessionLocal() as db:
                for conv_data in unique_convs:
                    await self._process_conversation(
                        db, conv_data, sync_only=not self._initial_sync_done
                    )
                if self._initial_sync_done:
                    await self._check_unreplied_conversations(db)
                    from app.services.followup_service import followup_service
                    await followup_service.run_followups(db)
                    from app.services.comment_service import comment_service
                    await comment_service.poll_and_reply_comments(db)
            if not self._initial_sync_done:
                self._initial_sync_done = True
                logger.info(f"✅ Đã đồng bộ {len(unique_convs)} hội thoại gần đây vào Dashboard")
            return

        # Xử lý song song tối đa 8 khách cùng lúc để 5+ khách nhắn đồng thời đều được trả lời trong <=3 giây
        sem = asyncio.Semaphore(8)

        async def _proc_one(cdata: dict):
            async with sem:
                async with AsyncSessionLocal() as task_db:
                    await self._process_conversation(task_db, cdata, sync_only=False)

        if unique_convs:
            results = await asyncio.gather(*(_proc_one(c) for c in unique_convs), return_exceptions=True)
            for res in results:
                if isinstance(res, Exception):
                    logger.error(f"Lỗi xử lý hội thoại song song: {res}")

        async with AsyncSessionLocal() as db:
            await self._check_unreplied_conversations(db)
            now_bg = time.monotonic()
            # Chỉ chạy Follow-up mỗi 60s và Comment Facebook mỗi 30s để vòng lặp 3s trả lời khách luôn siêu nhanh & mượt
            if now_bg - self._last_followup_run >= 60.0:
                self._last_followup_run = now_bg
                from app.services.followup_service import followup_service
                await followup_service.run_followups(db)
            if now_bg - self._last_comment_run >= 30.0:
                self._last_comment_run = now_bg
                from app.services.comment_service import comment_service
                await comment_service.poll_and_reply_comments(db)

    async def _check_unreplied_conversations(self, db):
        """Nếu nhân viên không rep sau STAFF_TAKEOVER_TIMEOUT (mặc định 3 giây), bot tự rep tin khách chưa xử lý"""
        if not self._started_at:
            return
        from sqlalchemy import select
        import re
        from app.models.conversation import Conversation, ConversationStatus, Message, MessageSender
        from app.services.ai_engine import AIEngine
        from app.services.staff_control import staff_control

        from datetime import timedelta
        recent_cutoff = self._started_at - timedelta(minutes=10)
        stmt = select(Conversation).where(
            Conversation.ai_enabled == True,
            Conversation.status.in_([
                ConversationStatus.AI_ACTIVE,
                ConversationStatus.STAFF_ACTIVE,
                ConversationStatus.ESCALATED,
            ]),
            Conversation.last_customer_message_at.is_not(None),
            Conversation.last_customer_message_at >= recent_cutoff,
        )
        convs = (await db.execute(stmt)).scalars().all()
        targets: list[tuple[int, int]] = []
        for conv in convs:
            # Bỏ qua nếu nhân viên hoặc AI đã trả lời sau tin nhắn cuối của khách
            if conv.last_staff_message_at and conv.last_staff_message_at >= conv.last_customer_message_at:
                continue
            if conv.last_ai_message_at and conv.last_ai_message_at >= conv.last_customer_message_at:
                continue

            can_send, _ = await staff_control.can_ai_send(db, conv.pancake_conversation_id)
            if not can_send:
                continue

            # Bắt buộc tin nhắn cuối cùng trong hội thoại (không tính Ad Card SYSTEM) phải là của KHÁCH
            latest_stmt = (
                select(Message)
                .where(
                    Message.conversation_id == conv.id,
                    Message.sender != MessageSender.SYSTEM,
                )
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(1)
            )
            latest_msg = (await db.execute(latest_stmt)).scalar_one_or_none()
            if not latest_msg or latest_msg.sender != MessageSender.CUSTOMER:
                continue
            if latest_msg.processed or (latest_msg.created_at and latest_msg.created_at < recent_cutoff):
                continue

            # Nếu tin nhắn đã có SĐT thì không tự động nhắn lại (để sale xử lý)
            if re.search(AIEngine.PHONE_PATTERN, latest_msg.content or ""):
                continue
            targets.append((conv.id, latest_msg.id))

        if not targets:
            return
        if len(targets) == 1 or (db.bind and ":memory:" in str(db.bind.url)):
            for conv_pk, msg_pk in targets:
                c = await db.get(Conversation, conv_pk)
                m = await db.get(Message, msg_pk)
                if c and m and not m.processed:
                    await conversation_service.reply_to_pending_message(db, c, m)
            return

        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
        session_factory = async_sessionmaker(bind=db.bind, class_=AsyncSession, expire_on_commit=False)
        sem = asyncio.Semaphore(8)

        async def _reply_one(conv_pk: int, msg_pk: int):
            async with sem:
                async with session_factory() as task_db:
                    c = await task_db.get(Conversation, conv_pk)
                    m = await task_db.get(Message, msg_pk)
                    if c and m and not m.processed:
                        await conversation_service.reply_to_pending_message(task_db, c, m)

        results = await asyncio.gather(*(_reply_one(cpk, mpk) for cpk, mpk in targets), return_exceptions=True)
        for res in results:
            if isinstance(res, Exception):
                logger.error(f"Lỗi rep song song unreplied: {res}")

    async def _process_conversation(self, db, conv_data: dict, sync_only: bool = False):
        """Xử lý một conversation: kiểm tra tin nhắn mới"""
        conv_id = str(conv_data.get("id", ""))
        if not conv_id:
            return

        # Bỏ qua hoàn toàn hội thoại BÌNH LUẬN (COMMENT) — chỉ xử lý tin nhắn INBOX (Messenger)
        conv_type = str(conv_data.get("type") or conv_data.get("conversation_type") or "").strip().upper()
        is_comment_conv = (
            "COMMENT" in conv_type
            or (conv_type and conv_type != "INBOX")
            or (conv_type != "INBOX" and (bool(conv_data.get("comment_id")) or bool(conv_data.get("post_id"))))
        )
        from app.models.conversation import Conversation, ConversationStatus, MessageSender
        from sqlalchemy import select
        existing_conv = (
            await db.execute(
                select(Conversation).where(Conversation.pancake_conversation_id == conv_id)
            )
        ).scalar_one_or_none()
        if is_comment_conv:
            if existing_conv and (existing_conv.ai_enabled or existing_conv.status != ConversationStatus.AI_DISABLED):
                existing_conv.ai_enabled = False
                existing_conv.status = ConversationStatus.AI_DISABLED
                await db.commit()
            return

        _set_bounded(_conv_seen_map, conv_id, bool(conv_data.get("seen", False)))

        page_id = str(conv_data.get("page_id") or settings.PANCAKE_PAGE_ID)
        customers = conv_data.get("customers") or []
        customer = (customers[0] if customers else None) or conv_data.get("customer") or conv_data.get("from") or {}
        customer_fb_id = str(customer.get("fb_id") or customer.get("id") or "")
        customer_name = customer.get("name") or "Khách hàng"

        # Tạo/cập nhật conversation vào DB để hiện ngay trên Dashboard
        is_new_conv = existing_conv is None

        conv = await conversation_service.get_or_create_conversation(
            db,
            pancake_conversation_id=conv_id,
            page_id=page_id,
            customer_fb_id=customer_fb_id,
            customer_name=customer_name,
        )
        await db.commit()

        # Chỉ gọi API lấy tin nhắn khi hội thoại có cập nhật mới (tránh 429 Too many requests)
        updated_at_key = str(conv_data.get("updated_at") or "")
        if (
            not sync_only
            and not is_new_conv
            and updated_at_key
            and _last_conversation_check.get(conv_id) == updated_at_key
        ):
            return

        # Lấy tin nhắn mới nhất
        try:
            msg_data = await pancake_inbox.get_conversation_messages(conv_id, limit=20)
        except PancakeAPIError as e:
            logger.warning(f"Lấy tin nhắn conv {conv_id} thất bại: {e}")
            return

        if updated_at_key:
            _set_bounded(_last_conversation_check, conv_id, updated_at_key)

        messages = msg_data.get("messages") or msg_data.get("data") or []
        if not messages:
            return

        # Nếu tin Private Reply Botcake chưa kịp có `attachments` ở lần poll đầu tiên,
        # đối chiếu thêm `msg_data["activities"]` để gắn nội dung bài viết vào tin Botcake/notice (không đụng tin nhân viên thật).
        has_post_in_msgs = any(
            isinstance(m, dict) and conversation_service._extract_post_content(m, "")
            for m in messages
        )
        if not has_post_in_msgs:
            act_post_content = _extract_activity_post_for_private_reply(msg_data, messages)
            if act_post_content:
                target_idx = None
                notice_idx = None
                for idx_m, m_item in enumerate(messages):
                    if not isinstance(m_item, dict):
                        continue
                    from_obj = m_item.get("from") if isinstance(m_item.get("from"), dict) else {}
                    meta_low = " ".join([
                        str(m_item.get("source") or ""),
                        str(m_item.get("app_name") or ""),
                        str(from_obj.get("admin_name") or ""),
                        str(from_obj.get("name") or ""),
                    ]).lower()
                    if m_item.get("is_botcake") or "botcake" in meta_low:
                        target_idx = idx_m
                    raw_m_txt = str(m_item.get("original_message") or m_item.get("message") or "").lower()
                    if (
                        "bạn đang phản hồi bình luận" in raw_m_txt
                        or "you are replying to a user's comment" in raw_m_txt
                        or "คุณกำลังตอบกลับความคิดเห็น" in raw_m_txt
                    ):
                        notice_idx = idx_m
                attach_idx = target_idx if target_idx is not None else notice_idx
                if attach_idx is not None:
                    enriched_msg = dict(messages[attach_idx])
                    existing_atts = list(enriched_msg.get("attachments") or [])
                    existing_atts.append({
                        "type": "post",
                        "post_type": "activity",
                        "comment": {"source": "activity"},
                        "description": act_post_content,
                    })
                    enriched_msg["attachments"] = existing_atts
                    messages = list(messages)
                    messages[attach_idx] = enriched_msg

        # Chỉ chặn luồng BÌNH LUẬN CÔNG KHAI nếu conv_type không phải INBOX và tin nhắn có comment_id/type=COMMENT
        if conv_type != "INBOX":
            for m_item in messages:
                m_type = str(m_item.get("type") or "").strip().upper()
                if m_item.get("comment_id") or "COMMENT" in m_type:
                    conv.ai_enabled = False
                    conv.status = ConversationStatus.AI_DISABLED
                    await db.commit()
                    return

        # Nạp các pancake_message_id đã lưu trong DB của hội thoại này để sau khi restart app KHÔNG BAO GIỜ rep lại tin cũ!
        from app.models.conversation import Message
        existing_msg_ids = set(
            (
                await db.execute(
                    select(Message.pancake_message_id).where(
                        Message.conversation_id == conv.id,
                        Message.pancake_message_id.is_not(None),
                    )
                )
            ).scalars().all()
        )

        # Kiểm tra trước batch hiện tại có Card quảng cáo hoặc ngữ cảnh Private Reply bình luận không
        has_ad_or_pr_context = False
        for m_item in messages:
            if not isinstance(m_item, dict):
                continue
            raw_m_txt = str(
                m_item.get("original_message")
                or m_item.get("message")
                or m_item.get("text")
                or m_item.get("content")
                or ""
            ).lower()
            if (
                "bạn đang phản hồi bình luận của người dùng" in raw_m_txt
                or "you are replying to a user's comment" in raw_m_txt
                or "คุณกำลังตอบกลับความคิดเห็น" in raw_m_txt
                or "đã trả lời một quảng cáo" in raw_m_txt
                or "replied to an ad" in raw_m_txt
                or "ຕອບກັບໂຄສະນາ" in raw_m_txt
                or "ตอบกลับโฆษณา" in raw_m_txt
                or bool(m_item.get("ad_id"))
                or bool(m_item.get("post_attachments"))
            ):
                has_ad_or_pr_context = True
                break
            for att in (m_item.get("attachments") or []):
                if not isinstance(att, dict):
                    continue
                att_type = str(att.get("type") or "").strip().lower()
                if (
                    att_type in ("post", "ad", "referral", "replied_ad")
                    or bool(att.get("ad_id"))
                    or bool(att.get("post_attachments"))
                    or bool(att.get("post"))
                    or bool(att.get("comment"))
                ):
                    has_ad_or_pr_context = True
                    break
            if has_ad_or_pr_context:
                break

        # Parse trước toàn bộ messages để xác định đúng tin nhắn thật cuối cùng (bỏ qua Ad Card / thông báo quảng cáo)
        parsed_items = []
        for idx, msg in enumerate(messages):
            msg_id = str(msg.get("id", ""))
            parsed = pancake_inbox.parse_webhook_payload({
                "conversation": {"id": conv_id, "page_id": page_id},
                "message": msg,
                "sender": msg.get("sender") or msg.get("from") or {},
            })
            msg_content = parsed.get("message") or ""
            att_text = parsed.get("attachment_text") or ""
            is_ad_card = _is_ad_or_system_card(
                parsed, msg, has_ad_or_private_reply_context=has_ad_or_pr_context
            )
            parsed_items.append((idx, msg, msg_id, parsed, msg_content, att_text, is_ad_card))

        effective_last_index = len(messages) - 1
        last_msg_is_from_page = True
        for idx, _msg, _mid, parsed, msg_content, att_text, is_ad_card in reversed(parsed_items):
            if not msg_content and not att_text:
                continue
            if is_ad_card:
                continue
            effective_last_index = idx
            last_msg_is_from_page = parsed.get("sender_type") != "customer"
            break

        had_new_messages = False

        # Bước A: Lưu trước các Card quảng cáo / tin chào Botcake (SYSTEM) vào DB để không khóa AI như nhân viên và có sẵn mã SP cho tin khách
        for idx, msg, msg_id, parsed, msg_content, att_text, is_ad_card in parsed_items:
            if not msg_id:
                continue
            if not msg_content and not att_text:
                _mark_processed_id(msg_id)
                continue
            if msg_id in existing_msg_ids:
                # Nếu lần poll trước Pancake trả `attachments: []` (chưa có mã SP) và lần poll này đã bổ sung `attachments`/`activities`,
                # cập nhật lại `raw_payload` trong DB để kích hoạt Câu trả lời nhanh ngay!
                if is_ad_card and not sync_only and conversation_service._extract_post_content(msg, ""):
                    existing_row = (
                        await db.execute(
                            select(Message)
                            .where(
                                Message.conversation_id == conv.id,
                                Message.pancake_message_id == msg_id,
                            )
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if existing_row is not None and not conversation_service._extract_post_content(
                        existing_row.raw_payload, existing_row.content or ""
                    ):
                        existing_row.raw_payload = json.dumps(msg, ensure_ascii=False)
                        await db.commit()
                        had_new_messages = True
                _mark_processed_id(msg_id)
                continue
            if msg_id in _processed_message_ids:
                continue
            if is_ad_card:
                saved_text = msg_content or f"[Quảng cáo/Đính kèm]: {att_text[:800]}"
                saved_m = await conversation_service.save_message(
                    db, conv, MessageSender.SYSTEM, saved_text,
                    pancake_message_id=msg_id,
                    raw_payload=msg,
                )
                saved_m.processed = True
                await db.commit()
                existing_msg_ids.add(msg_id)
                _mark_processed_id(msg_id)
                had_new_messages = True

        # Bước B: Xử lý các tin nhắn thật còn lại (dùng effective_last_index để Ad Card nằm cuối không che mất tin khách)
        for idx, msg, msg_id, parsed, msg_content, att_text, is_ad_card in parsed_items:
            if is_ad_card or not msg_id or msg_id in _processed_message_ids or msg_id in existing_msg_ids:
                if msg_id and msg_id in existing_msg_ids:
                    _mark_processed_id(msg_id)
                continue

            if not msg_content and not att_text:
                _mark_processed_id(msg_id)
                continue

            saved_text = msg_content or f"[Quảng cáo/Đính kèm]: {att_text[:800]}"
            had_new_messages = True

            is_historical_only = (
                sync_only
                or (is_new_conv and idx < effective_last_index)
                or (idx < effective_last_index and last_msg_is_from_page)
            )
            if is_historical_only:
                sender_enum = {
                    "customer": MessageSender.CUSTOMER,
                    "staff": MessageSender.STAFF,
                }.get(parsed["sender_type"], MessageSender.SYSTEM)
                saved_m = await conversation_service.save_message(
                    db, conv, sender_enum, saved_text,
                    pancake_message_id=msg_id,
                    raw_payload=msg,
                )
                saved_m.processed = True
                await db.commit()
            else:
                await conversation_service.process_incoming_message(
                    db=db,
                    pancake_conversation_id=conv_id,
                    page_id=page_id,
                    message_text=saved_text,
                    sender_type=parsed["sender_type"],
                    sender_name=parsed.get("sender_name"),
                    customer_fb_id=customer_fb_id or parsed.get("customer_fb_id"),
                    pancake_message_id=msg_id,
                    raw_payload=msg,
                    attachment_text=att_text,
                )

            _mark_processed_id(msg_id)

        # Nếu là hội thoại INBOX được mở từ Private Reply bình luận (VD: "Bạn đang phản hồi bình luận..." + bài viết D161/DMT43 + "Botcake: ສະບາຍດີ ..."),
        # kể cả khách mới lẫn khách cũ, tự động gửi ngay Câu trả lời nhanh + ảnh sản phẩm đúng mã bài viết mới nhất!
        if not sync_only and conv.ai_enabled and had_new_messages:
            await conversation_service.maybe_send_private_reply_quick_reply(db, conv)


polling_worker = PollingWorker()
