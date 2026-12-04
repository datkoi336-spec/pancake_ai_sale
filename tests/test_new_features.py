"""
Tests for upgraded features:
1. Removal of persistent follow-up mode
2. 3-stage Lao Follow-up (30m, 2h, 4h) + Schedule (Asia/Vientiane UTC+7) + Queueing
3. Image Vision OCR & Audio STT
4. Facebook Comment Auto-Reply & Deduplication
5. Dashboard APIs & Overview Schedule UI
"""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.conversation import Conversation, ConversationStatus, Language, Message, MessageSender
from app.models.system_log import FollowupRecord
from app.services.comment_service import CommentService
from app.services.conversation_service import ConversationService
from app.services.followup_service import FollowupService


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as sess:
        yield sess
    await engine.dispose()


@pytest.mark.asyncio
async def test_followup_schedule_and_3_stages(db_session):
    svc = FollowupService()
    await svc.save_settings(db_session, {
        "enabled": True,
        "stage_30m_enabled": True,
        "stage_2h_enabled": True,
        "stage_4h_enabled": True,
        "discount_kip": 20000,
        "schedule_enabled": True,
        "schedule_start": "08:00",
        "schedule_end": "22:00",
        "schedule_days": [0, 1, 2, 3, 4, 5, 6],
    })
    cfg = await svc.get_settings(db_session)
    assert cfg["discount_kip"] == 20000

    # Render 4h message reflects custom 20.000 Kip
    msg_4h = svc.render_stage_message("4h", cfg, "Noi")
    assert "20.000" in msg_4h

    # Create a conversation inactive for 35 minutes
    now = datetime.utcnow()
    conv = Conversation(
        pancake_conversation_id="FU_30M_TEST",
        page_id="page1",
        customer_name="Somsri",
        detected_language=Language.LAO,
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        order_notified=False,
        last_customer_message_at=now - timedelta(minutes=35),
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="ສິນຄ້ານີ້ລາຄາເທົ່າໃດ?",
        processed=True,
    ))
    await db_session.commit()

    # Force run sends 30m stage once
    with patch("app.services.followup_service.pancake_inbox.send_message", new=AsyncMock(return_value={"ok": True})) as mock_send:
        sent1 = await svc.run_followups(db_session, force=True)
        assert sent1 == 1
        assert mock_send.await_count == 1
        # Running again immediately must NOT duplicate 30m
        sent2 = await svc.run_followups(db_session, force=True)
        assert sent2 == 0


@pytest.mark.asyncio
async def test_followup_skips_declined_and_ordered_customers(db_session):
    svc = FollowupService()
    await svc.save_settings(db_session, {"enabled": True, "schedule_enabled": False})
    now = datetime.utcnow()

    # Declined customer should NOT receive 2h/4h
    c_dec = Conversation(
        pancake_conversation_id="FU_DECLINED",
        page_id="page1",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        order_notified=False,
        last_customer_message_at=now - timedelta(hours=3),
    )
    db_session.add(c_dec)
    await db_session.commit()
    await db_session.refresh(c_dec)
    db_session.add(Message(conversation_id=c_dec.id, sender=MessageSender.CUSTOMER, content="ບໍ່ເອົາແລ້ວ", processed=True))
    # Mark 30m as already sent so only 2h would be eligible
    db_session.add(FollowupRecord(
        conversation_id=c_dec.id,
        pancake_conversation_id=c_dec.pancake_conversation_id,
        stage="30m",
        status="sent",
        message_text="old",
    ))
    await db_session.commit()

    with patch("app.services.followup_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        sent = await svc.run_followups(db_session, force=True)
        assert sent == 0
        mock_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_followup_skips_yesterday_customers(db_session):
    svc = FollowupService()
    await svc.save_settings(db_session, {"enabled": True})
    now = datetime.utcnow()

    c_old = Conversation(
        pancake_conversation_id="FU_YESTERDAY",
        page_id="page1",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        order_notified=False,
        last_customer_message_at=now - timedelta(hours=25),
    )
    db_session.add(c_old)
    await db_session.commit()
    await db_session.refresh(c_old)
    db_session.add(Message(conversation_id=c_old.id, sender=MessageSender.CUSTOMER, content="ລາຄາເທົ່າໃດ?", processed=True))
    await db_session.commit()

    with patch("app.services.followup_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        sent = await svc.run_followups(db_session, force=True)
        assert sent == 0
        mock_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_followup_never_sends_to_customer_with_phone(db_session):
    svc = FollowupService()
    await svc.save_settings(db_session, {"enabled": True, "schedule_enabled": False})
    now = datetime.utcnow()

    c_phone = Conversation(
        pancake_conversation_id="FU_HAS_PHONE",
        page_id="page1",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        order_notified=False,
        last_customer_message_at=now - timedelta(hours=5),
    )
    db_session.add(c_phone)
    await db_session.commit()
    await db_session.refresh(c_phone)
    db_session.add(Message(conversation_id=c_phone.id, sender=MessageSender.CUSTOMER, content="02055551234", processed=True))
    await db_session.commit()

    with patch("app.services.followup_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        sent = await svc.run_followups(db_session, force=True)
        assert sent == 0
        mock_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_followup_skips_yesterday_customers(db_session):
    svc = FollowupService()
    await svc.save_settings(db_session, {"enabled": True})
    now = datetime.utcnow()

    c_old = Conversation(
        pancake_conversation_id="FU_YESTERDAY",
        page_id="page1",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        order_notified=False,
        last_customer_message_at=now - timedelta(hours=25),
    )
    db_session.add(c_old)
    await db_session.commit()
    await db_session.refresh(c_old)
    db_session.add(Message(conversation_id=c_old.id, sender=MessageSender.CUSTOMER, content="ລາຄາເທົ່າໃດ?", processed=True))
    await db_session.commit()

    with patch("app.services.followup_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        sent = await svc.run_followups(db_session, force=True)
        assert sent == 0
        mock_send.assert_not_awaited()


def test_extract_image_and_audio_urls():
    from app.services.pancake_inbox import pancake_inbox

    svc = ConversationService()
    payload = {
        "conversation": {"id": "C1", "page_id": "P1"},
        "sender": {"role": "customer", "id": "U1", "name": "Khach"},
        "message": {
            "id": "M1",
            "attachments": [
                {"type": "image", "url": "https://cdn.example.com/prod.jpg"},
                {"type": "audio", "url": "https://cdn.example.com/voice.ogg"},
            ]
        }
    }
    assert svc._extract_attachment_urls(payload, "image") == ["https://cdn.example.com/prod.jpg"]
    assert svc._extract_attachment_urls(payload, "audio") == ["https://cdn.example.com/voice.ogg"]

    parsed = pancake_inbox.parse_webhook_payload(payload)
    assert "[Hình ảnh]" in parsed["attachment_text"]
    assert "[Ghi âm]" in parsed["attachment_text"]


@pytest.mark.asyncio
async def test_comment_service_dedup_and_sales_intent(db_session):
    cs = CommentService()
    assert cs.is_sales_comment("ລາຄາເທົ່າໃດ?") is True
    assert cs.is_sales_comment("ok") is False

    with patch.object(cs, "_generate_lao_comment_reply", new=AsyncMock(return_value="ສະບາຍດີ 149.000 ກີບ")):
        r1 = await cs.handle_comment(
            db=db_session,
            comment_id="CM_001",
            page_id="PAGE_1",
            post_id="POST_1",
            commenter_id="USER_1",
            commenter_name="Kham",
            comment_text="ສົນໃຈ ລາຄາເທົ່າໃດ?",
        )
        assert r1["reply_text"] == "ສະບາຍດີ 149.000 ກີບ"

        # Same comment_id must be skipped (no duplicate)
        r2 = await cs.handle_comment(
            db=db_session,
            comment_id="CM_001",
            page_id="PAGE_1",
            post_id="POST_1",
            commenter_id="USER_1",
            commenter_name="Kham",
            comment_text="ສົນໃຈ ລາຄາເທົ່າໃດ?",
        )
        assert r2["status"] == "skipped"
        assert r2["reason"] == "duplicate_comment_id"


def test_dashboard_ui_and_api_endpoints():
    from app.main import app
    with TestClient(app) as client:
        html = client.get("/dashboard").text
        assert "Chế độ bám sát" not in html
        assert "Khung giờ hoạt động" not in html

        r_fu = client.get("/api/system/followup-settings")
        assert r_fu.status_code == 200
        d_fu = r_fu.json()
        assert "stage_30m_enabled" in d_fu
        assert "schedule_start" in d_fu

        r_cm = client.get("/api/system/comment-settings")
        assert r_cm.status_code == 200

        r_perm = client.get("/api/system/comment-check-permissions")
        assert r_perm.status_code == 200


@pytest.mark.asyncio
async def test_bot_stops_when_staff_or_bot_sent_phone(db_session):
    from app.services.ai_engine import AIEngine

    assert AIEngine.has_real_phone("Gọi số 02055551234 nhé") is True
    assert AIEngine.has_real_phone("https://cdn.example.com/965990343.jpg") is False

    conv = Conversation(
        pancake_conversation_id="STAFF_PHONE_TEST",
        page_id="page1",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        order_notified=False,
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)

    # Staff previously sent a phone number
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="Liên hệ hotline 02055551234 nha",
        processed=True,
    ))
    cust_msg = Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="ສິນຄ້ານີ້ລາຄາເທົ່າໃດ?",
        processed=False,
    )
    db_session.add(cust_msg)
    await db_session.commit()
    await db_session.refresh(cust_msg)

    cs = ConversationService()
    with patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        await cs._reply_to_customer_message(db_session, conv, cust_msg, cust_msg.content)
        mock_send.assert_not_awaited()
        assert cust_msg.processed is True


@pytest.mark.asyncio
async def test_ad_code_beats_page_greeting_code(db_session):
    """Ad DMT33 must win even if Page greeting afterwards contains DMT53."""
    from app.models.product import Product
    import json

    db_session.add(Product(code="DMT33", name="Bo co le DMT33", price=299000, auto_reply_template="Template DMT33"))
    db_session.add(Product(code="DMT53", name="Den nang luong DMT53", price=199000, auto_reply_template="Template DMT53"))
    conv = Conversation(
        pancake_conversation_id="AD_VS_GREETING",
        page_id="page1",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)

    now = datetime.utcnow()
    # 1. Older Ad DMT33
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="[Quảng cáo/Đính kèm]: DMT33/ Bo co le",
        raw_payload=json.dumps({"ad_id": "120252100052220267", "attachments": []}),
        processed=True,
        created_at=now - timedelta(seconds=20),
    ))
    # 2. Newer Page greeting containing DMT53 with empty attachments
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="ສະບາຍດີ! ເຮົາສາມາດຊ່ວຍຫຍັງທ່ານໄດ້ແດ່? DMT53",
        raw_payload=json.dumps({"message": "ສະບາຍດີ! ເຮົາສາມາດຊ່ວຍຫຍັງທ່ານໄດ້ແດ່? DMT53", "attachments": []}),
        processed=True,
        created_at=now - timedelta(seconds=10),
    ))
    cust_msg = Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="ສິນຄ້າຊິ້ນນີ້ລາຄາເທົ່າໃດ?",
        processed=False,
        created_at=now,
    )
    db_session.add(cust_msg)
    await db_session.commit()
    await db_session.refresh(cust_msg)

    cs = ConversationService()
    with patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        await cs._reply_to_customer_message(db_session, conv, cust_msg, cust_msg.content)
        mock_send.assert_awaited()
        sent_text = mock_send.await_args_list[0].args[1]
        assert "DMT33" in sent_text


@pytest.mark.asyncio
async def test_ai_engine_auto_rotates_on_quota_error():
    from app.services.ai_engine import AIEngine, settings as ai_settings

    eng = AIEngine()
    called_keys = []

    async def fake_complete(model_name, messages, max_tokens, temperature, json_mode=False, api_key=""):
        called_keys.append(api_key)
        if api_key == "KEY_1_EXHAUSTED":
            raise RuntimeError("429 quota exceeded")
        return "ສະບາຍດີ"

    with (
        patch.object(ai_settings, "OPENAI_API_KEY", "KEY_1_EXHAUSTED"),
        patch.object(ai_settings, "OPENAI_API_KEYS", "KEY_2_BACKUP"),
        patch.object(eng, "_chat_complete", side_effect=fake_complete),
    ):
        text, _ = await eng._chat_with_fallback([{"role": "user", "content": "hi"}], 10, 0)
        assert text == "ສະບາຍດີ"
        assert called_keys == ["KEY_1_EXHAUSTED", "KEY_2_BACKUP"]
        assert eng._active_key_index == 1
