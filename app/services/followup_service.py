"""
Follow-up Service - Tự động chat lại khách cũ trong ngày
- Bật/tắt và chỉnh câu chat trực tiếp trên Web Dashboard (lưu DB)
- Chỉ nhắn lại tối đa 1 lần/ngày cho khách đã nhắn trong ngày hôm nay nhưng chưa chốt đơn
"""
from datetime import datetime, timedelta, timezone
import logging
import re
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation, ConversationStatus, Message, MessageSender
from app.models.system_log import AppSetting
from app.services.ai_engine import AIEngine
from app.services.pancake_inbox import pancake_inbox

logger = logging.getLogger(__name__)

SETTING_ENABLED = "followup_enabled"
SETTING_DELAY_MINUTES = "followup_delay_minutes"
SETTING_MESSAGE = "followup_message"

DEFAULT_FOLLOWUP_DELAY_MINUTES = 60
DEFAULT_FOLLOWUP_MESSAGE = (
    "ສະບາຍດີ {name} ເຈົ້າ! ບໍ່ທราบວ່າລູກຄ້າຍັງສົນໃຈສິນຄ້າຢູ່ບໍ່ເຈົ້າ? "
    "ຖ້າສົນໃຈສັ່ງຊື້ ສາມາດແຈ້ງເບີໂທ ແລະ ທີ່ຢູ່ (ບ້ານ, ເມືອງ, ແຂວງ) ໃຫ້ນ້ອງໄດ້ເລີຍເດີເຈົ້າ 💛"
)

LOCAL_TZ_OFFSET = timedelta(hours=7)  # UTC+7 (Việt Nam / Lào)


def _to_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _today_start_utc(now_utc: datetime) -> datetime:
    """Tính mốc 00:00:00 hôm nay theo giờ địa phương (UTC+7), quy đổi về UTC naive."""
    local_now = now_utc + LOCAL_TZ_OFFSET
    local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_start - LOCAL_TZ_OFFSET


class FollowupService:
    """Quản lý cấu hình và chạy gửi tin nhắc lại khách cũ trong ngày"""

    async def get_settings(self, db: AsyncSession) -> dict:
        keys = [SETTING_ENABLED, SETTING_DELAY_MINUTES, SETTING_MESSAGE]
        rows = (
            await db.execute(select(AppSetting).where(AppSetting.key.in_(keys)))
        ).scalars().all()
        kv = {r.key: r.value for r in rows}

        enabled = kv.get(SETTING_ENABLED, "false").lower() == "true"
        try:
            delay_minutes = max(1, int(kv.get(SETTING_DELAY_MINUTES, DEFAULT_FOLLOWUP_DELAY_MINUTES)))
        except (TypeError, ValueError):
            delay_minutes = DEFAULT_FOLLOWUP_DELAY_MINUTES
        message = kv.get(SETTING_MESSAGE) or DEFAULT_FOLLOWUP_MESSAGE

        return {
            "enabled": enabled,
            "delay_minutes": delay_minutes,
            "message": message,
        }

    async def save_settings(
        self,
        db: AsyncSession,
        enabled: bool,
        delay_minutes: int,
        message: str,
    ) -> dict:
        clean_delay = max(1, min(int(delay_minutes), 1440))
        clean_msg = (message or "").strip() or DEFAULT_FOLLOWUP_MESSAGE

        updates = {
            SETTING_ENABLED: "true" if enabled else "false",
            SETTING_DELAY_MINUTES: str(clean_delay),
            SETTING_MESSAGE: clean_msg,
        }
        for k, v in updates.items():
            existing = (
                await db.execute(select(AppSetting).where(AppSetting.key == k))
            ).scalar_one_or_none()
            if existing:
                existing.value = v
                existing.updated_at = datetime.utcnow()
            else:
                db.add(AppSetting(key=k, value=v))

        await db.commit()
        return {
            "enabled": enabled,
            "delay_minutes": clean_delay,
            "message": clean_msg,
        }

    async def count_today_followups(self, db: AsyncSession) -> int:
        now_utc = datetime.utcnow()
        today_start = _today_start_utc(now_utc)
        stmt = select(func.count(Conversation.id)).where(
            Conversation.last_followup_at.is_not(None),
            Conversation.last_followup_at >= today_start,
        )
        return (await db.execute(stmt)).scalar() or 0

    async def run_daily_followup(self, db: AsyncSession, force: bool = False) -> int:
        """
        Kiểm tra và gửi tin nhắn lại cho khách cũ trong ngày chưa chốt đơn.
        Trả về số hội thoại đã gửi thành công.
        """
        cfg = await self.get_settings(db)
        if not force and not cfg["enabled"]:
            return 0

        now_utc = datetime.utcnow()
        today_start = _today_start_utc(now_utc)
        cutoff = now_utc - timedelta(minutes=cfg["delay_minutes"])

        stmt = select(Conversation).where(
            Conversation.ai_enabled == True,
            Conversation.status.in_([ConversationStatus.AI_ACTIVE, ConversationStatus.STAFF_ACTIVE]),
            Conversation.order_notified == False,
            Conversation.last_customer_message_at.is_not(None),
            Conversation.last_customer_message_at >= today_start,
        )
        convs = (await db.execute(stmt)).scalars().all()

        sent_count = 0
        for conv in convs:
            # Đã có số điện thoại (trong hồ sơ hoặc trong tin nhắn khách) thì không tự động chat lại
            if await self._customer_has_phone(db, conv):
                continue

            # Đã chat lại trong ngày hôm nay rồi thì bỏ qua (tối đa 1 lần/ngày)
            last_fu = _to_naive_utc(conv.last_followup_at)
            if last_fu and last_fu >= today_start:
                continue

            # Kiểm tra mốc hoạt động cuối cùng đã quá delay_minutes chưa
            timestamps = [
                _to_naive_utc(conv.last_customer_message_at),
                _to_naive_utc(conv.last_ai_message_at),
                _to_naive_utc(conv.last_staff_message_at),
            ]
            valid_ts = [t for t in timestamps if t is not None]
            if not valid_ts:
                continue
            last_activity = max(valid_ts)
            if last_activity > cutoff:
                continue

            cust_name = (conv.customer_name or "ລູກຄ້າ").strip()
            text = cfg["message"].replace("{name}", cust_name)

            try:
                await pancake_inbox.send_message(conv.pancake_conversation_id, text)
                db.add(Message(
                    conversation_id=conv.id,
                    sender=MessageSender.AI,
                    content=text,
                    processed=True,
                ))
                conv.last_followup_at = now_utc
                conv.last_ai_message_at = now_utc
                await db.commit()
                sent_count += 1
                logger.info(f"🔁 Đã chat lại khách cũ trong ngày: {conv.pancake_conversation_id}")
            except Exception as e:
                logger.error(f"❌ Lỗi chat lại khách cũ {conv.pancake_conversation_id}: {e}")

        return sent_count

    async def _customer_has_phone(self, db: AsyncSession, conv: Conversation) -> bool:
        """Kiểm tra khách đã có SĐT trong DB hoặc đã từng nhắn SĐT trong hội thoại."""
        if (conv.customer_phone or "").strip():
            return True
        stmt = (
            select(Message.content)
            .where(
                Message.conversation_id == conv.id,
                Message.sender == MessageSender.CUSTOMER,
            )
            .order_by(Message.created_at.desc())
            .limit(20)
        )
        cust_texts = (await db.execute(stmt)).scalars().all()
        return any(
            t and re.search(AIEngine.PHONE_PATTERN, t)
            for t in cust_texts
        )


followup_service = FollowupService()
