"""
Conversation Service - Xử lý toàn bộ luồng hội thoại
Điều phối: Pancake → AI → Staff Control → Telegram
"""
import asyncio
import json
import logging
import re
from datetime import datetime
from typing import Optional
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

        msg = Message(
            conversation_id=conversation.id,
            pancake_message_id=pancake_message_id,
            sender=sender,
            content=content,
            raw_payload=json.dumps(raw_payload) if raw_payload else None,
        )
        db.add(msg)

        # Cập nhật timestamp conversation
        now = datetime.utcnow()
        if sender == MessageSender.CUSTOMER:
            conversation.last_customer_message_at = now
        elif sender == MessageSender.STAFF:
            conversation.last_staff_message_at = now
        elif sender == MessageSender.AI:
            conversation.last_ai_message_at = now

        return msg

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

            # 2. Xác định sender enum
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

            # 4. Nếu là tin nhân viên → lock AI
            if sender_type == "staff":
                await staff_control.record_staff_message(
                    db, pancake_conversation_id, sender_name or "Nhân viên"
                )
                logger.info(f"📨 Nhân viên gửi tin trong {pancake_conversation_id}")
                return

            # 5. Nếu không phải khách → bỏ qua
            if sender_type != "customer":
                return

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

    async def send_persistent_followup(self, db: AsyncSession, conv: Conversation) -> bool:
        """
        Chế độ bám sát khách: khi khách mới đã xem tin nhắn qua 15 giây mà chưa trả lời,
        tự động báo giá, thuyết phục theo tiêu chí sản phẩm và xin địa chỉ + SĐT.
        """
        pancake_conversation_id = conv.pancake_conversation_id
        lock = get_conversation_lock(pancake_conversation_id)
        async with lock:
            from app.models.system_log import AppSetting
            pf_row = (
                await db.execute(select(AppSetting).where(AppSetting.key == "persistent_follow_enabled"))
            ).scalar_one_or_none()
            if pf_row is not None and (pf_row.value or "").lower() != "true":
                return False

            can_send, _ = await staff_control.can_ai_send(db, pancake_conversation_id)
            if not can_send or not conv.ai_enabled or conv.status not in (
                ConversationStatus.AI_ACTIVE,
                ConversationStatus.STAFF_ACTIVE,
            ):
                return False
            last_shop_at = max(
                [dt for dt in (conv.last_ai_message_at, conv.last_staff_message_at) if dt is not None],
                default=None,
            )
            if last_shop_at is None:
                return False
            if conv.last_customer_message_at and conv.last_customer_message_at > last_shop_at:
                return False

            cust_stmt = (
                select(Message.content)
                .where(Message.conversation_id == conv.id, Message.sender == MessageSender.CUSTOMER)
                .order_by(Message.created_at.desc())
                .limit(10)
            )
            cust_msgs = list((await db.execute(cust_stmt)).scalars().all())
            if ai_engine.has_phone_and_address(cust_msgs):
                return False

            from app.services.product_service import product_service
            matched_product = None
            product_code = None
            hist_stmt = (
                select(Message.sender, Message.content, Message.raw_payload)
                .where(Message.conversation_id == conv.id)
                .order_by(Message.created_at.asc())
                .limit(10)
            )
            hist_rows = (await db.execute(hist_stmt)).all()
            for _, h_content, h_raw in hist_rows:
                att_src = ""
                if h_content and h_content.startswith("[Quảng cáo/Đính kèm]:"):
                    att_src = h_content
                if h_raw:
                    att_src += "\n" + h_raw
                if att_src.strip():
                    product_code = product_service.extract_product_code("", att_src)
                    if product_code:
                        break
            if not product_code:
                for h_sender, h_content, _ in hist_rows:
                    if h_sender == MessageSender.CUSTOMER and h_content:
                        product_code = product_service.extract_product_code(h_content, "")
                        if product_code:
                            break
            if product_code:
                matched_product = await product_service.get_product_by_code(db, product_code)

            reply_text = await ai_engine.generate_persuasive_followup(
                db, conv, matched_product=matched_product
            )
            if not reply_text:
                return False

            try:
                await pancake_inbox.send_message(pancake_conversation_id, reply_text)
                await staff_control.record_ai_sent(pancake_conversation_id)
                await self.save_message(db, conv, MessageSender.AI, reply_text)
                await db.commit()
                logger.info(f"🎯 Đã gửi tin bám sát khách (>15s đã xem) cho {pancake_conversation_id}")
                return True
            except PancakeAPIError as e:
                await self._log(db, "error", f"Gửi tin bám sát khách thất bại: {e}", pancake_conversation_id)
                return False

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
            # 6a. Kiểm tra NGAY TỪ ĐẦU: nếu khách đã gửi đủ SĐT + địa chỉ (kể cả ngay tin nhắn đầu tiên)
            # thì KHÔNG gửi mẫu tự động hay AI nữa — chốt im lặng để sale tự lên đơn!
            cust_stmt = (
                select(Message.content)
                .where(
                    Message.conversation_id == conv.id,
                    Message.sender == MessageSender.CUSTOMER,
                )
                .order_by(Message.created_at.desc())
                .limit(10)
            )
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

            # 6b. Kiểm tra mã sản phẩm xuất hiện ở bất kỳ đâu trong bài quảng cáo hoặc tin nhắn khách
            from app.services.product_service import product_service
            matched_product = await product_service.find_product_in_text(db, "", attachment_text)
            if not matched_product:
                matched_product = await product_service.find_product_in_text(db, message_text, "")

            if not matched_product:
                hist_stmt = (
                    select(Message.sender, Message.content, Message.raw_payload)
                    .where(Message.conversation_id == conv.id)
                    .order_by(Message.created_at.asc())
                    .limit(10)
                )
                hist_rows = (await db.execute(hist_stmt)).all()
                # Pass 1: Ưu tiên đọc từ bài quảng cáo / đính kèm
                for h_sender, h_content, h_raw in hist_rows:
                    att_src = ""
                    if h_content and h_content.startswith("[Quảng cáo/Đính kèm]:"):
                        att_src = h_content
                    if h_raw:
                        att_src += "\n" + h_raw
                    if att_src.strip():
                        matched_product = await product_service.find_product_in_text(db, "", att_src)
                        if matched_product:
                            break
                # Pass 2: Tìm trong tin nhắn khách hàng
                if not matched_product:
                    for h_sender, h_content, _ in hist_rows:
                        if h_sender == MessageSender.CUSTOMER and h_content:
                            matched_product = await product_service.find_product_in_text(db, h_content, "")
                            if matched_product:
                                break

            product_code = matched_product.code if matched_product else None
            if matched_product:
                logger.info(f"🏷️ Khớp mã sản phẩm {product_code} → {matched_product.name}")

            # 6c. Nếu khách gửi tin nhắn thoại (audio) → báo giá sản phẩm + câu cam kết + xin địa chỉ
            if self._is_audio_message(message_text, attachment_text, getattr(msg, "raw_payload", None)):
                lang = Language.LAO if settings.FORCE_LAO_ONLY else ai_engine.detect_language(message_text)
                conv.detected_language = lang
                await db.commit()

                if matched_product:
                    price_line = (
                        f"💰 ລາຄາ: {matched_product.price:,.0f} ກີບ"
                        if matched_product.price and matched_product.price > 0
                        else "💰 ລາຄາໂປຣໂມຊັນພິເສດ (ສົ່ງຟຣີ)"
                    )
                    audio_reply = (
                        f"ສະບາຍດີ {conv.customer_name or ''} ເຈົ້າ! 🙏\n"
                        f"🏷️ ສິນຄ້າ: {matched_product.name}\n"
                        f"{price_line}\n\n"
                        "✅ ຮັບປະກັນສິນຄ້າແທ້ 100%, ລູກຄ້າສາມາດກວດເບິ່ງສິນຄ້າກ່ອນຊຳລະເງິນໄດ້.\n"
                        "✅ ຮອງຮັບການປ່ຽນ ຫຼື ຄືນສິນຄ້າພາຍໃນ 7 ມື້ ຖ້າສິນຄ້າມີບັນຫາ ຫຼື ບໍ່ຕົງຕາມທີ່ໂຄສະນາ.\n"
                        "✅ ມີບໍລິການເກັບເງິນປາຍທາງ ແລະ ສົ່ງຟຣີທົ່ວປະເທດ.\n\n"
                        "📍 ລູກຄ້າສົນໃຈສັ່ງຊື້ ກະລຸນາສົ່ງ ທີ່ຢູ່ (ບ້ານ, ເມືອງ, ແຂວງ) ແລະ ເບີໂທລະສັບ ເພື່ອໃຫ້ຮ້ານຈັດສົ່ງສິນຄ້າໃຫ້ເດີ້ເຈົ້າ 🙏"
                    )
                else:
                    audio_reply = (
                        f"ສະບາຍດີ {conv.customer_name or ''} ເຈົ້າ! 🙏\n"
                        "✅ ຮັບປະກັນສິນຄ້າແທ້ 100%, ລູກຄ້າສາມາດກວດເບິ່ງສິນຄ້າກ່ອນຊຳລະເງິນໄດ້.\n"
                        "✅ ຮອງຮັບການປ່ຽນ ຫຼື ຄືນສິນຄ້າພາຍໃນ 7 ມື້ ຖ້າສິນຄ້າມີບັນຫາ ຫຼື ບໍ່ຕົງຕາມທີ່ໂຄສະນາ.\n"
                        "✅ ມີບໍລິການເກັບເງິນປາຍທາງ ແລະ ສົ່ງຟຣີທົ່ວປະເທດ.\n\n"
                        "📍 ລູກຄ້າສົນໃຈສິນຄ້າໂຕໃດ ກະລຸນາແຈ້ງຊື່/ລະຫັດສິນຄ້າ ພ້ອມສົ່ງ ທີ່ຢູ່ (ບ້ານ, ເມືອງ, ແຂວງ) ແລະ ເບີໂທລະສັບ ເພື່ອໃຫ້ຮ້ານແຈ້ງລາຄາ ແລະ ຈັດສົ່ງໃຫ້ເດີ້ເຈົ້າ 🙏"
                    )

                audio_photos = None
                if (
                    conv.last_ai_message_at is None
                    and matched_product
                    and matched_product.image_url
                ):
                    urls = [u.strip() for u in matched_product.image_url.split() if u.strip().startswith("http")]
                    if urls:
                        audio_photos = urls

                try:
                    await pancake_inbox.send_message(
                        pancake_conversation_id, audio_reply, content_urls=audio_photos
                    )
                    await staff_control.record_ai_sent(pancake_conversation_id)
                    await self.save_message(db, conv, MessageSender.AI, audio_reply)
                    msg.processed = True
                    await db.commit()
                    logger.info(f"🎙️ Đã trả lời tin nhắn audio (giá + cam kết + xin địa chỉ) cho {pancake_conversation_id}")
                except PancakeAPIError as e:
                    await self._log(db, "error", f"Gửi tin trả lời audio thất bại: {e}", pancake_conversation_id)
                return

            # 6c-bis. Nếu khách hỏi về điểm đến / giao hàng / ship / COD / nhà xe → gửi câu mẫu + ảnh cam kết
            # (Khách mới chưa nhận mẫu sản phẩm của mã thì ưu tiên gửi câu chat + ảnh của mã sản phẩm trước)
            is_new_with_product = (
                conv.last_ai_message_at is None
                and matched_product is not None
                and bool(matched_product.auto_reply_template)
            )
            if not is_new_with_product and self._is_delivery_destination_query(message_text):
                import os
                lang = Language.LAO if settings.FORCE_LAO_ONLY else ai_engine.detect_language(message_text)
                conv.detected_language = lang
                delivery_reply = (
                    "ລົບກວນຂໍເບີໂທ ແລະ ທີ່ຢູ່ຂອງທ່ານແດ່ເດີ້ ເພື່ອທາງຮ້ານຈະໄດ້ຈັດສົ່ງສິນຄ້າໃຫ້ທ່ານໄດ້ຖືກຕ້ອງ ຂອບໃຈຫຼາຍໆເດີ້ ❤️\n"
                    "ມີເກັບປາຍທາງ ແລະ ຟຮີຄ່າສົ່ງເຈົ້າ  ( ບໍລິສັດ ຢູນິເທວ, ອານຸສິດ ແລະ ຮຸ່ງອາລຸນ )"
                )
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

            # Nếu có tin nhắn tự động cài sẵn cho mã SP và khách mới nhắn lần đầu (hoặc gõ trực tiếp /MÃ)
            # Nhưng nếu sale ĐÃ gửi câu trả lời nhanh / thông tin SP rồi thì KHÔNG gửi lại mẫu nữa → chuyển sang AI chat với khách
            is_direct_code_cmd = bool(
                product_code and message_text.strip().upper().startswith(f"/{product_code}")
            )
            staff_sent_qr = False
            if matched_product and matched_product.auto_reply_template and not is_direct_code_cmd:
                staff_sent_qr = await self._staff_already_sent_quick_reply(db, conv.id, product_code)
                if staff_sent_qr:
                    logger.info(
                        f"💬 Sale đã gửi câu trả lời nhanh ở {pancake_conversation_id} → bỏ qua mẫu tự động, chuyển AI chat với khách"
                    )

            if (
                matched_product
                and matched_product.auto_reply_template
                and not staff_sent_qr
                and (conv.last_ai_message_at is None or is_direct_code_cmd)
            ):
                lang = ai_engine.detect_language(message_text)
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
                    for step in steps:
                        s_text = (step.get("text") or "").replace("#{FULL_NAME}", cust_name).strip()
                        s_photos = step.get("photos") or []
                        if not s_text and not s_photos:
                            continue
                        await pancake_inbox.send_message(
                            pancake_conversation_id, s_text, content_urls=s_photos or None
                        )
                        if s_text:
                            sent_texts.append(s_text)

                    await staff_control.record_ai_sent(pancake_conversation_id)
                    await self.save_message(
                        db, conv, MessageSender.AI, "\n\n".join(sent_texts) or "[Đã gửi ảnh sản phẩm]"
                    )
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
                    .order_by(Message.created_at.desc())
                    .limit(10)
                )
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
                    await staff_control.record_ai_sent(pancake_conversation_id)
                    # Lưu tin AI vào DB
                    await self.save_message(
                        db, conv, MessageSender.AI, reply_text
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
                await self._handle_order_confirmed(db, conv, order_data or {}, lang)

            # Đánh dấu đã xử lý
            msg.processed = True
            await db.commit()

    async def _staff_already_sent_quick_reply(
        self,
        db: AsyncSession,
        conversation_id: int,
        product_code: Optional[str] = None,
    ) -> bool:
        """
        Kiểm tra sale đã gửi câu trả lời nhanh / thông tin sản phẩm trước đó chưa
        (bỏ qua lời chào tự động ngắn của Pancake như 'ສະບາຍດີ ... DMT53').
        """
        stmt = (
            select(Message.content)
            .where(
                Message.conversation_id == conversation_id,
                Message.sender == MessageSender.STAFF,
            )
            .order_by(Message.created_at.desc())
            .limit(20)
        )
        staff_msgs = (await db.execute(stmt)).scalars().all()
        code_upper = (product_code or "").upper()
        for content in staff_msgs:
            text = (content or "").strip()
            if not text:
                continue
            # Bỏ qua card quảng cáo đính kèm, thông báo trả lời quảng cáo, và lời chào mẫu DMT53 của Pancake
            if text.startswith("[Quảng cáo/Đính kèm]:"):
                continue
            if "đã trả lời một quảng cáo" in text.lower():
                continue
            if "dmt53" in text.lower() and len(text) < 120 and "\n" not in text:
                continue
            if (
                len(text) >= 120
                or "\n" in text
                or re.search(r'\d+[.,]000|ກີບ|\bkip\b', text, re.IGNORECASE)
                or "HV0" in text.upper()
                or (code_upper and code_upper in text.upper())
            ):
                return True
        return False

    async def _handle_order_confirmed(
        self,
        db: AsyncSession,
        conv: Conversation,
        order_data: dict,
        lang: Language,
    ):
        """Xử lý khi khách xác nhận mua - lưu đơn và gửi Telegram"""
        # Chống gửi trùng
        if conv.order_notified:
            logger.warning(f"Đơn hàng conv {conv.pancake_conversation_id} đã thông báo rồi")
            return

        items = order_data.get("items", [])
        total = float(order_data.get("total_amount") or 0)
        shipping = float(order_data.get("shipping_fee") or 0)

        # Lưu đơn vào DB
        order = Order(
            conversation_id=conv.id,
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

    async def get_stats(self, db: AsyncSession) -> dict:
        """Lấy thống kê tổng quan cho dashboard"""
        total_convs = (await db.execute(select(func.count(Conversation.id)))).scalar() or 0
        ai_active = (await db.execute(
            select(func.count(Conversation.id)).where(
                Conversation.status == ConversationStatus.AI_ACTIVE
            )
        )).scalar() or 0
        closed_orders = (await db.execute(
            select(func.count(Conversation.id)).where(
                Conversation.status == ConversationStatus.CLOSED_ORDER
            )
        )).scalar() or 0
        escalated = (await db.execute(
            select(func.count(Conversation.id)).where(
                Conversation.status == ConversationStatus.ESCALATED
            )
        )).scalar() or 0
        ai_messages = (await db.execute(
            select(func.count(Message.id)).where(Message.sender == MessageSender.AI)
        )).scalar() or 0

        conversion_rate = 0
        if total_convs > 0:
            conversion_rate = round(closed_orders / total_convs * 100, 1)

        return {
            "total_conversations": total_convs,
            "ai_active": ai_active,
            "closed_orders": closed_orders,
            "escalated": escalated,
            "ai_messages_sent": ai_messages,
            "conversion_rate": conversion_rate,
        }


conversation_service = ConversationService()
