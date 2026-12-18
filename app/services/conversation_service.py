"""
Conversation Service - Xử lý toàn bộ luồng hội thoại
Điều phối: Pancake → AI → Staff Control → Telegram
"""
import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from app.config import get_settings
from app.models.conversation import Conversation, Message, MessageSender, ConversationStatus, Language
from app.models.order import Order, OrderStatus
from app.models.system_log import SystemLog, LogLevel
from app.services.staff_control import staff_control, get_conversation_lock
from app.services.ai_engine import ai_engine
from app.services.telegram_service import telegram_service
from app.services.pancake_inbox import pancake_inbox, PancakeAPIError

logger = logging.getLogger(__name__)
settings = get_settings()


class ConversationService:

    DEFAULT_PRICE_QUOTE_FOOTER = (
        "ລົບກວນຂໍເບີໂທ ແລະ ທີ່ຢູ່ຂອງທ່ານແດ່ເດີ້ ເພື່ອທາງຮ້ານຈະໄດ້ຈັດສົ່ງສິນຄ້າໃຫ້ທ່ານໄດ້ຖືກຕ້ອງ ຂອບໃຈຫຼາຍໆເດີ້ ❤️\n"
        "ມີເກັບປາຍທາງ ແລະ ຟຮີຄ່າສົ່ງເຈົ້າ  ( ບໍລິສັດ ຢູນິເທວ, ອານຸສິດ ແລະ ຮຸ່ງອາລຸນ )"
    )

    @staticmethod
    def _is_price_quote_reply(text: str) -> bool:
        """Kiểm tra câu trả lời AI có chứa báo giá sản phẩm để nối thêm câu mặc định xin SĐT + địa chỉ + COD/freeship."""
        raw = (text or "").strip()
        if not raw or "ລົບກວນຂໍເບີໂທ ແລະ ທີ່ຢູ່ຂອງທ່ານແດ່ເດີ້" in raw:
            return False
        clean = raw.replace("*", "").replace("_", "")
        patterns = (
            r"(?:^|\D)\d{1,3}(?:[.,]\d{3})+\s*(?:ກີບ|ກິບ|kip|k\b|ບາດ|baht|vnd|₫|đ)",
            r"ລາຄາ\s*[:\-]?\s*\d[\d.,]*",
            r"(?:^|\D)\d{2,4}\s*(?:ກີບ|ກິບ|kip|k\b|ພັນ|ແສນ)",
        )
        return any(re.search(pat, clean, re.IGNORECASE) for pat in patterns)

    async def get_or_create_conversation(
        self,
        db: AsyncSession,
        pancake_conversation_id: str,
        page_id: str,
        customer_fb_id: str = None,
        customer_name: str = None,
    ) -> Conversation:
        """Lấy hoặc tạo mới conversation trong DB"""
        stmt = select(Conversation).where(
            Conversation.pancake_conversation_id == pancake_conversation_id
        )
        result = await db.execute(stmt)
        conv = result.scalar_one_or_none()

        if not conv:
            conv = Conversation(
                pancake_conversation_id=pancake_conversation_id,
                page_id=page_id,
                customer_fb_id=customer_fb_id,
                customer_name=customer_name,
                status=ConversationStatus.AI_ACTIVE,
                ai_enabled=True,
            )
            db.add(conv)
            await db.flush()
            logger.info(f"🆕 Tạo conversation mới: {pancake_conversation_id}")
        else:
            if customer_name and not conv.customer_name:
                conv.customer_name = customer_name
            if customer_fb_id and not conv.customer_fb_id:
                conv.customer_fb_id = customer_fb_id

        return conv

    async def save_message(
        self,
        db: AsyncSession,
        conversation: Conversation,
        sender: MessageSender,
        content: str,
        pancake_message_id: str = None,
        raw_payload: dict = None,
    ) -> Message:
        """Lưu tin nhắn vào DB"""
        # Chống duplicate theo pancake_message_id
        if pancake_message_id:
            stmt = select(Message).where(Message.pancake_message_id == pancake_message_id)
            result = await db.execute(stmt)
            existing = result.scalar_one_or_none()
            if existing:
                logger.debug(f"Tin nhắn {pancake_message_id} đã tồn tại, bỏ qua")
                return existing

        msg_time = self._extract_message_timestamp(raw_payload)
        msg = Message(
            conversation_id=conversation.id,
            pancake_message_id=pancake_message_id,
            sender=sender,
            content=content,
            raw_payload=json.dumps(raw_payload) if raw_payload else None,
            created_at=msg_time,
        )
        db.add(msg)

        # Cập nhật mốc thời gian chính xác theo người gửi (KHÔNG lấy tin nhân viên/bot làm mốc khách mới)
        if sender == MessageSender.CUSTOMER:
            if conversation.first_customer_message_at is None or msg_time < conversation.first_customer_message_at:
                conversation.first_customer_message_at = msg_time
            if conversation.last_customer_message_at is None or msg_time > conversation.last_customer_message_at:
                conversation.last_customer_message_at = msg_time
        elif sender == MessageSender.STAFF:
            if conversation.last_staff_message_at is None or msg_time > conversation.last_staff_message_at:
                conversation.last_staff_message_at = msg_time
        elif sender == MessageSender.AI:
            if conversation.last_ai_message_at is None or msg_time > conversation.last_ai_message_at:
                conversation.last_ai_message_at = msg_time

        return msg

    @staticmethod
    def _extract_message_timestamp(raw_payload: Optional[dict | str]) -> datetime:
        """Đọc chính xác thời gian gửi tin (ngày, giờ, phút, giây) từ payload Pancake về UTC naive."""
        data = raw_payload
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                data = None
        if not isinstance(data, dict):
            return datetime.utcnow()

        msg_obj = data.get("message") if isinstance(data.get("message"), dict) else data
        for key in ("inserted_at", "created_at", "timestamp", "time"):
            val = msg_obj.get(key) or data.get(key)
            if val is None or val == "":
                continue
            if isinstance(val, (int, float)):
                ts = float(val) / 1000.0 if val > 1e12 else float(val)
                return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
            if isinstance(val, str):
                s = val.strip()
                try:
                    if s.endswith("Z"):
                        s = s[:-1] + "+00:00"
                    dt = datetime.fromisoformat(s)
                    if dt.tzinfo is not None:
                        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
                    return dt
                except Exception:
                    continue
        return datetime.utcnow()

    async def classify_customer_message(
        self,
        db: AsyncSession,
        conversation: Conversation,
        current_msg_id: Optional[int] = None,
    ) -> tuple[bool, Optional[datetime]]:
        """
        Xác định KHÁCH MỚI hay KHÁCH CŨ nhắn lại dựa trên lịch sử tin nhắn của KHÁCH HÀNG:
        - Chỉ là KHÁCH MỚI khi chưa có bất kỳ tin nhắn CUSTOMER nào trước đó.
        - Không dùng tin nhắn STAFF/AI/SYSTEM để tính khách mới.
        - Trả về (is_new_customer, first_customer_message_at).
        """
        stmt = select(Message.id, Message.created_at).where(
            Message.conversation_id == conversation.id,
            Message.sender == MessageSender.CUSTOMER,
        )
        if current_msg_id is not None:
            stmt = stmt.where(Message.id != current_msg_id)
        stmt = stmt.order_by(Message.created_at.asc()).limit(1)

        prior = (await db.execute(stmt)).first()
        if prior is not None:
            if conversation.first_customer_message_at is None or prior[1] < conversation.first_customer_message_at:
                conversation.first_customer_message_at = prior[1]
            return False, conversation.first_customer_message_at

        return True, conversation.first_customer_message_at

    async def process_incoming_message(
        self,
        db: AsyncSession,
        pancake_conversation_id: str,
        page_id: str,
        message_text: str,
        sender_type: str,  # customer | staff | system
        sender_name: str = None,
        customer_fb_id: str = None,
        pancake_message_id: str = None,
        raw_payload: dict = None,
        attachment_text: str = "",
    ):
        """
        Entry point xử lý tin nhắn đến.
        Luồng: Nhận tin → Lưu DB → Phân loại → (AI trả lời nếu được phép)
        """
        lock = get_conversation_lock(pancake_conversation_id)

        async with lock:
            # 1. Lấy/tạo conversation
            conv = await self.get_or_create_conversation(
                db, pancake_conversation_id, page_id,
                customer_fb_id=customer_fb_id,
                customer_name=sender_name if sender_type == "customer" else None,
            )

            # 2. Xác định sender enum (nếu là Card quảng cáo / tin chào Botcake/Page tự động thì lưu là SYSTEM để không khóa AI)
            low_msg = (message_text or "").lower()
            raw_str = json.dumps(raw_payload, ensure_ascii=False) if isinstance(raw_payload, dict) else str(raw_payload or "")
            is_ad_system = sender_type == "staff" and (
                "đã trả lời một quảng cáo" in low_msg
                or "replied to an ad" in low_msg
                or "ຕອບກັບໂຄສະນາ" in low_msg
                or "ตอบกลับโฆษณา" in low_msg
                or "bạn đang phản hồi bình luận của người dùng" in low_msg
                or "you are replying to a user's comment" in low_msg
                or "คุณกำลังตอบกลับความคิดเห็น" in low_msg
                or self._is_automated_page_greeting(message_text, raw_payload)
                or (
                    message_text.startswith("[Quảng cáo/Đính kèm]:")
                    and (
                        "ad_id" in raw_str
                        or "post_attachments" in raw_str
                        or '"type": "post"' in raw_str
                        or '"type":"post"' in raw_str
                        or '"comment"' in raw_str.lower()
                    )
                )
            )
            if is_ad_system:
                msg = await self.save_message(
                    db, conv, MessageSender.SYSTEM, message_text,
                    pancake_message_id=pancake_message_id,
                    raw_payload=raw_payload,
                )
                msg.processed = True
                await db.commit()
                return

            sender_enum = {
                "customer": MessageSender.CUSTOMER,
                "staff": MessageSender.STAFF,
                "system": MessageSender.SYSTEM,
            }.get(sender_type, MessageSender.SYSTEM)

            # 3. Lưu tin nhắn
            msg = await self.save_message(
                db, conv, sender_enum, message_text,
                pancake_message_id=pancake_message_id,
                raw_payload=raw_payload,
            )
            msg.processed = False
            await db.commit()

            # 4. Nếu là tin nhân viên → kiểm tra xem có phải echo của chính AI vừa gửi không
            if sender_type == "staff":
                if staff_control.is_ai_echo(pancake_conversation_id, message_text):
                    logger.debug(f"🤖 Bỏ qua echo tin AI vừa gửi trong {pancake_conversation_id}")
                    return
                await staff_control.record_staff_message(
                    db, pancake_conversation_id, sender_name or "Nhân viên"
                )
                logger.info(f"📨 Nhân viên gửi tin trong {pancake_conversation_id}")
                return

            # 5. Nếu không phải khách → bỏ qua
            if sender_type != "customer":
                return

            is_new_customer, first_cust_at = await self.classify_customer_message(
                db, conv, current_msg_id=msg.id
            )
            if is_new_customer:
                logger.info(f"🆕 KHÁCH MỚI {pancake_conversation_id} (tin đầu: {first_cust_at})")
            else:
                logger.info(f"🔄 Khách cũ nhắn lại {pancake_conversation_id} (tin đầu: {first_cust_at})")

            # 6. Kiểm tra AI có được phép gửi không
            can_send, reason = await staff_control.can_ai_send(db, pancake_conversation_id)
            if not can_send:
                logger.info(f"🔒 AI không gửi cho {pancake_conversation_id}: {reason}")
                return

            await self._reply_to_customer_message(
                db=db,
                conv=conv,
                msg=msg,
                message_text=message_text,
                attachment_text=attachment_text,
            )

    async def reply_to_pending_message(
        self,
        db: AsyncSession,
        conv: Conversation,
        msg: Message,
    ):
        """Trả lời tin nhắn khách hàng đang chờ (sau khi nhân viên hết timeout 3 phút)"""
        lock = get_conversation_lock(conv.pancake_conversation_id)
        async with lock:
            await db.refresh(msg)
            if msg.processed:
                return
            # Chỉ trả lời khi tin nhắn MỚI NHẤT trong hội thoại (không tính Ad Card SYSTEM) thực sự là của KHÁCH HÀNG
            latest_msg = (
                await db.execute(
                    select(Message)
                    .where(
                        Message.conversation_id == conv.id,
                        Message.sender != MessageSender.SYSTEM,
                    )
                    .order_by(Message.created_at.desc(), Message.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if not latest_msg or latest_msg.sender != MessageSender.CUSTOMER or latest_msg.id != msg.id:
                msg.processed = True
                await db.commit()
                return
            can_send, reason = await staff_control.can_ai_send(db, conv.pancake_conversation_id)
            if not can_send:
                return
            att_text = ""
            if msg.raw_payload:
                try:
                    raw = json.loads(msg.raw_payload)
                    parsed = pancake_inbox.parse_webhook_payload({
                        "conversation": {"id": conv.pancake_conversation_id, "page_id": conv.page_id},
                        "message": raw,
                        "sender": raw.get("sender") or raw.get("from") or {},
                    })
                    att_text = parsed.get("attachment_text", "")
                except Exception:
                    pass
            logger.info(f"⏰ Quá {settings.STAFF_TAKEOVER_TIMEOUT}s nhân viên chưa rep → bot tự trả lời {conv.pancake_conversation_id}")
            await self._reply_to_customer_message(
                db=db,
                conv=conv,
                msg=msg,
                message_text=msg.content,
                attachment_text=att_text,
            )

    def _is_specific_branch(self, message_text: str) -> bool:
        """Nhận diện khách gửi cụ thể 1 chi nhánh (VD: ສາຂາ ..., ອານຸສິດ ສາຂາ ..., chi nhánh ...)."""
        txt = (message_text or "").strip().lower()
        if not txt:
            return False
        is_question = any(q in txt for q in ("?", "ບໍ", "ບໍ່", "บ่", "không", "ko ", "k?", "mấy ngày", "ຈັກມື້", "ຄ່າສົ່ງ"))
        if is_question:
            return False
        branch_markers = ("ສາຂາ", "chi nhánh", "bưu cục", "ອານຸສິດ", "ອະນຸສິດ", "ຮຸ່ງອາລຸນ", "ຢູນິເທວ")
        return any(m in txt for m in branch_markers)

    def _is_delivery_destination_query(self, message_text: str) -> bool:
        """Nhận diện khách hỏi về điểm đến, giao hàng, ship, COD, nhà xe."""
        txt = (message_text or "").strip().lower()
        if not txt or self._is_specific_branch(txt):
            return False
        keywords = (
            "ທີ່ຢູ່", "ຈັດສົ່ງ", "ຄ່າສົ່ງ", "ສົ່ງຟຣີ", "ປາຍທາງ", "ເກັບປາຍທາງ",
            "ຂົນສົ່ງ", "ຈັກມື້", "ມາຮອດ", "ຮອດບໍ່", "ສົ່ງຮອດ", "ອານຸສິດ", "ຮຸ່ງອາລຸນ",
            "ຢູນິເທວ", "ສາຂາ", "ຢູ່ໃສ", "ສົ່ງບໍ່", "ຟຣີຄ່າສົ່ງ", "ສົ່ງທົ່ວ",
            "điểm đến", "giao hàng", "gửi hàng", "vận chuyển", "phí ship", "freeship",
            "cod", "nhận hàng", "mấy ngày", "chi nhánh", "bưu cục", "địa chỉ", "ship",
        )
        return any(kw in txt for kw in keywords)

    def _is_audio_message(self, message_text: str, attachment_text: str, raw_payload: str = None) -> bool:
        """Nhận diện tin nhắn thoại / file audio từ khách."""
        combined = f"{message_text or ''}\n{attachment_text or ''}".lower()
        if any(k in combined for k in ("audioclip", ".ogg", ".mp3", ".m4a", ".wav", ".aac", "[audio]")):
            return True
        if raw_payload:
            try:
                raw = json.loads(raw_payload)
                for att in (raw.get("attachments") or []):
                    if not isinstance(att, dict):
                        continue
                    t = str(att.get("type") or "").lower()
                    mt = str(att.get("mime_type") or "").lower()
                    u = str(att.get("url") or att.get("name") or "").lower()
                    if "audio" in t or mt.startswith("audio/") or any(ext in u for ext in ("audioclip", ".ogg", ".mp3", ".m4a", ".wav")):
                        return True
            except Exception:
                pass
        return False

    def _extract_attachment_urls(self, raw_payload: str | dict | None, kind: str) -> list[str]:
        """Trích xuất URL hình ảnh hoặc audio từ attachments trong raw_payload của khách."""
        if not raw_payload:
            return []
        try:
            raw = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        except Exception:
            return []
        if not isinstance(raw, dict):
            return []

        msg_obj = raw.get("message") if isinstance(raw.get("message"), dict) else raw
        attachments = msg_obj.get("attachments") or raw.get("attachments") or []
        urls: list[str] = []
        for att in attachments:
            if not isinstance(att, dict):
                continue
            t = str(att.get("type") or "").lower()
            mt = str(att.get("mime_type") or "").lower()
            url = (
                att.get("url")
                or att.get("file_url")
                or (att.get("image_data") or {}).get("url")
                or (att.get("payload") or {}).get("url")
                or ""
            )
            url = str(url).strip()
            if not url.startswith("http"):
                continue

            if kind == "image":
                # Bỏ qua sticker (VD: icon 👍 Like xanh của Facebook) để không gửi nhầm vào AI Vision phân tích sản phẩm
                if (
                    "sticker" in t
                    or att.get("sticker_id")
                    or (isinstance(att.get("payload"), dict) and att["payload"].get("sticker_id"))
                ):
                    continue
                if t in ("image", "photo") or mt.startswith("image/") or any(
                    ext in url.lower() for ext in (".jpg", ".jpeg", ".png", ".webp")
                ):
                    if url not in urls:
                        urls.append(url)
            elif kind == "audio":
                if "audio" in t or mt.startswith("audio/") or any(
                    ext in url.lower() for ext in ("audioclip", ".ogg", ".mp3", ".m4a", ".wav", ".aac")
                ):
                    if url not in urls:
                        urls.append(url)
        return urls

    @staticmethod
    def _extract_post_content(raw_payload: Optional[str | dict], content_text: str = "") -> str:
        """
        Chỉ trích xuất phần CONTENT thực sự của bài viết/quảng cáo từ payload Pancake.
        TUYỆT ĐỐI KHÔNG lấy từ tên ảnh, URL ảnh, tiêu đề (title/name), tên hội thoại hay tin nhắn khách.
        """
        parts: list[str] = []
        raw = raw_payload
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                raw = None
        if isinstance(raw, dict):
            msg_obj = raw.get("message") if isinstance(raw.get("message"), dict) else raw
            for att in (msg_obj.get("attachments") or []):
                if not isinstance(att, dict):
                    continue
                post_obj = att.get("post")
                if isinstance(post_obj, dict):
                    for key in ("description", "message", "body", "caption", "text"):
                        val = post_obj.get(key)
                        if val and isinstance(val, str) and val.strip():
                            parts.append(val.strip())
                for pa in (att.get("post_attachments") or []):
                    if isinstance(pa, dict):
                        for key in ("description", "message", "body", "caption", "text"):
                            val = pa.get(key)
                            if val and isinstance(val, str) and val.strip():
                                parts.append(val.strip())
                for key in ("description", "message", "body", "caption", "text"):
                    val = att.get(key)
                    if val and isinstance(val, str) and val.strip():
                        parts.append(val.strip())
                att_type_low = str(att.get("type") or "").lower()
                if att.get("comment") or att.get("post_type") or (att_type_low == "link" and att.get("post_attachments")):
                    att_name = att.get("name")
                    if att_name and isinstance(att_name, str) and att_name.strip():
                        if not re.match(r"^[\w\-]+\.(jpg|jpeg|png|webp|gif|mp4|mp3|ogg|m4a)$", att_name.strip(), re.IGNORECASE):
                            parts.append(att_name.strip())
        if parts:
            return "\n".join(parts)

        # Fallback nếu đã được lưu sẵn dạng "[Quảng cáo/Đính kèm]: <CONTENT>" (loại bỏ ảnh/ghi âm)
        txt = (content_text or "").strip()
        if txt.startswith("[Quảng cáo/Đính kèm]:"):
            body = txt[len("[Quảng cáo/Đính kèm]:"):].strip()
            clean_lines = [
                ln.strip() for ln in body.splitlines()
                if ln.strip()
                and ln.strip() not in ("[Hình ảnh]", "[Ghi âm]")
                and not ln.strip().lower().startswith("audioclip-")
                and not re.match(r"^[\w\-]+\.(jpg|jpeg|png|webp|gif|mp4|mp3|ogg|m4a)$", ln.strip(), re.IGNORECASE)
            ]
            return "\n".join(clean_lines)
        return ""

    @staticmethod
    def _is_automated_page_greeting(message_text: str, raw_payload: Optional[dict | str] = None) -> bool:
        """Nhận diện tin chào tự động của Botcake/Page (không phải nhân viên thật vào rep)."""
        txt = (message_text or "").strip()
        if not txt or len(txt) >= 120:
            return False
        has_price_or_tag = bool(
            re.search(r"\d+[.,]000|ກີບ|\bkip\b", txt, re.IGNORECASE)
            or "HV0" in txt.upper()
        )
        if has_price_or_tag:
            return False
        low = txt.lower()
        if any(
            kw in low
            for kw in (
                "bạn đang phản hồi bình luận của người dùng",
                "you are replying to a user's comment",
                "คุณกำลังตอบกลับความคิดเห็น",
                "đã trả lời một quảng cáo",
                "replied to an ad",
                "ຕອບກັບໂຄສະນາ",
                "ตอบกลับโฆษณา",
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
        raw_str = ""
        if isinstance(raw_payload, dict):
            raw_str = json.dumps(raw_payload, ensure_ascii=False).lower()
        elif isinstance(raw_payload, str):
            raw_str = raw_payload.lower()
        if raw_str and ('"botcake"' in raw_str or '"is_botcake": true' in raw_str or '"is_botcake":true' in raw_str):
            return True
        return False

    async def _find_latest_post_product(
        self,
        db: AsyncSession,
        conv_id: int,
        cur_msg: Optional[Message] = None,
        cur_attachment_text: str = "",
    ) -> tuple[Optional[Any], Optional[int]]:
        """Tìm sản phẩm mới nhất dựa trên CONTENT bài viết/quảng cáo gần nhất trong hội thoại."""
        from app.services.product_service import product_service

        if cur_msg is not None:
            cur_post_content = self._extract_post_content(
                getattr(cur_msg, "raw_payload", None),
                f"[Quảng cáo/Đính kèm]: {cur_attachment_text}" if cur_attachment_text else "",
            )
            if cur_post_content:
                matched = await product_service.find_product_in_text(db, "", cur_post_content)
                if matched:
                    return matched, getattr(cur_msg, "id", None)

        hist_stmt = (
            select(Message.id, Message.sender, Message.content, Message.raw_payload)
            .where(Message.conversation_id == conv_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(200)
        )
        hist_rows = (await db.execute(hist_stmt)).all()
        for m_id, _h_sender, h_content, h_raw in hist_rows:
            raw_low = (h_raw or "").lower()
            is_ad_msg = (
                (h_content and h_content.startswith("[Quảng cáo/Đính kèm]:"))
                or (h_raw and (
                    "ad_id" in raw_low
                    or "post_attachments" in raw_low
                    or '"type": "post"' in raw_low
                    or '"type":"post"' in raw_low
                    or '"post"' in raw_low
                    or '"comment"' in raw_low
                    or '"post_type"' in raw_low
                ))
            )
            if not is_ad_msg:
                continue
            post_content = self._extract_post_content(h_raw, h_content or "")
            if post_content:
                matched = await product_service.find_product_in_text(db, "", post_content)
                if matched:
                    return matched, m_id
        return None, None

    async def _ai_already_replied_since(
        self, db: AsyncSession, conversation_id: int, since_message_id: Optional[int]
    ) -> bool:
        """Kiểm tra AI đã phản hồi bất kỳ tin nào sau bài viết/quảng cáo anchor chưa."""
        if since_message_id is None:
            return False
        stmt = (
            select(Message.id)
            .where(
                Message.conversation_id == conversation_id,
                Message.sender == MessageSender.AI,
                Message.id > since_message_id,
            )
            .limit(1)
        )
        return (await db.execute(stmt)).scalar_one_or_none() is not None

    async def _quick_reply_already_sent_for_product_today(
        self,
        db: AsyncSession,
        conversation_id: int,
        product: Any,
        customer_name: str = "",
        check_staff_intervention: bool = False,
    ) -> bool:
        """
        Kiểm tra trong hôm nay (từ 00:00 giờ Lào/VN) bot đã gửi Câu trả lời nhanh
        cho đúng mã sản phẩm `product` trong hội thoại này chưa — tránh gửi trùng 2 lần
        khi Botcake đẩy 2 bài cùng mã (VD: DMT34 → DMT34) hoặc khách bấm cùng 1 quảng cáo 2 lần.
        Nếu `check_staff_intervention=True`, cũng chặn khi nhân viên thật (VD: gửi dấu ".")
        đã can thiệp sau card cùng mã sản phẩm trong hôm nay.
        """
        from app.services.product_service import product_service

        if not product or not getattr(product, "code", None):
            return False

        target_code = product.code.strip().upper()
        today_start = self.get_today_start_utc()

        # Chuẩn bị dấu hiệu text từ mẫu auto_reply_template của sản phẩm
        template_sigs: list[str] = []
        raw_tpl = (getattr(product, "auto_reply_template", None) or "").strip()
        if raw_tpl:
            try:
                steps = json.loads(raw_tpl) if raw_tpl.startswith("[") else [{"text": raw_tpl, "photos": []}]
            except Exception:
                steps = [{"text": raw_tpl, "photos": []}]
            for step in steps:
                s_txt = (step.get("text") or "").replace("#{FULL_NAME}", customer_name or "").strip()
                norm_txt = " ".join(s_txt.split()).lower()
                if len(norm_txt) >= 15:
                    template_sigs.append(norm_txt[:45])

        stmt = (
            select(Message.id, Message.sender, Message.content, Message.raw_payload)
            .where(
                Message.conversation_id == conversation_id,
                Message.created_at >= today_start,
            )
            .order_by(Message.created_at.asc(), Message.id.asc())
        )
        rows = (await db.execute(stmt)).all()

        seen_target_card = False
        for _m_id, sender, content, raw_p in rows:
            raw_low = (raw_p or "").lower()
            is_ad_msg = (
                bool(content and content.startswith("[Quảng cáo/Đính kèm]:"))
                or bool(raw_p and (
                    "ad_id" in raw_low
                    or "post_attachments" in raw_low
                    or '"type": "post"' in raw_low
                    or '"type":"post"' in raw_low
                    or '"post"' in raw_low
                    or '"comment"' in raw_low
                    or '"post_type"' in raw_low
                ))
            )
            if is_ad_msg:
                post_content = self._extract_post_content(raw_p, content or "")
                if post_content:
                    matched = await product_service.find_product_in_text(db, "", post_content)
                    if matched and matched.code:
                        seen_target_card = (matched.code.strip().upper() == target_code)
                if (
                    check_staff_intervention
                    and seen_target_card
                    and sender == MessageSender.STAFF
                    and not self._is_automated_page_greeting(content or "", raw_p)
                ):
                    return True
                continue

            if sender == MessageSender.AI:
                if seen_target_card:
                    return True
                norm_ai = " ".join((content or "").split()).lower()
                if template_sigs and any(sig in norm_ai for sig in template_sigs):
                    return True
            elif check_staff_intervention and sender == MessageSender.STAFF and seen_target_card:
                if not self._is_automated_page_greeting(content or "", raw_p):
                    return True

        return False

    async def maybe_send_private_reply_quick_reply(
        self,
        db: AsyncSession,
        conv: Conversation,
    ) -> bool:
        """
        Xử lý hội thoại INBOX được mở tự động từ bình luận bài viết (Private Reply / Botcake):
        VD: "Bạn đang phản hồi bình luận của người dùng về bài viết trên Trang của mình"
            + Card bài viết có CONTENT chứa mã sản phẩm (VD: D161/, DMT43/...)
            + Tin chào ngắn từ Botcake/Page "ສະບາຍດີ <Tên khách>"
        Áp dụng cho CẢ khách mới lẫn khách cũ miễn bài viết mới nhất chưa được AI/Sale gửi Câu trả lời nhanh!
        """
        if not settings.AI_ENABLED_GLOBAL or not conv.ai_enabled:
            return False

        lock = get_conversation_lock(conv.pancake_conversation_id)
        async with lock:
            await db.refresh(conv)
            if not conv.ai_enabled:
                return False

            can_send, _reason = await staff_control.can_ai_send(db, conv.pancake_conversation_id)
            if not can_send:
                return False

            rows = (
                await db.execute(
                    select(Message.id, Message.sender, Message.content, Message.raw_payload)
                    .where(Message.conversation_id == conv.id)
                    .order_by(Message.created_at.desc(), Message.id.desc())
                    .limit(20)
                )
            ).all()
            if not rows:
                return False

            matched_product, anchor_msg_id = await self._find_latest_post_product(db, conv.id)
            if not matched_product or not matched_product.auto_reply_template or anchor_msg_id is None:
                return False

            # Phải có dấu hiệu Private Reply bình luận gắn với bài viết mới nhất
            has_private_reply_marker = False
            for m_id, sender, content, raw_p in rows:
                if m_id < anchor_msg_id - 3:
                    continue
                low_c = (content or "").lower()
                raw_low = (raw_p or "").lower()
                if (
                    "bạn đang phản hồi bình luận của người dùng" in low_c
                    or "you are replying to a user's comment" in low_c
                    or "คุณกำลังตอบกลับความคิดเห็น" in low_c
                    or '"comment"' in raw_low
                    or '"botcake"' in raw_low
                ):
                    has_private_reply_marker = True
                # Nếu có nhân viên thật nhắn sau hoặc ngay trên card bài viết (không phải tin chào Botcake/Page) thì không chen vào
                if m_id >= anchor_msg_id and sender == MessageSender.STAFF:
                    if not self._is_automated_page_greeting(content or "", raw_p):
                        return False
            if not has_private_reply_marker:
                return False

            if await self._ai_already_replied_since(db, conv.id, anchor_msg_id):
                return False

            if await self._staff_already_sent_quick_reply(
                db, conv.id, matched_product.code, since_message_id=anchor_msg_id
            ):
                return False

            if await self._quick_reply_already_sent_for_product_today(
                db,
                conv.id,
                matched_product,
                customer_name=conv.customer_name or "",
                check_staff_intervention=True,
            ):
                logger.info(
                    f"🔁 Private Reply INBOX ({conv.pancake_conversation_id}): mã {matched_product.code} "
                    "đã gửi câu trả lời nhanh (hoặc nhân viên đã can thiệp) hôm nay → bỏ qua không gửi trùng"
                )
                return False

            try:
                raw_tpl = matched_product.auto_reply_template.strip()
                steps = json.loads(raw_tpl) if raw_tpl.startswith("[") else [{"text": raw_tpl, "photos": []}]
                cust_name = conv.customer_name or ""
                sent_texts = []
                sent_has_photos = False
                for step in steps:
                    s_text = (step.get("text") or "").replace("#{FULL_NAME}", cust_name).strip()
                    s_photos = step.get("photos") or []
                    if not s_text and not s_photos:
                        continue
                    if s_photos:
                        sent_has_photos = True
                    await pancake_inbox.send_message(
                        conv.pancake_conversation_id, s_text, content_urls=s_photos or None
                    )
                    if s_text:
                        sent_texts.append(s_text)

                await staff_control.record_ai_sent(
                    conv.pancake_conversation_id, sent_texts=sent_texts, has_photos=sent_has_photos
                )
                await self.save_message(
                    db, conv, MessageSender.AI, "\n\n".join(sent_texts) or "[Đã gửi ảnh sản phẩm]"
                )
                conv.last_ai_message_at = datetime.utcnow()
                conv.detected_language = Language.LAO
                await db.commit()
                logger.info(
                    f"⚡ Private Reply INBOX ({conv.pancake_conversation_id}): đã gửi {len(steps)} tin tự động + ảnh theo mã {matched_product.code}"
                )
                return True
            except PancakeAPIError as e:
                await self._log(db, "error", f"Gửi mẫu Private Reply mã {matched_product.code} thất bại: {e}", conv.pancake_conversation_id)
                return False

    async def _did_staff_intervene_meanwhile(
        self, db: AsyncSession, conv: Conversation, msg: Message
    ) -> bool:
        """Kiểm tra ngay trước khi gửi: nếu nhân viên đã vào chat trong lúc AI đang xử lý thì hủy gửi ngay."""
        await db.refresh(conv)
        if not conv.ai_enabled:
            return True
        if conv.last_staff_message_at and msg.created_at and conv.last_staff_message_at > msg.created_at:
            return True
        latest_sender = (
            await db.execute(
                select(Message.sender)
                .where(
                    Message.conversation_id == conv.id,
                    Message.sender != MessageSender.SYSTEM,
                )
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest_sender == MessageSender.STAFF:
            return True
        return False

    async def _reply_to_customer_message(
        self,
        db: AsyncSession,
        conv: Conversation,
        msg: Message,
        message_text: str,
        attachment_text: str = "",
    ):
        """Xử lý logic khớp mã SP, gọi AI và gửi phản hồi cho khách"""
        pancake_conversation_id = conv.pancake_conversation_id
        if True:
            # 6b-pre. Xác định bài viết/quảng cáo mới nhất & trạng thái đã trả lời sau bài viết đó chưa
            matched_product, anchor_msg_id = await self._find_latest_post_product(
                db, conv.id, cur_msg=msg, cur_attachment_text=attachment_text
            )
            product_code = matched_product.code if matched_product else None
            if matched_product:
                logger.info(f"🏷️ Khớp mã sản phẩm từ CONTENT bài viết: {product_code} → {matched_product.name}")

            has_new_ad_anchor = anchor_msg_id is not None and anchor_msg_id != getattr(msg, "id", None)
            ai_replied_after_ad = (
                await self._ai_already_replied_since(db, conv.id, anchor_msg_id)
                if anchor_msg_id is not None
                else (conv.last_ai_message_at is not None)
            )
            is_fresh_ad_session = bool(has_new_ad_anchor and not ai_replied_after_ad)

            # 6a-0. Nếu bot hoặc nhân viên đã gửi SĐT (hoặc hồ sơ đã có SĐT) trong lượt tư vấn hiện tại → không tự động trả lời nữa
            if not has_new_ad_anchor and (conv.customer_phone or "").strip():
                logger.info(f"🛑 Hội thoại {pancake_conversation_id} đã có SĐT → AI không tự động trả lời")
                msg.processed = True
                await db.commit()
                return

            shop_msgs_stmt = (
                select(Message.content)
                .where(
                    Message.conversation_id == conv.id,
                    Message.sender.in_([MessageSender.STAFF, MessageSender.AI]),
                )
            )
            if has_new_ad_anchor and anchor_msg_id is not None:
                shop_msgs_stmt = shop_msgs_stmt.where(Message.id > anchor_msg_id)
            shop_msgs_stmt = shop_msgs_stmt.order_by(Message.created_at.desc()).limit(30)
            shop_texts = (await db.execute(shop_msgs_stmt)).scalars().all()
            if any(ai_engine.has_real_phone(t) for t in shop_texts if t):
                logger.info(f"🛑 Bot/nhân viên đã gửi SĐT trong {pancake_conversation_id} → AI dừng trả lời")
                msg.processed = True
                await db.commit()
                return

            # 6a. Kiểm tra NGAY TỪ ĐẦU: nếu khách đã gửi đủ SĐT + địa chỉ (trong lượt tư vấn hiện tại)
            # thì KHÔNG gửi mẫu tự động hay AI nữa — chốt im lặng để sale tự lên đơn!
            cust_stmt = (
                select(Message.content)
                .where(
                    Message.conversation_id == conv.id,
                    Message.sender == MessageSender.CUSTOMER,
                )
            )
            if has_new_ad_anchor and anchor_msg_id is not None:
                cust_stmt = cust_stmt.where(Message.id > anchor_msg_id)
            cust_stmt = cust_stmt.order_by(Message.created_at.desc()).limit(10)
            cust_msgs = list((await db.execute(cust_stmt)).scalars().all())
            if message_text and message_text not in cust_msgs:
                cust_msgs.insert(0, message_text)
            if ai_engine.has_phone_and_address(cust_msgs):
                logger.info(
                    f"🛑 Khách đã gửi đủ địa chỉ + SĐT ở {pancake_conversation_id} → không nhắn gì thêm để sale tự lên đơn"
                )
                lang = Language.LAO if settings.FORCE_LAO_ONLY else ai_engine.detect_language(message_text)
                conv.detected_language = lang
                order_data = {}
                try:
                    order_data = await ai_engine._extract_order_data(db, conv, "")
                except Exception:
                    pass
                await self._handle_order_confirmed(db, conv, order_data or {}, lang)
                msg.processed = True
                await db.commit()
                return

            # 6a-bis. Nếu khách gửi chi nhánh hoặc địa chỉ nhưng chưa có SĐT → chờ 6s xem khách có gửi tiếp SĐT không
            is_branch = self._is_specific_branch(message_text)
            if (
                not self._is_delivery_destination_query(message_text)
                and (is_branch or ai_engine.has_address_without_phone([message_text] if message_text else cust_msgs))
            ):
                logger.info(
                    f"⏳ Khách đã gửi địa chỉ ở {pancake_conversation_id} → chờ 6s kiểm tra SĐT..."
                )
                lang = Language.LAO if settings.FORCE_LAO_ONLY else ai_engine.detect_language(message_text)
                conv.detected_language = lang
                if message_text and not conv.customer_address:
                    conv.customer_address = message_text[:500]
                await asyncio.sleep(6)

                # Kiểm tra lại cả DB lẫn Pancake API xem khách có vừa gửi tiếp SĐT trong 6s qua không
                fresh_cust_msgs = list(
                    (await db.execute(
                        select(Message.content)
                        .where(Message.conversation_id == conv.id, Message.sender == MessageSender.CUSTOMER)
                        .order_by(Message.created_at.desc())
                        .limit(10)
                    )).scalars().all()
                )
                try:
                    api_res = await pancake_inbox.get_conversation_messages(pancake_conversation_id, limit=6)
                    for raw_m in (api_res.get("messages") or api_res.get("data") or []):
                        parsed_m = pancake_inbox.parse_webhook_payload({
                            "conversation": {"id": pancake_conversation_id, "page_id": conv.page_id},
                            "message": raw_m,
                            "sender": raw_m.get("sender") or raw_m.get("from") or {},
                        })
                        if parsed_m.get("sender_type") == "customer" and parsed_m.get("message"):
                            fresh_cust_msgs.insert(0, parsed_m["message"])
                except Exception:
                    pass

                if ai_engine.has_phone_and_address(fresh_cust_msgs):
                    logger.info(
                        f"🛑 Khách đã gửi tiếp SĐT trong 6s ở {pancake_conversation_id} → bỏ qua xin SĐT, chốt im lặng"
                    )
                    order_data = {}
                    try:
                        order_data = await ai_engine._extract_order_data(db, conv, "")
                    except Exception:
                        pass
                    await self._handle_order_confirmed(db, conv, order_data or {}, lang)
                    msg.processed = True
                    await db.commit()
                    return

                if is_branch:
                    ask_phone_reply = (
                        "ໂດຍ ນ້ອງໄດ້ຮັບຂໍ້ມູນສາຂາແລ້ວເຈົ້າ 🙏 ລົບກວນລູກຄ້າຊ່ວຍສົ່ງ ທີ່ຢູ່ (ບ້ານ, ເມືອງ, ແຂວງ) ແລະ ເບີໂທລະສັບຕິດຕໍ່ ໃຫ້ນ້ອງແດ່ເດີ້ເຈົ້າ ເພື່ອຈັດສົ່ງສິນຄ້າໃຫ້ຖືກຕ້ອງ 📦"
                        if lang == Language.LAO
                        else "Dạ shop đã nhận được thông tin chi nhánh ạ 🙏 Anh/chị vui lòng gửi giúp shop địa chỉ (bản, huyện, tỉnh) và số điện thoại liên hệ để lên đơn giao hàng nhé ạ 📦"
                    )
                else:
                    ask_phone_reply = (
                        "ໂດຍ ນ້ອງໄດ້ຮັບທີ່ຢູ່ແລ້ວເຈົ້າ ຂໍເບີໂທລະສັບຕິດຕໍ່ຂອງລູກຄ້າແດ່ເດີເຈົ້າ ເພື່ອຈັດສົ່ງສິນຄ້າໃຫ້ເຈົ້າ 🙏"
                        if lang == Language.LAO
                        else "Dạ shop đã nhận được địa chỉ ạ, anh/chị cho shop xin thêm số điện thoại liên hệ để lên đơn giao hàng nhé ạ 🙏"
                    )
                try:
                    await pancake_inbox.send_message(pancake_conversation_id, ask_phone_reply)
                    ai_msg = Message(
                        conversation_id=conv.id,
                        sender=MessageSender.AI,
                        content=ask_phone_reply,
                        processed=True,
                    )
                    db.add(ai_msg)
                    conv.last_ai_message_at = datetime.utcnow()
                    msg.processed = True
                except Exception as e:
                    logger.error(f"❌ Lỗi gửi tin xin SĐT tới Pancake: {e}")
                await db.commit()
                return

            # 6b. (Mã sản phẩm & anchor_msg_id đã xác định chuẩn từ CONTENT bài viết mới nhất ở bước 6b-pre)

            # 6c. Nếu khách gửi tin nhắn thoại (audio) → Speech-to-Text (Lào/Thái/Việt) + AI phân tích & trả lời tiếng Lào
            if self._is_audio_message(message_text, attachment_text, getattr(msg, "raw_payload", None)):
                lang = Language.LAO if settings.FORCE_LAO_ONLY else ai_engine.detect_language(message_text)
                conv.detected_language = lang
                await db.commit()

                audio_urls = self._extract_attachment_urls(getattr(msg, "raw_payload", None), "audio")
                transcript = ""
                if audio_urls:
                    transcript = await ai_engine.transcribe_audio(audio_urls[0])

                if transcript:
                    logger.info(f"🎙️ STT ghi âm ({pancake_conversation_id}): {transcript[:120]}")
                    msg.content = f"[Ghi âm]: {transcript}"

                    # Nếu trong ghi âm khách đọc đủ SĐT + địa chỉ → chốt đơn im lặng ngay
                    if ai_engine.has_phone_and_address([transcript] + cust_msgs):
                        order_data = await ai_engine._extract_order_data(db, conv, transcript)
                        await self._handle_order_confirmed(
                            db, conv, order_data or {}, lang, product_code=product_code
                        )
                        msg.processed = True
                        await db.commit()
                        logger.info(f"🛑 Khách đọc đủ SĐT + địa chỉ qua ghi âm ở {pancake_conversation_id} → chốt đơn im lặng")
                        return

                    ai_res = await ai_engine.generate_reply(
                        db=db,
                        conversation=conv,
                        new_message=transcript,
                        matched_product=matched_product,
                    )
                    if ai_res.get("is_order_confirmed"):
                        await self._handle_order_confirmed(
                            db, conv, ai_res.get("order_data") or {}, lang, product_code=product_code
                        )
                        msg.processed = True
                        await db.commit()
                        return
                    reply_text = (ai_res.get("reply") or "").strip()
                    if not reply_text and ai_res.get("is_escalate"):
                        await staff_control.escalate_to_staff(
                            db, pancake_conversation_id, "AI không xử lý được ghi âm → chuyển nhân viên"
                        )
                        msg.processed = True
                        await db.commit()
                        return
                    audio_reply = reply_text
                else:
                    audio_reply = (
                        "ຂໍໂທດເຈົ້າ ນ້ອງຟັງສຽງບໍ່ຄ່ອຍຊັດເຈນ ລົບກວນລູກຄ້າຊ່ວຍສົ່ງຂໍ້ຄວາມສຽງໃໝ່ ຫຼື ພິມເປັນຂໍ້ຄວາມໃຫ້ນ້ອງແດ່ເດີເຈົ້າ 🙏"
                    )

                if not audio_reply or await self._did_staff_intervene_meanwhile(db, conv, msg):
                    msg.processed = True
                    await db.commit()
                    return

                try:
                    await pancake_inbox.send_message(pancake_conversation_id, audio_reply)
                    sent_audio_texts = [audio_reply]
                    await self.save_message(db, conv, MessageSender.AI, audio_reply)
                    if (
                        transcript
                        and not ai_res.get("is_escalate")
                        and (lang == Language.LAO or settings.FORCE_LAO_ONLY)
                        and self._is_price_quote_reply(audio_reply)
                    ):
                        await pancake_inbox.send_message(
                            pancake_conversation_id, self.DEFAULT_PRICE_QUOTE_FOOTER
                        )
                        sent_audio_texts.append(self.DEFAULT_PRICE_QUOTE_FOOTER)
                        await self.save_message(
                            db, conv, MessageSender.AI, self.DEFAULT_PRICE_QUOTE_FOOTER
                        )
                    await staff_control.record_ai_sent(
                        pancake_conversation_id, sent_texts=sent_audio_texts
                    )
                    msg.processed = True
                    await db.commit()
                    logger.info(f"🎙️ Đã phản hồi tin nhắn thoại cho {pancake_conversation_id}")
                except PancakeAPIError as e:
                    await self._log(db, "error", f"Gửi tin trả lời audio thất bại: {e}", pancake_conversation_id)
                return

            # 6c-1. Nếu khách gửi hình ảnh → Vision + OCR nhận diện phiếu gửi hàng (SĐT+địa chỉ) / SĐT / sản phẩm
            customer_image_urls = self._extract_attachment_urls(getattr(msg, "raw_payload", None), "image")
            if customer_image_urls:
                lang = Language.LAO if settings.FORCE_LAO_ONLY else ai_engine.detect_language(message_text)
                conv.detected_language = lang
                vision_reply = (await ai_engine.analyze_customer_image(
                    db=db,
                    conversation=conv,
                    image_urls=customer_image_urls,
                    customer_question=message_text or "",
                ) or "").strip()

                # TH1: Ảnh phiếu gửi hàng / hóa đơn nhà xe / giấy ghi có đủ SĐT + địa chỉ → chốt đơn im lặng ngay!
                if "[ORDER_IMAGE_INFO]" in vision_reply:
                    m_p = re.search(r"phone=([^|\n]+)", vision_reply)
                    m_a = re.search(r"address=([^\n]+)", vision_reply)
                    ext_phone = (m_p.group(1).strip() if m_p else "")
                    ext_addr = (m_a.group(1).strip() if m_a else "")
                    if not ext_phone and ai_engine.has_real_phone(vision_reply):
                        mp2 = re.search(ai_engine.REAL_PHONE_PATTERN, vision_reply)
                        if mp2:
                            ext_phone = mp2.group(0).strip()
                    if ext_phone:
                        conv.customer_phone = ext_phone
                    if ext_addr:
                        conv.customer_address = ext_addr[:400]
                    await self._handle_order_confirmed(
                        db,
                        conv,
                        {
                            "customer_name": conv.customer_name or "Khách hàng",
                            "customer_phone": conv.customer_phone or ext_phone,
                            "customer_address": conv.customer_address or ext_addr,
                            "items": [],
                            "total_amount": 0,
                            "shipping_fee": 0,
                        },
                        lang,
                        product_code=product_code,
                    )
                    msg.processed = True
                    await db.commit()
                    logger.info(f"🛑 Khách gửi ảnh phiếu/SĐT+địa chỉ ở {pancake_conversation_id} → chốt đơn im lặng cho sale lên đơn")
                    return

                # TH2: Ảnh chỉ chứa SĐT (chưa có địa chỉ trên ảnh)
                if "[PHONE_IMAGE_INFO]" in vision_reply:
                    m_p = re.search(r"phone=([^\n|]+)", vision_reply)
                    ext_phone = (m_p.group(1).strip() if m_p else "")
                    if ext_phone:
                        conv.customer_phone = ext_phone
                    if conv.customer_address or ai_engine.has_address_without_phone(cust_msgs):
                        await self._handle_order_confirmed(
                            db,
                            conv,
                            {
                                "customer_name": conv.customer_name or "Khách hàng",
                                "customer_phone": conv.customer_phone,
                                "customer_address": conv.customer_address or "",
                                "items": [],
                                "total_amount": 0,
                                "shipping_fee": 0,
                            },
                            lang,
                            product_code=product_code,
                        )
                        msg.processed = True
                        await db.commit()
                        logger.info(f"🛑 Khách gửi ảnh SĐT (đã có địa chỉ) ở {pancake_conversation_id} → chốt đơn im lặng")
                        return
                    vision_reply = (
                        f"ຂອບໃຈຫຼາຍໆເດີ້ເຈົ້າ 🙏 ນ້ອງໄດ້ຮັບເບີໂທ {ext_phone} ແລ້ວເຈົ້າ. "
                        "ລົບກວນລູກຄ້າແຈ້ງທີ່ຢູ່ (ບ້ານ, ເມືອງ, ແຂວງ) ໃຫ້ນ້ອງແດ່ເດີເຈົ້າ ❤️"
                    )

                # TH3: Ảnh mờ / không rõ / Vision timeout → chuyển nhân viên IM LẶNG (không nhắn báo ảnh mờ hay hỏi mã SP)
                if not vision_reply or "[ESCALATE]" in vision_reply:
                    await staff_control.escalate_to_staff(
                        db, pancake_conversation_id, "Khách gửi ảnh cần nhân viên kiểm tra"
                    )
                    msg.processed = True
                    await db.commit()
                    logger.info(f"🤫 Ảnh không rõ/timeout ở {pancake_conversation_id} → chuyển nhân viên im lặng")
                    return

                if await self._did_staff_intervene_meanwhile(db, conv, msg):
                    msg.processed = True
                    await db.commit()
                    logger.info(f"🛑 Nhân viên đã vào chat ở {pancake_conversation_id} → hủy gửi tin ảnh AI")
                    return

                if not conv.customer_phone and ai_engine.has_real_phone(vision_reply):
                    m_phone = re.search(ai_engine.REAL_PHONE_PATTERN, vision_reply)
                    if m_phone:
                        conv.customer_phone = m_phone.group(0).strip()
                try:
                    await pancake_inbox.send_message(pancake_conversation_id, vision_reply)
                    await staff_control.record_ai_sent(pancake_conversation_id, sent_texts=[vision_reply])
                    await self.save_message(db, conv, MessageSender.AI, vision_reply)
                    msg.processed = True
                    await db.commit()
                    logger.info(f"🖼️ Đã phân tích ảnh & trả lời cho {pancake_conversation_id}")
                except PancakeAPIError as e:
                    await self._log(db, "error", f"Gửi tin trả lời ảnh thất bại: {e}", pancake_conversation_id)
                return

            is_direct_code_cmd = bool(
                product_code and message_text.strip().upper().startswith(f"/{product_code}")
            )
            staff_sent_qr = False
            already_sent_qr_today = False
            if matched_product and matched_product.auto_reply_template and not is_direct_code_cmd:
                staff_sent_qr = await self._staff_already_sent_quick_reply(
                    db, conv.id, product_code, since_message_id=anchor_msg_id
                )
                if staff_sent_qr:
                    logger.info(
                        f"💬 Sale đã gửi câu trả lời nhanh ở {pancake_conversation_id} → bỏ qua mẫu tự động, chuyển AI chat với khách"
                    )
                else:
                    already_sent_qr_today = await self._quick_reply_already_sent_for_product_today(
                        db,
                        conv.id,
                        matched_product,
                        customer_name=conv.customer_name or "",
                        check_staff_intervention=False,
                    )
                    if already_sent_qr_today:
                        logger.info(
                            f"🔁 Đã gửi câu trả lời nhanh mã {product_code} hôm nay ở {pancake_conversation_id} "
                            "→ không gửi trùng, chuyển AI trả lời"
                        )

            should_send_quick_reply = bool(
                matched_product
                and matched_product.auto_reply_template
                and not staff_sent_qr
                and not already_sent_qr_today
                and (
                    is_direct_code_cmd
                    or conv.last_ai_message_at is None
                    or is_fresh_ad_session
                )
            )

            # 6c-bis. Nếu khách hỏi về điểm đến / giao hàng / ship / COD / nhà xe → gửi câu mẫu + ảnh cam kết
            # (Khách mới hoặc khách cũ vừa bấm vào bài/quảng cáo mới chưa nhận mẫu của mã → ưu tiên gửi Câu trả lời nhanh + ảnh SP trước)
            is_new_with_product = should_send_quick_reply
            if not is_new_with_product and self._is_delivery_destination_query(message_text):
                import os
                lang = Language.LAO if settings.FORCE_LAO_ONLY else ai_engine.detect_language(message_text)
                conv.detected_language = lang
                delivery_reply = self.DEFAULT_PRICE_QUOTE_FOOTER
                root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                img_path = os.path.join(root_dir, "data", "commitment_delivery.jpg")
                content_urls = [img_path] if os.path.exists(img_path) else None
                try:
                    await pancake_inbox.send_message(
                        pancake_conversation_id, delivery_reply, content_urls=content_urls
                    )
                    await staff_control.record_ai_sent(pancake_conversation_id)
                    await self.save_message(db, conv, MessageSender.AI, delivery_reply)
                    msg.processed = True
                    await db.commit()
                    logger.info(f"🚚 Đã gửi câu + ảnh điểm đến/giao hàng cho {pancake_conversation_id}")
                except PancakeAPIError as e:
                    await self._log(db, "error", f"Gửi tin điểm đến thất bại: {e}", pancake_conversation_id)
                return

            if should_send_quick_reply:
                lang = Language.LAO if settings.FORCE_LAO_ONLY else ai_engine.detect_language(message_text)
                conv.detected_language = lang
                await db.commit()
                try:
                    raw_tpl = matched_product.auto_reply_template.strip()
                    if raw_tpl.startswith("["):
                        steps = json.loads(raw_tpl)
                    else:
                        steps = [{"text": raw_tpl, "photos": []}]

                    cust_name = conv.customer_name or ""
                    sent_texts = []
                    sent_has_photos = False
                    for step in steps:
                        s_text = (step.get("text") or "").replace("#{FULL_NAME}", cust_name).strip()
                        s_photos = step.get("photos") or []
                        if not s_text and not s_photos:
                            continue
                        if s_photos:
                            sent_has_photos = True
                        await pancake_inbox.send_message(
                            pancake_conversation_id, s_text, content_urls=s_photos or None
                        )
                        if s_text:
                            sent_texts.append(s_text)

                    await staff_control.record_ai_sent(
                        pancake_conversation_id, sent_texts=sent_texts, has_photos=sent_has_photos
                    )
                    await self.save_message(
                        db, conv, MessageSender.AI, "\n\n".join(sent_texts) or "[Đã gửi ảnh sản phẩm]"
                    )
                    conv.last_ai_message_at = datetime.utcnow()
                    msg.processed = True
                    await db.commit()
                    logger.info(f"⚡ Đã gửi {len(steps)} tin tự động + ảnh theo mã {product_code}")
                    return
                except PancakeAPIError as e:
                    await self._log(db, "error", f"Gửi tin tự động mã {product_code} thất bại: {e}", pancake_conversation_id)
                    return

            # 7. Gọi AI Engine
            try:
                ai_result = await ai_engine.generate_reply(
                    db, conv, message_text, matched_product=matched_product
                )
            except ValueError as e:
                # OpenAI chưa cấu hình
                await self._log(db, "error", str(e), pancake_conversation_id)
                return
            except Exception as e:
                await self._log(db, "error", f"AI Engine error: {e}", pancake_conversation_id)
                return

            # 8. Kiểm tra lại trước khi gửi (nhân viên có chen vào không?)
            can_send, reason = await staff_control.can_ai_send(db, pancake_conversation_id)
            if not can_send:
                logger.warning(f"⛔ AI bị chặn ngay trước lúc gửi: {reason}")
                return

            reply_text = ai_result["reply"]
            is_escalate = ai_result["is_escalate"]
            is_order_confirmed = ai_result["is_order_confirmed"]
            lang = ai_result["language"]
            order_data = ai_result.get("order_data")

            # 9. Cập nhật ngôn ngữ detect
            conv.detected_language = lang
            await db.commit()

            # 10. Kiểm tra nếu khách đã gửi đủ SĐT + địa chỉ → chốt im lặng để sale tự lên đơn (không nhắn thêm)
            if not is_order_confirmed:
                cust_stmt = (
                    select(Message.content)
                    .where(
                        Message.conversation_id == conv.id,
                        Message.sender == MessageSender.CUSTOMER,
                    )
                )
                if has_new_ad_anchor and anchor_msg_id is not None:
                    cust_stmt = cust_stmt.where(Message.id > anchor_msg_id)
                cust_stmt = cust_stmt.order_by(Message.created_at.desc()).limit(10)
                cust_msgs = list((await db.execute(cust_stmt)).scalars().all())
                if ai_engine.has_phone_and_address(cust_msgs):
                    is_order_confirmed = True
                    if not order_data:
                        order_data = await ai_engine._extract_order_data(db, conv, "")

            # 11. Chỉ gửi tin nhắn qua Pancake API khi CHƯA chốt (đã có địa chỉ + SĐT thì không nhắn thêm)
            if is_order_confirmed:
                logger.info(
                    f"🛑 Đã có đủ thông tin chốt đơn cho {pancake_conversation_id} → không nhắn thêm để sale tự lên đơn"
                )
            elif reply_text:
                if await self._did_staff_intervene_meanwhile(db, conv, msg):
                    msg.processed = True
                    await db.commit()
                    logger.info(f"🛑 Nhân viên đã vào chat ở {pancake_conversation_id} → hủy gửi tin AI")
                    return
                try:
                    ai_photos = None
                    if (
                        conv.last_ai_message_at is None
                        and not staff_sent_qr
                        and matched_product
                        and matched_product.image_url
                    ):
                        urls = [
                            u.strip()
                            for u in matched_product.image_url.split()
                            if u.strip().startswith("http")
                        ]
                        if urls:
                            ai_photos = urls
                    if ai_photos:
                        await pancake_inbox.send_message(
                            pancake_conversation_id, reply_text, content_urls=ai_photos
                        )
                    else:
                        await pancake_inbox.send_message(pancake_conversation_id, reply_text)
                    sent_ai_texts = [reply_text]
                    # Lưu tin AI vào DB
                    await self.save_message(
                        db, conv, MessageSender.AI, reply_text
                    )
                    if (
                        not is_escalate
                        and (lang == Language.LAO or settings.FORCE_LAO_ONLY)
                        and self._is_price_quote_reply(reply_text)
                    ):
                        await pancake_inbox.send_message(
                            pancake_conversation_id, self.DEFAULT_PRICE_QUOTE_FOOTER
                        )
                        sent_ai_texts.append(self.DEFAULT_PRICE_QUOTE_FOOTER)
                        await self.save_message(
                            db, conv, MessageSender.AI, self.DEFAULT_PRICE_QUOTE_FOOTER
                        )
                    await staff_control.record_ai_sent(
                        pancake_conversation_id, sent_texts=sent_ai_texts
                    )
                    await db.commit()
                except PancakeAPIError as e:
                    await self._log(db, "error", f"Gửi tin Pancake thất bại: {e}", pancake_conversation_id)

            # 12. Xử lý escalate
            if is_escalate:
                await staff_control.escalate_to_staff(
                    db, pancake_conversation_id, "AI phát hiện cần nhân viên"
                )
                await self._send_escalate_telegram(conv, "AI phát hiện yêu cầu từ khách")

            # 13. Xử lý chốt đơn
            if is_order_confirmed:
                await self._handle_order_confirmed(
                    db, conv, order_data or {}, lang, product_code=product_code
                )

            # Đánh dấu đã xử lý
            msg.processed = True
            await db.commit()

    async def _staff_already_sent_quick_reply(
        self,
        db: AsyncSession,
        conversation_id: int,
        product_code: Optional[str] = None,
        since_message_id: Optional[int] = None,
    ) -> bool:
        """
        Kiểm tra sale đã gửi câu trả lời nhanh / thông tin sản phẩm trước đó chưa
        (bỏ qua lời chào tự động ngắn của Pancake/Botcake như 'ສະບາຍດີ ... DMT53').
        """
        stmt = (
            select(Message.content)
            .where(
                Message.conversation_id == conversation_id,
                Message.sender == MessageSender.STAFF,
            )
        )
        if since_message_id is not None:
            stmt = stmt.where(Message.id > since_message_id)
        stmt = stmt.order_by(Message.created_at.desc()).limit(20)
        staff_msgs = (await db.execute(stmt)).scalars().all()
        code_upper = (product_code or "").upper()
        for content in staff_msgs:
            text = (content or "").strip()
            if not text:
                continue
            # Bỏ qua card quảng cáo đính kèm, thông báo trả lời quảng cáo, và lời chào tự động của Page/Pancake
            if text.startswith("[Quảng cáo/Đính kèm]:"):
                continue
            low = text.lower()
            if (
                "đã trả lời một quảng cáo" in low
                or "replied to an ad" in low
                or "ຕອບກັບໂຄສະນາ" in low
                or "ตอบกลับโฆษณา" in low
            ):
                continue
            has_price_or_tag = bool(
                re.search(r'\d+[.,]000|ກີບ|\bkip\b', text, re.IGNORECASE)
                or "HV0" in text.upper()
            )
            # Tin chào tự động của Page (kể cả có gắn /cg352 hay DMT53 ở cuối) không phải câu trả lời nhanh của sale
            if not has_price_or_tag and (
                "dmt53" in low
                or "ສະແດງຄວາມຍິນດີ" in low
                or "ລູກຄ້າໂຊກດີ" in low
                or "ຊ່ວຍຫຍັງ" in low
                or "giúp gì" in low
            ):
                continue
            # Chỉ tính là sale đã gửi mẫu nhanh nếu có GIÁ / mã HV0 hoặc là mô tả sản phẩm dài (>= 120 ký tự, không phải tin chào Page)
            if has_price_or_tag or len(text) >= 120:
                return True
        return False

    async def resolve_conversation_product_code(
        self, db: AsyncSession, conversation_id: int
    ) -> Optional[str]:
        """Xác định chính xác mã sản phẩm của hội thoại từ CONTENT bài viết/quảng cáo."""
        from app.services.product_service import product_service

        hist_stmt = (
            select(Message.content, Message.raw_payload)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(200)
        )
        rows = (await db.execute(hist_stmt)).all()
        for h_content, h_raw in rows:
            h_raw_low = (h_raw or "").lower()
            is_ad_msg = (
                (h_content and h_content.startswith("[Quảng cáo/Đính kèm]:"))
                or (h_raw and (
                    "ad_id" in h_raw_low
                    or "post_attachments" in h_raw_low
                    or '"comment"' in h_raw_low
                    or '"post_type"' in h_raw_low
                ))
            )
            if not is_ad_msg:
                continue
            post_content = self._extract_post_content(h_raw, h_content or "")
            if post_content:
                matched = await product_service.find_product_in_text(db, "", post_content)
                if matched and matched.code:
                    return matched.code.strip().upper()
                # Nếu mã có trong CONTENT nhưng chưa lưu trong bảng products, vẫn lấy mã chuẩn đầu tiên
                cands = product_service.extract_all_candidate_codes("", post_content)
                if cands:
                    return cands[0].strip().upper()
        return None

    async def _handle_order_confirmed(
        self,
        db: AsyncSession,
        conv: Conversation,
        order_data: dict,
        lang: Language,
        product_code: Optional[str] = None,
    ):
        """Xử lý khi khách xác nhận mua - lưu đơn và gửi Telegram"""
        # Chống gửi trùng
        if conv.order_notified:
            logger.warning(f"Đơn hàng conv {conv.pancake_conversation_id} đã thông báo rồi")
            return

        resolved_code = (product_code or order_data.get("product_code") or "").strip().upper() or None
        if not resolved_code:
            resolved_code = await self.resolve_conversation_product_code(db, conv.id)

        items = order_data.get("items", [])
        total = float(order_data.get("total_amount") or 0)
        shipping = float(order_data.get("shipping_fee") or 0)

        # Lưu đơn vào DB
        order = Order(
            conversation_id=conv.id,
            product_code=resolved_code,
            customer_name=order_data.get("customer_name") or conv.customer_name,
            customer_phone=order_data.get("customer_phone") or conv.customer_phone,
            customer_address=order_data.get("customer_address") or conv.customer_address,
            items_json=json.dumps(items, ensure_ascii=False),
            total_amount=total,
            shipping_fee=shipping,
            confirmed_price=total + shipping,
            status=OrderStatus.PENDING_STAFF,
            closed_at=datetime.utcnow(),
            ai_summary=json.dumps(order_data, ensure_ascii=False),
        )
        db.add(order)

        # Cập nhật conversation
        conv.status = ConversationStatus.CLOSED_ORDER
        conv.ai_enabled = False  # Dừng AI sau khi chốt
        if order_data.get("customer_phone"):
            conv.customer_phone = order_data["customer_phone"]
        if order_data.get("customer_address"):
            conv.customer_address = order_data["customer_address"]
        if order_data.get("customer_name"):
            conv.customer_name = order_data["customer_name"]

        await db.commit()

        # Gửi Telegram
        try:
            msg_text = telegram_service.format_order_notification(
                conversation_id=conv.pancake_conversation_id,
                page_id=conv.page_id,
                customer_name=order.customer_name or "",
                customer_fb_id=conv.customer_fb_id or "",
                customer_phone=order.customer_phone or "",
                customer_address=order.customer_address or "",
                items=items,
                total_amount=total,
                shipping_fee=shipping,
                language=str(lang.value if hasattr(lang, 'value') else lang),
                fanpage_name=settings.PANCAKE_PAGE_ID,
            )
            tg_result = await telegram_service.send_message(msg_text)
            if tg_result:
                order.telegram_notified = True
                order.telegram_message_id = str(tg_result.get("message_id", ""))
                conv.order_notified = True
                conv.telegram_message_id = str(tg_result.get("message_id", ""))
                await db.commit()
                logger.info(f"✅ Đã gửi thông báo Telegram cho conv {conv.pancake_conversation_id}")
        except Exception as e:
            logger.error(f"Gửi Telegram thất bại: {e}")
            await self._log(db, "error", f"Telegram gửi thất bại: {e}", conv.pancake_conversation_id)

    async def _send_escalate_telegram(self, conv: Conversation, reason: str):
        """Gửi thông báo escalate cho nhân viên"""
        try:
            msg_text = telegram_service.format_escalate_notification(
                conversation_id=conv.pancake_conversation_id,
                page_id=conv.page_id,
                customer_name=conv.customer_name or "Không rõ",
                reason=reason,
            )
            await telegram_service.send_message(msg_text)
        except Exception as e:
            logger.error(f"Gửi escalate Telegram thất bại: {e}")

    async def _log(
        self,
        db: AsyncSession,
        level: str,
        message: str,
        conversation_id: str = None,
    ):
        """Lưu log vào DB"""
        try:
            log = SystemLog(
                level=LogLevel(level),
                component="conversation_service",
                conversation_id=conversation_id,
                message=message,
            )
            db.add(log)
            await db.commit()
        except Exception:
            pass

    @staticmethod
    def get_today_start_utc() -> datetime:
        """Mốc 00:00:00 hôm nay theo giờ Lào/VN (UTC+7), quy đổi về UTC naive."""
        from datetime import timedelta
        tz_vn = timezone(timedelta(hours=7))
        local_now = datetime.now(tz_vn)
        local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return local_start.astimezone(timezone.utc).replace(tzinfo=None)

    async def get_stats(self, db: AsyncSession) -> dict:
        """Lấy thống kê tổng quan THEO NGÀY (tự động reset về 0 lúc 00:00 UTC+7 mỗi ngày)."""
        from datetime import timedelta
        from sqlalchemy import or_

        today_start = self.get_today_start_utc()
        today_conv_filter = or_(
            Conversation.last_customer_message_at >= today_start,
            Conversation.first_customer_message_at >= today_start,
            Conversation.created_at >= today_start,
        )

        total_convs = (await db.execute(
            select(func.count(Conversation.id)).where(today_conv_filter)
        )).scalar() or 0

        ai_active = (await db.execute(
            select(func.count(Conversation.id)).where(
                today_conv_filter,
                Conversation.status == ConversationStatus.AI_ACTIVE,
            )
        )).scalar() or 0

        closed_convs_today = (await db.execute(
            select(func.count(Conversation.id)).where(
                today_conv_filter,
                Conversation.status == ConversationStatus.CLOSED_ORDER,
            )
        )).scalar() or 0
        orders_today = (await db.execute(
            select(func.count(Order.id)).where(Order.created_at >= today_start)
        )).scalar() or 0
        closed_orders = max(closed_convs_today, orders_today)

        escalated = (await db.execute(
            select(func.count(Conversation.id)).where(
                today_conv_filter,
                Conversation.status == ConversationStatus.ESCALATED,
            )
        )).scalar() or 0

        ai_messages = (await db.execute(
            select(func.count(Message.id)).where(
                Message.sender == MessageSender.AI,
                Message.created_at >= today_start,
            )
        )).scalar() or 0

        conversion_rate = 0.0
        if total_convs > 0:
            conversion_rate = round(closed_orders / total_convs * 100, 1)

        local_date = datetime.now(timezone(timedelta(hours=7))).strftime("%d/%m/%Y")
        return {
            "total_conversations": total_convs,
            "ai_active": ai_active,
            "closed_orders": closed_orders,
            "escalated": escalated,
            "ai_messages_sent": ai_messages,
            "conversion_rate": conversion_rate,
            "stats_date": local_date,
        }


conversation_service = ConversationService()
