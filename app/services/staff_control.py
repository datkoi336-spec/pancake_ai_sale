"""
Staff Control Service - Quản lý logic ưu tiên nhân viên
Đây là chức năng QUAN TRỌNG NHẤT: AI chỉ gửi khi nhân viên không xử lý
"""
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.config import get_settings
from app.models.conversation import Conversation, ConversationStatus
from app.models.staff import StaffControl

logger = logging.getLogger(__name__)
settings = get_settings()

# In-memory lock per conversation (chống race condition)
_conversation_locks: dict[str, asyncio.Lock] = {}
# Thời điểm AI gửi tin gần nhất (rate limiting)
_ai_last_sent: dict[str, datetime] = {}
# Nội dung AI vừa gửi để phân biệt echo từ Pancake với tin nhắn thật của nhân viên
_ai_recent_texts: dict[str, list[tuple[str, datetime]]] = {}


def get_conversation_lock(conversation_id: str) -> asyncio.Lock:
    if conversation_id not in _conversation_locks:
        _conversation_locks[conversation_id] = asyncio.Lock()
    return _conversation_locks[conversation_id]


class StaffControlService:
    """
    Kiểm soát quyền gửi tin:
    1. Nhân viên đang chat → AI không được gửi
    2. Nhân viên vừa gửi tin → lock AI 
    3. Quá STAFF_TAKEOVER_TIMEOUT giây không có nhân viên → AI tiếp quản
    4. Nhân viên tắt AI thủ công → không tự bật lại
    5. Trước mỗi lần gửi → check lại
    """

    async def can_ai_send(
        self,
        db: AsyncSession,
        conversation_id: str,
    ) -> tuple[bool, str]:
        """
        Kiểm tra AI có được phép gửi tin không.
        Returns: (allowed: bool, reason: str)
        """
        # Kiểm tra global AI toggle
        if not settings.AI_ENABLED_GLOBAL:
            return False, "AI đã tắt toàn hệ thống"

        # Lấy conversation
        stmt = select(Conversation).where(
            Conversation.pancake_conversation_id == conversation_id
        )
        result = await db.execute(stmt)
        conv = result.scalar_one_or_none()

        if not conv:
            return False, "Không tìm thấy conversation"

        # AI đã tắt thủ công cho conversation này
        if not conv.ai_enabled:
            return False, "AI đã tắt cho conversation này"

        # Trạng thái không cho phép AI gửi (trừ STAFF_ACTIVE và ESCALATED sẽ hết hạn sau STAFF_TAKEOVER_TIMEOUT)
        if conv.status == ConversationStatus.AI_DISABLED:
            return False, f"Trạng thái conversation: {conv.status}"

        if conv.status == ConversationStatus.ESCALATED:
            ref_time = conv.last_customer_message_at or conv.updated_at
            if ref_time and (datetime.utcnow() - ref_time).total_seconds() < settings.STAFF_TAKEOVER_TIMEOUT:
                return False, f"Trạng thái conversation: {conv.status}"

        # Kiểm tra staff control
        sc_stmt = select(StaffControl).where(
            StaffControl.pancake_conversation_id == conversation_id
        )
        sc_result = await db.execute(sc_stmt)
        staff_ctrl = sc_result.scalar_one_or_none()

        if staff_ctrl:
            if staff_ctrl.ai_manually_disabled:
                return False, "Nhân viên đã tắt AI thủ công"

            if staff_ctrl.staff_active and staff_ctrl.last_staff_action_at:
                # Kiểm tra timeout nhân viên
                elapsed = (datetime.utcnow() - staff_ctrl.last_staff_action_at).total_seconds()
                if elapsed < settings.STAFF_TAKEOVER_TIMEOUT:
                    return False, (
                        f"Nhân viên đang hoạt động "
                        f"(còn {settings.STAFF_TAKEOVER_TIMEOUT - int(elapsed)}s)"
                    )
                else:
                    # Hết timeout → cập nhật trạng thái
                    await self._deactivate_staff(db, staff_ctrl, conv)
        elif conv.status == ConversationStatus.STAFF_ACTIVE:
            conv.status = ConversationStatus.AI_ACTIVE
            await db.commit()

        # Rate limiting: tránh gửi quá nhanh
        last_sent = _ai_last_sent.get(conversation_id)
        if last_sent:
            elapsed = (datetime.utcnow() - last_sent).total_seconds()
            if elapsed < settings.MIN_REPLY_INTERVAL:
                return False, f"Rate limit: chờ {settings.MIN_REPLY_INTERVAL - elapsed:.1f}s"

        return True, "AI được phép gửi"

    async def record_staff_message(
        self,
        db: AsyncSession,
        conversation_id: str,
        staff_name: str = "Nhân viên",
    ):
        """
        Ghi nhận nhân viên vừa gửi tin → lock AI
        Phải gọi khi nhận được tin nhắn từ nhân viên qua webhook/polling
        """
        sc_stmt = select(StaffControl).where(
            StaffControl.pancake_conversation_id == conversation_id
        )
        sc_result = await db.execute(sc_stmt)
        staff_ctrl = sc_result.scalar_one_or_none()

        if not staff_ctrl:
            staff_ctrl = StaffControl(pancake_conversation_id=conversation_id)
            db.add(staff_ctrl)

        staff_ctrl.staff_active = True
        staff_ctrl.last_staff_action_at = datetime.utcnow()
        staff_ctrl.staff_name = staff_name

        # Cập nhật conversation status
        conv_stmt = select(Conversation).where(
            Conversation.pancake_conversation_id == conversation_id
        )
        conv_result = await db.execute(conv_stmt)
        conv = conv_result.scalar_one_or_none()
        if conv:
            conv.status = ConversationStatus.STAFF_ACTIVE
            conv.last_staff_message_at = datetime.utcnow()

        await db.commit()
        logger.info(f"🔒 AI bị lock cho conversation {conversation_id} (nhân viên: {staff_name})")

    async def disable_ai_manual(
        self,
        db: AsyncSession,
        conversation_id: str,
        staff_name: str = "Nhân viên",
    ):
        """Nhân viên tắt AI thủ công - không tự bật lại"""
        sc_stmt = select(StaffControl).where(
            StaffControl.pancake_conversation_id == conversation_id
        )
        sc_result = await db.execute(sc_stmt)
        staff_ctrl = sc_result.scalar_one_or_none()

        if not staff_ctrl:
            staff_ctrl = StaffControl(pancake_conversation_id=conversation_id)
            db.add(staff_ctrl)

        staff_ctrl.ai_manually_disabled = True
        staff_ctrl.staff_name = staff_name

        conv_stmt = select(Conversation).where(
            Conversation.pancake_conversation_id == conversation_id
        )
        conv_result = await db.execute(conv_stmt)
        conv = conv_result.scalar_one_or_none()
        if conv:
            conv.ai_enabled = False
            conv.status = ConversationStatus.AI_DISABLED

        await db.commit()
        logger.info(f"🚫 AI đã bị tắt thủ công cho conversation {conversation_id}")

    async def enable_ai_manual(
        self,
        db: AsyncSession,
        conversation_id: str,
    ):
        """Nhân viên bật lại AI thủ công"""
        sc_stmt = select(StaffControl).where(
            StaffControl.pancake_conversation_id == conversation_id
        )
        sc_result = await db.execute(sc_stmt)
        staff_ctrl = sc_result.scalar_one_or_none()

        if staff_ctrl:
            staff_ctrl.ai_manually_disabled = False
            staff_ctrl.staff_active = False

        conv_stmt = select(Conversation).where(
            Conversation.pancake_conversation_id == conversation_id
        )
        conv_result = await db.execute(conv_stmt)
        conv = conv_result.scalar_one_or_none()
        if conv:
            conv.ai_enabled = True
            conv.status = ConversationStatus.AI_ACTIVE

        await db.commit()
        logger.info(f"✅ AI đã được bật lại cho conversation {conversation_id}")

    async def escalate_to_staff(
        self,
        db: AsyncSession,
        conversation_id: str,
        reason: str = "Khách yêu cầu gặp nhân viên",
    ):
        """Chuyển conversation sang nhân viên xử lý"""
        conv_stmt = select(Conversation).where(
            Conversation.pancake_conversation_id == conversation_id
        )
        conv_result = await db.execute(conv_stmt)
        conv = conv_result.scalar_one_or_none()
        if conv:
            conv.status = ConversationStatus.ESCALATED
            conv.ai_enabled = False

        sc_stmt = select(StaffControl).where(
            StaffControl.pancake_conversation_id == conversation_id
        )
        sc_result = await db.execute(sc_stmt)
        staff_ctrl = sc_result.scalar_one_or_none()
        if not staff_ctrl:
            staff_ctrl = StaffControl(pancake_conversation_id=conversation_id)
            db.add(staff_ctrl)
        staff_ctrl.note = reason

        await db.commit()
        logger.info(f"📣 Escalate conversation {conversation_id}: {reason}")

    async def record_ai_sent(
        self,
        conversation_id: str,
        sent_texts: Optional[list[str]] = None,
        has_photos: bool = False,
    ):
        """Ghi nhận AI vừa gửi tin (rate limiting + chống nhận nhầm echo từ Pancake)"""
        now = datetime.utcnow()
        _ai_last_sent[conversation_id] = now
        entries = [
            (t, ts) for t, ts in _ai_recent_texts.get(conversation_id, [])
            if (now - ts).total_seconds() < 180
        ]
        for txt in (sent_texts or []):
            norm = " ".join((txt or "").split()).strip().lower()[:120]
            if norm:
                entries.append((norm, now))
        if has_photos:
            entries.append(("__ai_photo__", now))
        _ai_recent_texts[conversation_id] = entries

    def is_ai_echo(self, conversation_id: str, message_text: str) -> bool:
        """Kiểm tra tin nhắn STAFF đồng bộ về từ Pancake có phải do chính AI vừa gửi không."""
        entries = _ai_recent_texts.get(conversation_id) or []
        if not entries:
            return False
        now = datetime.utcnow()
        norm = " ".join((message_text or "").split()).strip().lower()[:120]
        if not norm:
            return False
        for saved_norm, ts in entries:
            if (now - ts).total_seconds() > 180:
                continue
            if saved_norm == "__ai_photo__" and "[hình ảnh]" in norm:
                return True
            if saved_norm != "__ai_photo__" and (norm == saved_norm or saved_norm in norm or norm in saved_norm):
                return True
        return False

    async def _deactivate_staff(
        self,
        db: AsyncSession,
        staff_ctrl: StaffControl,
        conv: Conversation,
    ):
        """Hết timeout nhân viên → AI tiếp quản"""
        staff_ctrl.staff_active = False
        conv.status = ConversationStatus.AI_ACTIVE
        await db.commit()
        logger.info(
            f"⏰ Nhân viên timeout, AI tiếp quản conversation "
            f"{conv.pancake_conversation_id}"
        )


staff_control = StaffControlService()
