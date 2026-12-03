"""
Polling Worker - Chạy nền, poll Pancake API mỗi POLLING_INTERVAL giây
Dùng khi không cấu hình webhook hoặc webhook không hoạt động
"""
import asyncio
import logging
import time
from datetime import datetime
from app.config import get_settings
from app.database import AsyncSessionLocal
from app.license import verify_license, _PUBLIC_KEY_B64
from app.services.pancake_inbox import pancake_inbox, PancakeAPIError
from app.services.conversation_service import conversation_service

logger = logging.getLogger(__name__)
settings = get_settings()

# Lưu ID tin nhắn đã xử lý (tránh xử lý trùng)
_processed_message_ids: set[str] = set()
_last_conversation_check: dict[str, str] = {}  # conv_id → last_msg_id
_conv_seen_map: dict[str, bool] = {}  # conv_id → seen status from Pancake
_persistent_follow_sent: set[str] = set()  # conv_ids đã gửi tin bám sát khách


class PollingWorker:
    def __init__(self):
        self._running = False
        self._task: asyncio.Task = None
        self._initial_sync_done = False
        self._started_at: datetime = None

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
        for pid, tok in settings.get_pancake_pages():
            try:
                page_convs = []
                total = 0
                for page_num in range(1, 6):
                    data = await pancake_inbox.get_conversations(
                        page=page_num, page_id=pid, access_token=tok
                    )
                    batch = data.get("conversations") or data.get("data") or []
                    total = int(data.get("total") or 0)
                    page_convs.extend(batch)
                    if not batch or (total and len(page_convs) >= total):
                        break
                    await asyncio.sleep(0.2)

                # Loại bỏ trùng conv_id trước khi sort và cắt top 30
                deduped = []
                seen_page_cids = set()
                for c in page_convs:
                    cid = str(c.get("id") or "")
                    if cid and cid not in seen_page_cids:
                        seen_page_cids.add(cid)
                        deduped.append(c)
                deduped.sort(key=lambda c: str(c.get("updated_at") or ""), reverse=True)
                conversations.extend(deduped[:30])
            except PancakeAPIError as e:
                logger.error(f"Pancake API error (Page {pid}): {e}")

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
                    await self._check_persistent_followup(db)
                    from app.services.followup_service import followup_service
                    await followup_service.run_daily_followup(db)
            if not self._initial_sync_done:
                self._initial_sync_done = True
                logger.info(f"✅ Đã đồng bộ {len(unique_convs)} hội thoại gần đây vào Dashboard")
            return

        # Xử lý song song tối đa 5 khách cùng lúc để không bị nghẽn hàng đợi
        sem = asyncio.Semaphore(5)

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
            await self._check_persistent_followup(db)
            from app.services.followup_service import followup_service
            await followup_service.run_daily_followup(db)

    async def _check_unreplied_conversations(self, db):
        """Nếu nhân viên không rep sau STAFF_TAKEOVER_TIMEOUT (mặc định 45 giây), bot tự rep tin khách chưa xử lý"""
        if not self._started_at:
            return
        from sqlalchemy import select
        import re
        from app.models.conversation import Conversation, ConversationStatus, Message, MessageSender
        from app.services.ai_engine import AIEngine
        from app.services.staff_control import staff_control

        stmt = select(Conversation).where(
            Conversation.ai_enabled == True,
            Conversation.status.in_([
                ConversationStatus.AI_ACTIVE,
                ConversationStatus.STAFF_ACTIVE,
                ConversationStatus.ESCALATED,
            ]),
            Conversation.last_customer_message_at.is_not(None),
            Conversation.last_customer_message_at >= self._started_at,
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

            msg_stmt = (
                select(Message)
                .where(
                    Message.conversation_id == conv.id,
                    Message.sender == MessageSender.CUSTOMER,
                    Message.processed == False,
                    Message.created_at >= self._started_at,
                )
                .order_by(Message.created_at.desc())
                .limit(1)
            )
            pending_msg = (await db.execute(msg_stmt)).scalar_one_or_none()
            if pending_msg:
                # Nếu tin nhắn đã có SĐT thì không tự động nhắn lại (để sale xử lý)
                if re.search(AIEngine.PHONE_PATTERN, pending_msg.content or ""):
                    continue
                targets.append((conv.id, pending_msg.id))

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
        sem = asyncio.Semaphore(5)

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

    async def _check_persistent_followup(self, db):
        """Chế độ bám sát khách: khách mới đã xem tin nhắn qua 15 giây chưa rep → tự báo giá, thuyết phục & xin địa chỉ."""
        if not self._started_at or not settings.AI_ENABLED_GLOBAL:
            return
        from sqlalchemy import select
        from app.models.conversation import Conversation, ConversationStatus
        from app.models.system_log import AppSetting

        row = (
            await db.execute(select(AppSetting).where(AppSetting.key == "persistent_follow_enabled"))
        ).scalar_one_or_none()
        if row is not None and (row.value or "").lower() != "true":
            return

        now = datetime.utcnow()
        stmt = select(Conversation).where(
            Conversation.ai_enabled == True,
            Conversation.status.in_([ConversationStatus.AI_ACTIVE, ConversationStatus.STAFF_ACTIVE]),
        )
        convs = (await db.execute(stmt)).scalars().all()
        followup_targets: list[tuple[int, str]] = []
        for conv in convs:
            cid = conv.pancake_conversation_id
            if cid in _persistent_follow_sent:
                continue
            if not _conv_seen_map.get(cid, False):
                continue

            # Mốc tin nhắn cuối từ shop (AI hoặc nhân viên gửi)
            last_shop_at = max(
                [dt for dt in (conv.last_ai_message_at, conv.last_staff_message_at) if dt is not None],
                default=None,
            )
            if not last_shop_at or last_shop_at < self._started_at:
                continue
            # Chờ 60s (hoặc lâu hơn nếu STAFF_TAKEOVER_TIMEOUT > 60) sau tin nhắn cuối của shop
            wait_sec = max(60, settings.STAFF_TAKEOVER_TIMEOUT)
            if (now - last_shop_at).total_seconds() < wait_sec:
                continue
            if conv.last_customer_message_at and conv.last_customer_message_at > last_shop_at:
                continue
            followup_targets.append((conv.id, cid))

        if not followup_targets:
            return
        if len(followup_targets) == 1 or (db.bind and ":memory:" in str(db.bind.url)):
            for conv_pk, cid in followup_targets:
                c = await db.get(Conversation, conv_pk)
                if c and await conversation_service.send_persistent_followup(db, c):
                    _persistent_follow_sent.add(cid)
            return

        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
        session_factory = async_sessionmaker(bind=db.bind, class_=AsyncSession, expire_on_commit=False)
        sem = asyncio.Semaphore(5)

        async def _followup_one(conv_pk: int, cid: str):
            async with sem:
                async with session_factory() as task_db:
                    c = await task_db.get(Conversation, conv_pk)
                    if c and await conversation_service.send_persistent_followup(task_db, c):
                        _persistent_follow_sent.add(cid)

        results = await asyncio.gather(*(_followup_one(cpk, cid) for cpk, cid in followup_targets), return_exceptions=True)
        for res in results:
            if isinstance(res, Exception):
                logger.error(f"Lỗi followup song song: {res}")

    async def _process_conversation(self, db, conv_data: dict, sync_only: bool = False):
        """Xử lý một conversation: kiểm tra tin nhắn mới"""
        conv_id = str(conv_data.get("id", ""))
        if not conv_id:
            return
        _conv_seen_map[conv_id] = bool(conv_data.get("seen", False))

        page_id = str(conv_data.get("page_id") or settings.PANCAKE_PAGE_ID)
        customers = conv_data.get("customers") or []
        customer = (customers[0] if customers else None) or conv_data.get("customer") or conv_data.get("from") or {}
        customer_fb_id = str(customer.get("fb_id") or customer.get("id") or "")
        customer_name = customer.get("name") or "Khách hàng"

        # Tạo/cập nhật conversation vào DB để hiện ngay trên Dashboard
        from app.models.conversation import Conversation, MessageSender
        from sqlalchemy import select
        existing_conv = (
            await db.execute(
                select(Conversation).where(Conversation.pancake_conversation_id == conv_id)
            )
        ).scalar_one_or_none()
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
            _last_conversation_check[conv_id] = updated_at_key
            if len(_last_conversation_check) > 5000:
                _last_conversation_check.clear()

        messages = msg_data.get("messages") or msg_data.get("data") or []
        if not messages:
            return

        last_index = len(messages) - 1
        for idx, msg in enumerate(messages):
            msg_id = str(msg.get("id", ""))
            if not msg_id or msg_id in _processed_message_ids:
                continue

            # Parse payload
            parsed = pancake_inbox.parse_webhook_payload({
                "conversation": {"id": conv_id, "page_id": page_id},
                "message": msg,
                "sender": msg.get("sender") or msg.get("from") or {},
            })

            msg_content = parsed.get("message") or ""
            att_text = parsed.get("attachment_text") or ""
            if not msg_content and not att_text:
                _processed_message_ids.add(msg_id)
                continue

            # Nếu tin nhắn chỉ có đính kèm quảng cáo (VD: DMT21/...), lưu nội dung đính kèm làm ngữ cảnh
            saved_text = msg_content or f"[Quảng cáo/Đính kèm]: {att_text[:800]}"

            # Nếu đang sync lần đầu HOẶC đây là conversation mới thấy lần đầu mà chưa phải tin cuối cùng:
            # chỉ lưu lịch sử vào DB, không để tin nhắn cũ từ quá khứ khóa AI
            if sync_only or (is_new_conv and idx < last_index):
                sender_enum = {
                    "customer": MessageSender.CUSTOMER,
                    "staff": MessageSender.STAFF,
                }.get(parsed["sender_type"], MessageSender.SYSTEM)
                await conversation_service.save_message(
                    db, conv, sender_enum, saved_text,
                    pancake_message_id=msg_id,
                    raw_payload=msg,
                )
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

            _processed_message_ids.add(msg_id)
            # Giới hạn set size
            if len(_processed_message_ids) > 10000:
                _processed_message_ids.clear()


polling_worker = PollingWorker()
