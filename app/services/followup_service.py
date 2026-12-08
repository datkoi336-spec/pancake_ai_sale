"""
Follow-up & Schedule Service - Hệ thống Follow-up tự động 3 mốc bằng tiếng Lào & Quản lý khung giờ hoạt động.
- Mốc 1 (30 phút): Xin thông tin khách hàng (khi chưa đặt hàng, chưa có SĐT/địa chỉ).
- Mốc 2 (2 tiếng): Tạo niềm tin & cam kết (khi chưa chốt đơn, chưa từ chối).
- Mốc 3 (4 tiếng): Ưu đãi giảm giá (mặc định 15.000 Kip, khi chưa đặt hàng, chưa từ chối).
- Khung giờ hoạt động mặc định: 08:00 - 22:00 (Asia/Vientiane UTC+7).
  Ngoài giờ: tự động đưa vào hàng đợi; đến giờ hoạt động: kiểm tra lại đơn/trả lời rồi gửi.
"""
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation, ConversationStatus, Message, MessageSender
from app.models.order import Order
from app.models.system_log import AppSetting, FollowupRecord
from app.services.ai_engine import AIEngine, ai_engine
from app.services.pancake_inbox import pancake_inbox

logger = logging.getLogger(__name__)

# Setting keys
SETTING_ENABLED = "followup_enabled"
SETTING_30M_ENABLED = "followup_30m_enabled"
SETTING_2H_ENABLED = "followup_2h_enabled"
SETTING_4H_ENABLED = "followup_4h_enabled"
SETTING_30M_MINUTES = "followup_30m_minutes"
SETTING_2H_MINUTES = "followup_2h_minutes"
SETTING_4H_MINUTES = "followup_4h_minutes"
SETTING_30M_MESSAGE = "followup_30m_message"
SETTING_2H_MESSAGE = "followup_2h_message"
SETTING_4H_MESSAGE = "followup_4h_message"
SETTING_30M_PHOTO = "followup_30m_photo"
SETTING_2H_PHOTO = "followup_2h_photo"
SETTING_4H_PHOTO = "followup_4h_photo"
SETTING_DISCOUNT_KIP = "followup_discount_kip"

SETTING_SCHEDULE_ENABLED = "schedule_enabled"
SETTING_SCHEDULE_START = "schedule_start"
SETTING_SCHEDULE_END = "schedule_end"
SETTING_SCHEDULE_DAYS = "schedule_days"

# Legacy keys kept for backward compatibility
SETTING_DELAY_MINUTES = "followup_delay_minutes"
SETTING_MESSAGE = "followup_message"

DEFAULT_30M_MESSAGE = (
    "ສະບາຍດີເຈົ້າ ❤️ ລູກຄ້າສົນໃຈສິນຄ້າຢູ່ບໍ່ເຈົ້າ? "
    "ຖ້າສົນໃຈ ສາມາດຝາກຊື່ ເບີໂທ ແລະ ທີ່ຢູ່ຮັບເຄື່ອງໄວ້ໄດ້ເລີຍເດີ ທາງຮ້ານຈະຈັດສົ່ງໃຫ້ເຈົ້າ ❤️"
)
DEFAULT_2H_MESSAGE = (
    "❤️ ລູກຄ້າສາມາດສັ່ງຊື້ກັບທາງຮ້ານໄດ້ຢ່າງສະບາຍໃຈເດີ "
    "ສິນຄ້າຕົງປົກຕາມຮູບ ສາມາດກວດເບິ່ງສິນຄ້າກ່ອນຈ່າຍເງິນໄດ້ "
    "ຖ້າມີບັນຫາທາງຮ້ານພ້ອມດູແລເຈົ້າ ❤️"
)
DEFAULT_4H_MESSAGE = (
    "🎁 ມີໂປຣໂມຊັນພິເສດມາຝາກເຈົ້າ! "
    "ທາງຮ້ານຫຼຸດໃຫ້ພິເສດ {discount} ກີບ ສຳລັບທຸກອໍເດີເລີຍເຈົ້າ ❤️ "
    "ສົນໃຈຮັບສ່ວນຫຼຸດນີ້ບໍ່ເຈົ້າ?"
)
DEFAULT_DISCOUNT_KIP = 15000

STAGE_DELAYS = {
    "30m": timedelta(minutes=30),
    "2h": timedelta(hours=2),
    "4h": timedelta(hours=4),
}

DECLINE_KEYWORDS = (
    "ບໍ່ເອົາ", "ບໍ່ສົນໃຈ", "ບໍ່ຊື້", "ຍົກເລີກ", "ບໍ່ຕ້ອງການ", "ເຊົາ",
    "không mua", "không lấy", "không cần", "thôi", "hủy", "không đặt",
    "ไม่เอา", "ไม่ซื้อ", "ไม่สนใจ", "ยกเลิก",
)

try:
    VIENTIANE_TZ = ZoneInfo("Asia/Vientiane")
except Exception:
    VIENTIANE_TZ = timezone(timedelta(hours=7))


def _to_naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _utc_to_vientiane(now_utc: datetime) -> datetime:
    if now_utc.tzinfo is None:
        aware = now_utc.replace(tzinfo=timezone.utc)
    else:
        aware = now_utc
    return aware.astimezone(VIENTIANE_TZ)


def _format_kip(amount: int) -> str:
    return f"{max(0, int(amount)):,}".replace(",", ".")


def _parse_hhmm(val: str, default_h: int, default_m: int) -> tuple[int, int]:
    try:
        parts = (val or "").strip().split(":")
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except Exception:
        pass
    return default_h, default_m


class FollowupService:
    """Quản lý Follow-up tự động 3 mốc (30p / 2h / 4h) & Khung giờ hoạt động Asia/Vientiane"""

    async def get_settings(self, db: AsyncSession) -> dict:
        keys = [
            SETTING_ENABLED,
            SETTING_30M_ENABLED,
            SETTING_2H_ENABLED,
            SETTING_4H_ENABLED,
            SETTING_30M_MINUTES,
            SETTING_2H_MINUTES,
            SETTING_4H_MINUTES,
            SETTING_30M_MESSAGE,
            SETTING_2H_MESSAGE,
            SETTING_4H_MESSAGE,
            SETTING_30M_PHOTO,
            SETTING_2H_PHOTO,
            SETTING_4H_PHOTO,
            SETTING_DISCOUNT_KIP,
            SETTING_SCHEDULE_ENABLED,
            SETTING_SCHEDULE_START,
            SETTING_SCHEDULE_END,
            SETTING_SCHEDULE_DAYS,
            SETTING_DELAY_MINUTES,
            SETTING_MESSAGE,
        ]
        rows = (await db.execute(select(AppSetting).where(AppSetting.key.in_(keys)))).scalars().all()
        kv = {r.key: r.value for r in rows}

        def _bool(k: str, default: bool) -> bool:
            if k not in kv:
                return default
            return (kv[k] or "").strip().lower() == "true"

        def _int(k: str, default: int, min_val: int = 1) -> int:
            try:
                return max(min_val, int(kv.get(k, default)))
            except (TypeError, ValueError):
                return default

        discount_kip = _int(SETTING_DISCOUNT_KIP, DEFAULT_DISCOUNT_KIP, 0)

        try:
            days = json.loads(kv.get(SETTING_SCHEDULE_DAYS, "[0,1,2,3,4,5,6]"))
            if not isinstance(days, list):
                days = [0, 1, 2, 3, 4, 5, 6]
            days = [int(d) for d in days if 0 <= int(d) <= 6]
        except Exception:
            days = [0, 1, 2, 3, 4, 5, 6]

        start_str = kv.get(SETTING_SCHEDULE_START, "08:00") or "08:00"
        end_str = kv.get(SETTING_SCHEDULE_END, "22:00") or "22:00"

        return {
            "enabled": _bool(SETTING_ENABLED, False),
            "stage_30m_enabled": _bool(SETTING_30M_ENABLED, True),
            "stage_2h_enabled": _bool(SETTING_2H_ENABLED, True),
            "stage_4h_enabled": _bool(SETTING_4H_ENABLED, True),
            "stage_30m_minutes": _int(SETTING_30M_MINUTES, 30, 1),
            "stage_2h_minutes": _int(SETTING_2H_MINUTES, 120, 1),
            "stage_4h_minutes": _int(SETTING_4H_MINUTES, 240, 1),
            "message_30m": kv.get(SETTING_30M_MESSAGE) or DEFAULT_30M_MESSAGE,
            "message_2h": kv.get(SETTING_2H_MESSAGE) or DEFAULT_2H_MESSAGE,
            "message_4h": kv.get(SETTING_4H_MESSAGE) or DEFAULT_4H_MESSAGE,
            "photo_30m": (kv.get(SETTING_30M_PHOTO) or "").strip(),
            "photo_2h": (kv.get(SETTING_2H_PHOTO) or "").strip(),
            "photo_4h": (kv.get(SETTING_4H_PHOTO) or "").strip(),
            "discount_kip": discount_kip,
            "schedule_enabled": _bool(SETTING_SCHEDULE_ENABLED, False),
            "schedule_start": start_str,
            "schedule_end": end_str,
            "schedule_days": days,
            "timezone": "Asia/Vientiane (UTC+7)",
        }

    async def save_settings(self, db: AsyncSession, data: dict) -> dict:
        discount_kip = max(0, int(data.get("discount_kip", DEFAULT_DISCOUNT_KIP)))
        sh, sm = _parse_hhmm(str(data.get("schedule_start", "08:00")), 8, 0)
        eh, em = _parse_hhmm(str(data.get("schedule_end", "22:00")), 22, 0)
        raw_days = data.get("schedule_days", [0, 1, 2, 3, 4, 5, 6])
        days = sorted({int(d) for d in raw_days if 0 <= int(d) <= 6})

        updates = {
            SETTING_ENABLED: "true" if data.get("enabled", True) else "false",
            SETTING_30M_ENABLED: "true" if data.get("stage_30m_enabled", True) else "false",
            SETTING_2H_ENABLED: "true" if data.get("stage_2h_enabled", True) else "false",
            SETTING_4H_ENABLED: "true" if data.get("stage_4h_enabled", True) else "false",
            SETTING_30M_MINUTES: str(max(1, int(data.get("stage_30m_minutes", 30) or 30))),
            SETTING_2H_MINUTES: str(max(1, int(data.get("stage_2h_minutes", 120) or 120))),
            SETTING_4H_MINUTES: str(max(1, int(data.get("stage_4h_minutes", 240) or 240))),
            SETTING_30M_MESSAGE: (data.get("message_30m") or "").strip() or DEFAULT_30M_MESSAGE,
            SETTING_2H_MESSAGE: (data.get("message_2h") or "").strip() or DEFAULT_2H_MESSAGE,
            SETTING_4H_MESSAGE: (data.get("message_4h") or "").strip() or DEFAULT_4H_MESSAGE,
            SETTING_30M_PHOTO: (data.get("photo_30m") or "").strip(),
            SETTING_2H_PHOTO: (data.get("photo_2h") or "").strip(),
            SETTING_4H_PHOTO: (data.get("photo_4h") or "").strip(),
            SETTING_DISCOUNT_KIP: str(discount_kip),
            SETTING_SCHEDULE_ENABLED: "true" if data.get("schedule_enabled", False) else "false",
            SETTING_SCHEDULE_START: f"{sh:02d}:{sm:02d}",
            SETTING_SCHEDULE_END: f"{eh:02d}:{em:02d}",
            SETTING_SCHEDULE_DAYS: json.dumps(days),
        }

        for k, v in updates.items():
            existing = (await db.execute(select(AppSetting).where(AppSetting.key == k))).scalar_one_or_none()
            if existing:
                existing.value = v
                existing.updated_at = datetime.utcnow()
            else:
                db.add(AppSetting(key=k, value=v))
        await db.commit()
        return await self.get_settings(db)

    def is_within_schedule(self, now_utc: Optional[datetime], cfg: dict) -> tuple[bool, str]:
        """Follow-up chạy liên tục 24/7 khi được bật."""
        return True, "Chạy 24/7"

    def render_stage_message(self, stage: str, cfg: dict, customer_name: str = "") -> str:
        name = (customer_name or "ລູກຄ້າ").strip()
        discount_txt = _format_kip(cfg.get("discount_kip", DEFAULT_DISCOUNT_KIP))
        if stage == "30m":
            tpl = cfg.get("message_30m") or DEFAULT_30M_MESSAGE
        elif stage == "2h":
            tpl = cfg.get("message_2h") or DEFAULT_2H_MESSAGE
        else:
            tpl = cfg.get("message_4h") or DEFAULT_4H_MESSAGE
            if "{discount}" in tpl:
                tpl = tpl.replace("{discount}", discount_txt)
            elif "15.000" in tpl and discount_txt != "15.000":
                tpl = tpl.replace("15.000", discount_txt)
        return tpl.replace("{name}", name)

    async def count_today_followups(self, db: AsyncSession) -> int:
        now_utc = datetime.utcnow()
        local_now = _utc_to_vientiane(now_utc)
        local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start = local_start.astimezone(timezone.utc).replace(tzinfo=None)
        stmt = select(func.count(FollowupRecord.id)).where(
            FollowupRecord.status == "sent",
            FollowupRecord.sent_at >= today_start,
        )
        return (await db.execute(stmt)).scalar() or 0

    async def count_queued_followups(self, db: AsyncSession) -> int:
        stmt = select(func.count(FollowupRecord.id)).where(FollowupRecord.status == "queued")
        return (await db.execute(stmt)).scalar() or 0

    async def get_followup_history(self, db: AsyncSession, limit: int = 30) -> list[dict]:
        stmt = (
            select(FollowupRecord)
            .order_by(FollowupRecord.created_at.desc())
            .limit(limit)
        )
        rows = (await db.execute(stmt)).scalars().all()
        return [
            {
                "id": r.id,
                "conversation_id": r.pancake_conversation_id,
                "customer_name": r.customer_name or "Khách hàng",
                "stage": r.stage,
                "status": r.status,
                "message_text": r.message_text,
                "scheduled_at": r.scheduled_at.isoformat() if r.scheduled_at else None,
                "sent_at": r.sent_at.isoformat() if r.sent_at else None,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]

    async def _customer_has_ordered(self, db: AsyncSession, conv: Conversation) -> bool:
        if conv.order_notified:
            return True
        order_id = (
            await db.execute(
                select(Order.id).where(Order.conversation_id == conv.id).limit(1)
            )
        ).scalar_one_or_none()
        return order_id is not None

    async def _customer_has_phone(self, db: AsyncSession, conv: Conversation) -> bool:
        """Kiểm tra đã có SĐT trong hồ sơ, tin nhắn khách, hoặc bot/nhân viên đã gửi SĐT."""
        if (conv.customer_phone or "").strip():
            return True
        stmt = (
            select(Message.sender, Message.content)
            .where(Message.conversation_id == conv.id)
            .order_by(Message.created_at.desc())
        )
        rows = (await db.execute(stmt)).all()
        for sender, content in rows:
            if not content:
                continue
            if sender == MessageSender.CUSTOMER and re.search(AIEngine.PHONE_PATTERN, content):
                return True
            if sender in (MessageSender.STAFF, MessageSender.AI) and AIEngine.has_real_phone(content):
                return True
        return False

    async def _customer_has_phone_or_address(self, db: AsyncSession, conv: Conversation) -> bool:
        if (conv.customer_address or "").strip():
            return True
        return await self._customer_has_phone(db, conv)

    async def _is_followup_still_enabled(self, db: AsyncSession) -> bool:
        """Kiểm tra realtime xem user có vừa bấm tắt Follow-up trên Dashboard không."""
        row = (
            await db.execute(
                select(AppSetting.value)
                .where(AppSetting.key == SETTING_ENABLED)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        return (row or "false").strip().lower() == "true"

    async def _customer_declined(self, db: AsyncSession, conv: Conversation) -> bool:
        stmt = (
            select(Message.content)
            .where(Message.conversation_id == conv.id, Message.sender == MessageSender.CUSTOMER)
            .order_by(Message.created_at.desc())
            .limit(10)
        )
        cust_texts = (await db.execute(stmt)).scalars().all()
        for t in cust_texts:
            low = (t or "").lower()
            if any(kw in low for kw in DECLINE_KEYWORDS):
                return True
        return False

    async def _is_comment_conversation(self, db: AsyncSession, conv: Conversation) -> bool:
        """Kiểm tra hội thoại có phải là luồng BÌNH LUẬN Facebook không — tuyệt đối không gửi Follow-up vào bình luận."""
        stmt = (
            select(Message.content, Message.raw_payload)
            .where(Message.conversation_id == conv.id)
            .order_by(Message.created_at.desc())
            .limit(15)
        )
        rows = (await db.execute(stmt)).all()
        for content, raw_p in rows:
            low_c = (content or "").lower()
            if (
                "ກວດເບິ່ງຂໍ້ຄວາມທີ່ນ້ອງສົ່ງໄປສ່ວນຕົວ" in low_c
                or "kiểm tra tin nhắn mình đã gửi riêng" in low_c
                or "inbox riêng" in low_c
            ):
                return True
            if raw_p:
                low_r = raw_p.lower()
                if '"comment_id"' in low_r or '"type": "comment"' in low_r or '"type":"comment"' in low_r:
                    return True
        return False

    async def _should_send_after_customer_reply(self, db: AsyncSession, conv: Conversation, stage: str) -> bool:
        """Kiểm tra cục bộ (0 token AI) xem có nên gửi Follow-up sau khi khách phản hồi không."""
        if conv.order_notified or conv.status == ConversationStatus.CLOSED_ORDER:
            return False
        if await self._has_customer_phone(db, conv):
            return False
        if await self._has_customer_declined(db, conv):
            return False
        latest = (
            await db.execute(
                select(Message.sender)
                .where(Message.conversation_id == conv.id)
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        # Nếu nhân viên đã tiếp quản sau cùng thì không gửi follow-up đè lên
        if latest == MessageSender.STAFF:
            return False
        return True

    @staticmethod
    def _resolve_stage_photo(stage: str, cfg: Optional[dict]) -> Optional[list[str]]:
        if not cfg:
            return None
        key_map = {"30m": "photo_30m", "2h": "photo_2h", "4h": "photo_4h"}
        val = (cfg.get(key_map.get(stage, "")) or "").strip()
        if not val:
            return None
        if val.lower().startswith(("http://", "https://")):
            return [val]
        import os
        root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        abs_path = val if os.path.isabs(val) else os.path.join(root_dir, val)
        return [abs_path] if os.path.exists(abs_path) else None

    async def _send_record(
        self, db: AsyncSession, conv: Conversation, rec: FollowupRecord, now_utc: datetime, cfg: Optional[dict] = None
    ) -> bool:
        try:
            if cfg is None:
                cfg = await self.get_settings(db)
            content_urls = self._resolve_stage_photo(rec.stage, cfg)
            await pancake_inbox.send_message(
                conv.pancake_conversation_id, rec.message_text, content_urls=content_urls
            )
            from app.services.staff_control import staff_control
            await staff_control.record_ai_sent(
                conv.pancake_conversation_id,
                sent_texts=[rec.message_text],
                has_photos=bool(content_urls),
            )
            db.add(Message(
                conversation_id=conv.id,
                sender=MessageSender.AI,
                content=rec.message_text,
                processed=True,
            ))
            rec.status = "sent"
            rec.sent_at = now_utc
            conv.last_followup_at = now_utc
            conv.last_ai_message_at = now_utc
            await db.commit()
            logger.info(f"🔁 Đã gửi Follow-up [{rec.stage}] cho {conv.pancake_conversation_id}")
            return True
        except Exception as e:
            rec.status = "failed"
            await db.commit()
            logger.error(f"❌ Lỗi gửi Follow-up [{rec.stage}] {conv.pancake_conversation_id}: {e}")
            return False

    async def run_followups(self, db: AsyncSession, force: bool = False) -> int:
        """
        Chạy chu trình Follow-up 3 mốc (30m / 2h / 4h) có xét khung giờ hoạt động.
        - Ngoài giờ: đưa vào hàng đợi (queued), không gửi.
        - Trong giờ: xử lý hàng đợi + các hội thoại đủ điều kiện thời gian.
        """
        cfg = await self.get_settings(db)
        if not force and not cfg["enabled"]:
            return 0

        now_utc = datetime.utcnow()
        in_schedule, _ = self.is_within_schedule(now_utc, cfg)
        sent_count = 0

        # 1. Xử lý các tin đang chờ trong hàng đợi nếu đã vào khung giờ hoạt động
        if in_schedule or force:
            queued_rows = (
                await db.execute(
                    select(FollowupRecord)
                    .where(FollowupRecord.status == "queued")
                    .order_by(FollowupRecord.created_at.asc())
                    .limit(30)
                )
            ).scalars().all()
            for rec in queued_rows:
                if not force and not await self._is_followup_still_enabled(db):
                    logger.info("🛑 Follow-up vừa bị tắt trên Dashboard → dừng hàng đợi ngay lập tức.")
                    return sent_count
                conv = await db.get(Conversation, rec.conversation_id)
                if not conv or not conv.ai_enabled or await self._is_comment_conversation(db, conv):
                    if conv and conv.ai_enabled:
                        conv.ai_enabled = False
                        conv.status = ConversationStatus.AI_DISABLED
                    rec.status = "cancelled"
                    await db.commit()
                    continue
                if (
                    await self._customer_has_ordered(db, conv)
                    or await self._customer_has_phone(db, conv)
                    or await self._customer_declined(db, conv)
                ):
                    rec.status = "cancelled"
                    await db.commit()
                    continue
                if rec.stage == "30m" and await self._customer_has_phone_or_address(db, conv):
                    rec.status = "cancelled"
                    await db.commit()
                    continue
                last_cust = _to_naive_utc(conv.last_customer_message_at)
                if last_cust and rec.created_at and last_cust > rec.created_at:
                    if not await self._should_send_after_customer_reply(db, conv, rec.stage):
                        rec.status = "cancelled"
                        await db.commit()
                        continue
                if await self._send_record(db, conv, rec, now_utc):
                    sent_count += 1

        # 2. Chỉ đánh giá khách nhắn trong NGÀY HÔM NAY (từ 00:00 giờ Asia/Vientiane UTC+7), không nhắn lại khách hôm qua
        local_now = _utc_to_vientiane(now_utc)
        local_today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_utc = local_today_start.astimezone(timezone.utc).replace(tzinfo=None)
        stmt = select(Conversation).where(
            Conversation.ai_enabled == True,
            Conversation.status.in_([ConversationStatus.AI_ACTIVE, ConversationStatus.STAFF_ACTIVE]),
            Conversation.order_notified == False,
            Conversation.last_customer_message_at.is_not(None),
            Conversation.last_customer_message_at >= today_start_utc,
        )
        convs = (await db.execute(stmt)).scalars().all()

        stage_flags = {
            "30m": cfg["stage_30m_enabled"],
            "2h": cfg["stage_2h_enabled"],
            "4h": cfg["stage_4h_enabled"],
        }

        for conv in convs:
            if not force and not await self._is_followup_still_enabled(db):
                logger.info("🛑 Follow-up vừa bị tắt trên Dashboard → dừng gửi ngay lập tức.")
                break

            if await self._is_comment_conversation(db, conv):
                conv.ai_enabled = False
                conv.status = ConversationStatus.AI_DISABLED
                await db.commit()
                continue

            if await self._customer_has_ordered(db, conv) or await self._customer_has_phone(db, conv):
                # Hủy mọi tin queued nếu khách đã đặt hàng hoặc đã có số điện thoại
                q_stmt = select(FollowupRecord).where(
                    FollowupRecord.conversation_id == conv.id,
                    FollowupRecord.status == "queued",
                )
                for q in (await db.execute(q_stmt)).scalars().all():
                    q.status = "cancelled"
                await db.commit()
                continue

            declined = await self._customer_declined(db, conv)
            has_contact = await self._customer_has_phone_or_address(db, conv)

            # Kiểm tra các mốc đã tồn tại cho hội thoại này (tránh gửi trùng)
            existing_stages = set(
                (
                    await db.execute(
                        select(FollowupRecord.stage).where(FollowupRecord.conversation_id == conv.id)
                    )
                ).scalars().all()
            )

            last_cust = _to_naive_utc(conv.last_customer_message_at)
            if not last_cust:
                continue
            elapsed = now_utc - last_cust

            # Chọn mốc cao nhất đã đạt thời gian nhưng chưa từng gửi/queue
            stage_delays = {
                "30m": timedelta(minutes=cfg.get("stage_30m_minutes", 30)),
                "2h": timedelta(minutes=cfg.get("stage_2h_minutes", 120)),
                "4h": timedelta(minutes=cfg.get("stage_4h_minutes", 240)),
            }
            for stage in ("30m", "2h", "4h"):
                if not stage_flags.get(stage, True) or stage in existing_stages:
                    continue
                if elapsed < stage_delays[stage]:
                    continue
                if stage == "30m" and has_contact:
                    continue
                if stage in ("2h", "4h") and declined:
                    continue

                msg_text = self.render_stage_message(stage, cfg, conv.customer_name or "")
                rec = FollowupRecord(
                    conversation_id=conv.id,
                    pancake_conversation_id=conv.pancake_conversation_id,
                    customer_name=conv.customer_name or "",
                    stage=stage,
                    status="queued",
                    message_text=msg_text,
                    scheduled_at=now_utc,
                )
                db.add(rec)
                await db.commit()
                await db.refresh(rec)

                if in_schedule or force:
                    if await self._send_record(db, conv, rec, now_utc):
                        sent_count += 1
                break  # Mỗi lần tối đa 1 mốc cho 1 khách

        return sent_count

    async def run_daily_followup(self, db: AsyncSession, force: bool = False) -> int:
        """Alias tương thích ngược."""
        return await self.run_followups(db, force=force)


def settings_configured_ai() -> bool:
    from app.config import get_settings
    return get_settings().is_openai_configured


followup_service = FollowupService()
