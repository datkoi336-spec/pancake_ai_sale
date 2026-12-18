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

    # Create a conversation inactive for 35 minutes (pinned midday UTC+7 so test never flakes at 00:00)
    fixed_now = datetime(2026, 12, 8, 5, 0, 0)  # 12:00 UTC+7

    class _MiddayDatetime(datetime):
        @classmethod
        def utcnow(cls):
            return fixed_now

    conv = Conversation(
        pancake_conversation_id="FU_30M_TEST",
        page_id="page1",
        customer_name="Somsri",
        detected_language=Language.LAO,
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        order_notified=False,
        last_customer_message_at=fixed_now - timedelta(minutes=35),
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="ສິນຄ້ານີ້ລາຄາເທົ່າໃດ?",
        processed=True,
        created_at=fixed_now - timedelta(minutes=35),
    ))
    await db_session.commit()

    # Force run sends 30m stage once
    with patch("app.services.followup_service.datetime", _MiddayDatetime), \
         patch("app.services.followup_service.pancake_inbox.send_message", new=AsyncMock(return_value={"ok": True})) as mock_send:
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


@pytest.mark.asyncio
async def test_analyze_customer_image_downloads_and_calls_vision(db_session):
    from unittest.mock import MagicMock
    from app.services.ai_engine import AIEngine, settings as ai_settings

    eng = AIEngine()
    conv = Conversation(
        pancake_conversation_id="p_img_1",
        page_id="p_1",
        customer_name="Image Customer",
        status=ConversationStatus.AI_ACTIVE,
    )
    db_session.add(conv)
    await db_session.commit()

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.content = b"\x89PNG\r\n\x1a\n"
    fake_resp.headers = {"content-type": "image/png"}

    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=False)
    fake_client.get = AsyncMock(return_value=fake_resp)

    captured_messages = []

    async def fake_chat(messages, max_tokens=0, temperature=0.0):
        captured_messages.append(messages)
        return "ນີ້ແມ່ນສິນຄ້າ CG116", "gemini"

    with (
        patch.object(ai_settings, "OPENAI_API_KEY", "KEY_TEST"),
        patch("app.services.ai_engine.httpx.AsyncClient", return_value=fake_client),
        patch.object(eng, "_chat_with_fallback", side_effect=fake_chat),
    ):
        reply = await eng.analyze_customer_image(
            db_session, conv, ["https://example.com/photo.jpg"], ""
        )
        assert "CG116" in reply
        assert len(captured_messages) == 1
        blocks = captured_messages[0][0]["content"]
        assert any(
            b.get("type") == "image_url"
            and b["image_url"]["url"].startswith("data:image/png;base64,")
            for b in blocks
        )


@pytest.mark.asyncio
async def test_transcribe_audio_gemini_native_mp4():
    from unittest.mock import MagicMock
    from app.services.ai_engine import AIEngine, settings as ai_settings

    eng = AIEngine()

    audio_resp = MagicMock()
    audio_resp.status_code = 200
    audio_resp.content = b"\x00\x00\x00\x18ftypmp42"
    audio_resp.headers = {"content-type": "video/mp4"}

    gemini_resp = MagicMock()
    gemini_resp.status_code = 200
    gemini_resp.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "ລາຄາເທົ່າໃດ"}]}}]
    }

    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=False)
    fake_client.get = AsyncMock(return_value=audio_resp)
    fake_client.post = AsyncMock(return_value=gemini_resp)

    with (
        patch.object(ai_settings, "OPENAI_API_KEY", "KEY_TEST"),
        patch.object(ai_settings, "OPENAI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/"),
        patch("app.services.ai_engine.httpx.AsyncClient", return_value=fake_client),
    ):
        text = await eng.transcribe_audio("https://cdn.fbsbx.com/audioclip-123.mp4")
        assert text == "ລາຄາເທົ່າໃດ"
        assert fake_client.post.await_count == 1
        call_kwargs = fake_client.post.await_args.kwargs
        parts = call_kwargs["json"]["contents"][0]["parts"]
        assert parts[1]["inline_data"]["mime_type"] == "audio/mp4"


@pytest.mark.asyncio
async def test_customer_phone_image_saves_phone_and_replies(db_session):
    import json
    from app.services.conversation_service import ConversationService

    conv = Conversation(
        pancake_conversation_id="p_phone_img_1",
        page_id="p_1",
        customer_name="Phone Image Customer",
        status=ConversationStatus.AI_ACTIVE,
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)

    msg = Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="[Hình ảnh]",
        raw_payload=json.dumps({
            "message": {
                "attachments": [{"type": "photo", "url": "https://example.com/ussd.jpg"}]
            }
        }),
        processed=False,
    )
    db_session.add(msg)
    await db_session.commit()
    await db_session.refresh(msg)

    cs = ConversationService()
    with (
        patch("app.services.conversation_service.ai_engine.analyze_customer_image", new=AsyncMock(return_value="ຂອບໃຈຫຼາຍໆເດີ້ເຈົ້າ 🙏 ນ້ອງໄດ້ຮັບເບີໂທຂອງເຈົ້າແລ້ວ: 02029327585 ❤️")),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send,
    ):
        await cs._reply_to_customer_message(db_session, conv, msg, msg.content)
        mock_send.assert_awaited_once()
        assert "02029327585" in mock_send.await_args.args[1]
        assert conv.customer_phone == "02029327585"


@pytest.mark.asyncio
async def test_followup_custom_stage_minutes(db_session):
    from app.services.followup_service import FollowupService

    svc = FollowupService()
    cfg = await svc.get_settings(db_session)
    assert cfg["stage_30m_minutes"] == 30
    assert cfg["stage_2h_minutes"] == 120
    assert cfg["stage_4h_minutes"] == 240

    saved = await svc.save_settings(
        db_session,
        {
            "enabled": True,
            "stage_30m_minutes": 15,
            "stage_2h_minutes": 60,
            "stage_4h_minutes": 180,
        },
    )
    assert saved["stage_30m_minutes"] == 15
    assert saved["stage_2h_minutes"] == 60
    assert saved["stage_4h_minutes"] == 180

    # Customer messaged 20 minutes ago -> triggers custom 15m stage (pinned midday UTC+7)
    fixed_now = datetime(2026, 12, 8, 5, 0, 0)

    class _MiddayDatetime(datetime):
        @classmethod
        def utcnow(cls):
            return fixed_now

    conv = Conversation(
        pancake_conversation_id="p_custom_min_1",
        page_id="p_1",
        customer_name="Custom Min Customer",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        last_customer_message_at=fixed_now - timedelta(minutes=20),
    )
    db_session.add(conv)
    await db_session.commit()

    with patch("app.services.followup_service.datetime", _MiddayDatetime), \
         patch("app.services.followup_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        sent = await svc.run_followups(db_session)
        assert sent == 1
        mock_send.assert_awaited_once()


@pytest.mark.asyncio
async def test_ai_token_optimizations_and_quality(db_session):
    from app.services.ai_engine import AIEngine, SYSTEM_PROMPT_LAO, settings as ai_settings
    from app.models.product import Product

    # 1. Verify Lao business rules preserved in shortened prompt
    for rule in ("ພາສາລາວ", "[ORDER_CONFIRMED]", "[ESCALATE]", "ຢູນິເທວ", "ອານຸສິດ", "ຮຸ່ງອາລຸນ"):
        assert rule in SYSTEM_PROMPT_LAO

    eng = AIEngine()
    p1 = Product(code="SP01", name="Áo A", price=150000, is_active=True)
    p2 = Product(code="SP02", name="Quần B", price=200000, is_active=True)
    db_session.add_all([p1, p2])
    conv = Conversation(
        pancake_conversation_id="p_opt_1",
        page_id="p_1",
        customer_name="Opt Customer",
        status=ConversationStatus.AI_ACTIVE,
    )
    db_session.add(conv)
    await db_session.commit()
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    p1 = (await db_session.execute(select(Product).options(selectinload(Product.variants)).where(Product.code == "SP01"))).scalar_one()

    # 2. Pure thank-you & pure greeting use 0 AI calls
    with patch.object(ai_settings, "OPENAI_API_KEY", "KEY_TEST"), patch.object(
        eng, "_chat_with_fallback", new=AsyncMock()
    ) as mock_chat:
        res_ack = await eng.generate_reply(db_session, conv, "ຂອບໃຈ")
        assert "ຂອບໃຈ" in res_ack["reply"]
        res_greet = await eng.generate_reply(db_session, conv, "ສະບາຍດີ")
        assert "ສະບາຍດີ" in res_greet["reply"]
        mock_chat.assert_not_awaited()

    # 3. Matched product skips unrelated products + static prompt prefix for caching + 30s reply cache
    captured_msgs = []

    async def fake_chat(messages, max_tokens=0, temperature=0.0):
        captured_msgs.append((messages, max_tokens))
        return "ລາຄາ 150.000 ກີບເຈົ້າ", "gemini"

    with patch.object(ai_settings, "OPENAI_API_KEY", "KEY_TEST"), patch.object(
        eng, "_chat_with_fallback", side_effect=fake_chat
    ) as mock_chat:
        r1 = await eng.generate_reply(db_session, conv, "ລາຄາເທົ່າໃດ?", matched_product=p1)
        r2 = await eng.generate_reply(db_session, conv, "ລາຄາເທົ່າໃດ?", matched_product=p1)
        assert r1["reply"] == r2["reply"]
        assert mock_chat.await_count == 1
        msgs0, max_tok0 = captured_msgs[0]
        assert msgs0[0]["content"] == SYSTEM_PROMPT_LAO
        assert "SP01" in msgs0[1]["content"]
        assert "SP02" not in msgs0[1]["content"]
        assert max_tok0 <= 220


@pytest.mark.asyncio
async def test_followup_stage_photo_sent(db_session, tmp_path):
    from app.services.followup_service import FollowupService

    img_file = tmp_path / "promo.jpg"
    img_file.write_bytes(b"\xff\xd8\xff\xe0test")

    svc = FollowupService()
    await svc.save_settings(
        db_session,
        {"enabled": True, "stage_30m_minutes": 10, "photo_30m": str(img_file)},
    )

    fixed_now = datetime(2026, 12, 8, 5, 0, 0)

    class _MiddayDatetime(datetime):
        @classmethod
        def utcnow(cls):
            return fixed_now

    conv = Conversation(
        pancake_conversation_id="p_photo_fu_1",
        page_id="p_1",
        customer_name="Photo FU",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        last_customer_message_at=fixed_now - timedelta(minutes=20),
    )
    db_session.add(conv)
    await db_session.commit()

    with patch("app.services.followup_service.datetime", _MiddayDatetime), \
         patch("app.services.followup_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        sent = await svc.run_followups(db_session)
        assert sent == 1
        mock_send.assert_awaited_once()
        assert mock_send.await_args.kwargs.get("content_urls") == [str(img_file)]


@pytest.mark.asyncio
async def test_ad_code_sends_template_and_photo_despite_page_congrats_greeting(db_session):
    import json
    from app.models.product import Product
    from app.services.conversation_service import ConversationService

    prod = Product(
        code="CM254",
        name="Vòi phun 360",
        price=150000,
        is_active=True,
        auto_reply_template=json.dumps([
            {"text": "CM254 ລາຄາ 150.000 ກີບ + ສົ່ງຟຣີ", "photos": ["https://example.com/cm254.jpg"]}
        ]),
    )
    conv = Conversation(
        pancake_conversation_id="p_cm254_1",
        page_id="p_1",
        customer_name="Nong Dee Do",
        status=ConversationStatus.AI_ACTIVE,
    )
    db_session.add_all([prod, conv])
    await db_session.commit()
    await db_session.refresh(conv)

    now = datetime.utcnow()
    # 1. Ad card
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="[Quảng cáo/Đính kèm]: CM254// ຫົວພົ່ນນ້ຳໝູນ 360°",
        raw_payload=json.dumps({"ad_id": "120250693389010410", "attachments": []}),
        processed=True,
        created_at=now - timedelta(seconds=20),
    ))
    # 2. Multi-line Page welcome greeting (not a staff quick reply)
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="🎉 ສະແດງຄວາມຍິນດີກັບທ່ານ Nong Dee Do !! ທີ່ເປັນ 1 ໃນ 99 ລູກຄ້າໂຊກດີ ຮັບສ່ວນຫຼຸດສູງສຸດ 50%\n📞 ກະລຸນາຝາກ:\n📱 ເບີໂທຕິດຕໍ່\n🏡 ທີ່ຢູ່",
        processed=True,
        created_at=now - timedelta(seconds=10),
    ))
    cust_msg = Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="ລາຄາເທົ່າໃດ",
        processed=False,
        created_at=now,
    )
    db_session.add(cust_msg)
    await db_session.commit()
    await db_session.refresh(cust_msg)

    cs = ConversationService()
    with patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        await cs._reply_to_customer_message(db_session, conv, cust_msg, cust_msg.content)
        mock_send.assert_awaited_once()
        assert "CM254" in mock_send.await_args.args[1]
        assert mock_send.await_args.kwargs.get("content_urls") == ["https://example.com/cm254.jpg"]


@pytest.mark.asyncio
async def test_new_vs_returning_customer_timestamp_classification(db_session):
    from app.services.conversation_service import ConversationService

    cs = ConversationService()
    conv = await cs.get_or_create_conversation(
        db_session,
        pancake_conversation_id="p_new_cust_1",
        page_id="p_1",
        customer_name="Khach Moi",
    )
    await db_session.commit()

    # 1. Staff/bot ad card & welcome greeting arrive BEFORE customer's first message -> must NOT set customer milestone
    await cs.save_message(
        db_session, conv, MessageSender.STAFF, "Chao mung ban!",
        pancake_message_id="m_staff_1",
        raw_payload={"inserted_at": "2026-12-05T14:00:00+07:00"},
    )
    await db_session.commit()
    assert conv.first_customer_message_at is None
    assert conv.last_customer_message_at is None

    # 2. First customer message arrives at 14:15:30 UTC+7 (= 07:15:30 UTC) -> KHÁCH MỚI with exact timestamp
    m1 = await cs.save_message(
        db_session, conv, MessageSender.CUSTOMER, "Xin chao shop",
        pancake_message_id="m_cust_1",
        raw_payload={"inserted_at": "2026-12-05T14:15:30+07:00"},
    )
    await db_session.commit()
    await db_session.refresh(m1)
    is_new_1, first_at_1 = await cs.classify_customer_message(db_session, conv, current_msg_id=m1.id)
    assert is_new_1 is True
    assert first_at_1 == datetime(2026, 12, 5, 7, 15, 30)
    assert conv.first_customer_message_at == datetime(2026, 12, 5, 7, 15, 30)

    # 3. Returning customer sends a second message at 15:20:00 UTC+7 (= 08:20:00 UTC) -> KHÁCH CŨ nhắn lại
    m2 = await cs.save_message(
        db_session, conv, MessageSender.CUSTOMER, "Gia bao nhieu?",
        pancake_message_id="m_cust_2",
        raw_payload={"inserted_at": "2026-12-05T15:20:00+07:00"},
    )
    await db_session.commit()
    await db_session.refresh(m2)
    is_new_2, first_at_2 = await cs.classify_customer_message(db_session, conv, current_msg_id=m2.id)
    assert is_new_2 is False
    assert first_at_2 == datetime(2026, 12, 5, 7, 15, 30)
    assert conv.last_customer_message_at == datetime(2026, 12, 5, 8, 20, 0)


@pytest.mark.asyncio
async def test_ai_echo_does_not_lock_staff_control(db_session):
    from app.services.conversation_service import ConversationService
    from app.services.staff_control import staff_control

    cs = ConversationService()
    conv = await cs.get_or_create_conversation(
        db_session,
        pancake_conversation_id="p_echo_1",
        page_id="p_1",
        customer_name="Echo Test",
    )
    await db_session.commit()

    await staff_control.record_ai_sent(
        "p_echo_1",
        sent_texts=["K70 ລາຄາ 99,000 ກີບ"],
        has_photos=True,
    )
    # Pancake echoes back the text and photo as sender_type='staff' -> must NOT lock AI!
    await cs.process_incoming_message(
        db=db_session,
        pancake_conversation_id="p_echo_1",
        page_id="p_1",
        message_text="K70 ລາຄາ 99,000 ກີບ",
        sender_type="staff",
        sender_name="Royal Home",
        pancake_message_id="m_echo_txt",
    )
    await cs.process_incoming_message(
        db=db_session,
        pancake_conversation_id="p_echo_1",
        page_id="p_1",
        message_text="[Quảng cáo/Đính kèm]: [Hình ảnh]",
        sender_type="staff",
        sender_name="Royal Home",
        pancake_message_id="m_echo_img",
    )
    can_send, _ = await staff_control.can_ai_send(db_session, "p_echo_1")
    assert can_send is True

    # Real staff message (not sent by AI) MUST lock AI
    await cs.process_incoming_message(
        db=db_session,
        pancake_conversation_id="p_echo_1",
        page_id="p_1",
        message_text="Nhân viên đang tư vấn cho anh nhé",
        sender_type="staff",
        sender_name="Sale 1",
        pancake_message_id="m_real_staff",
    )
    can_send_after, reason = await staff_control.can_ai_send(db_session, "p_echo_1")
    assert can_send_after is False
    assert "Nhân viên đang hoạt động" in reason


@pytest.mark.asyncio
async def test_page_greeting_ending_with_product_code_still_sends_quick_reply(db_session):
    import json
    from app.models.product import Product
    from app.services.conversation_service import ConversationService

    prod = Product(
        code="CG352",
        name="May ban dinh CG352",
        price=250000,
        is_active=True,
        auto_reply_template=json.dumps([
            {"text": "CG352 ລາຄາ 250.000 ກີບ + ສົ່ງຟຣີ", "photos": ["https://example.com/cg352.jpg"]}
        ]),
    )
    conv = Conversation(
        pancake_conversation_id="p_cg352_1",
        page_id="p_1",
        customer_name="Hundred Lila",
        status=ConversationStatus.AI_ACTIVE,
    )
    db_session.add_all([prod, conv])
    await db_session.commit()
    await db_session.refresh(conv)

    now = datetime.utcnow()
    # Ad post with CONTENT containing CG352
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="[Quảng cáo/Đính kèm]: cg352... 🔥 ເຄື່ອງຍິງຕະປູໄຟຟ້າ",
        raw_payload=json.dumps({
            "attachments": [{
                "ad_id": "12025",
                "post_attachments": [{"description": "cg352... 🔥 ເຄື່ອງຍິງຕະປູໄຟຟ້າ"}],
            }]
        }),
        processed=True,
        created_at=now - timedelta(seconds=20),
    ))
    # Page welcome greeting ending with /cg352 (no price)
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="🎉 ສະແດງຄວາມຍິນດີກັບທ່ານ Hundred Lila !! ທີ່ເປັນ 1 ໃນ 99 ລູກຄ້າໂຊກດີ ຮັບສ່ວນຫຼຸດສູງສຸດ 50%\n📞 ກະລຸນາຝາກ:\n📱 ເບີໂທຕິດຕໍ່\n🏡 ທີ່ຢູ່\n❤️/cg352",
        processed=True,
        created_at=now - timedelta(seconds=10),
    ))
    cust_msg = Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="ສັ່ງຊື້ດຽວນີ້ ແລະ ຮັບສ່ວນຫຼຸດ 50%! cg352",
        processed=False,
        created_at=now,
    )
    db_session.add(cust_msg)
    await db_session.commit()
    await db_session.refresh(cust_msg)

    cs = ConversationService()
    with patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        await cs._reply_to_customer_message(db_session, conv, cust_msg, cust_msg.content)
        mock_send.assert_awaited_once()
        assert "CG352" in mock_send.await_args.args[1]
        assert mock_send.await_args.kwargs.get("content_urls") == ["https://example.com/cg352.jpg"]


@pytest.mark.asyncio
async def test_voice_message_transcribes_and_replies_with_ad_product(db_session):
    import json
    from app.models.product import Product
    from app.services.conversation_service import ConversationService

    prod = Product(code="V99", name="Ao khoac V99", price=180000, is_active=True)
    conv = Conversation(
        pancake_conversation_id="p_voice_1",
        page_id="p_1",
        customer_name="Voice Customer",
        status=ConversationStatus.AI_ACTIVE,
    )
    db_session.add_all([prod, conv])
    await db_session.commit()
    await db_session.refresh(conv)

    now = datetime.utcnow()
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="[Quảng cáo/Đính kèm]: V99 Ao khoac",
        raw_payload=json.dumps({"ad_id": "123", "attachments": []}),
        processed=True,
        created_at=now - timedelta(seconds=10),
    ))
    voice_msg = Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="[Quảng cáo/Đính kèm]: audioclip-1.mp4\n[Ghi âm]",
        raw_payload=json.dumps({
            "message": {
                "attachments": [{"type": "audio", "file_url": "https://cdn.fbsbx.com/audioclip-1.mp4"}]
            }
        }),
        processed=False,
        created_at=now,
    )
    db_session.add(voice_msg)
    await db_session.commit()
    await db_session.refresh(voice_msg)

    cs = ConversationService()
    with (
        patch("app.services.conversation_service.ai_engine.transcribe_audio", new=AsyncMock(return_value="ລາຄາເທົ່າໃດເຈົ້າ?")),
        patch("app.services.conversation_service.ai_engine.generate_reply", new=AsyncMock(return_value={"reply": "V99 ລາຄາ 180.000 ກີບເຈົ້າ ❤️"})) as mock_gen,
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send,
    ):
        await cs._reply_to_customer_message(db_session, conv, voice_msg, voice_msg.content, "[Ghi âm]")
        mock_gen.assert_awaited_once()
        assert mock_gen.await_args.kwargs["new_message"] == "ລາຄາເທົ່າໃດເຈົ້າ?"
        assert mock_gen.await_args.kwargs["matched_product"].code == "V99"
        assert mock_send.await_count == 2
        assert mock_send.await_args_list[0].args == ("p_voice_1", "V99 ລາຄາ 180.000 ກີບເຈົ້າ ❤️")
        assert mock_send.await_args_list[1].args == ("p_voice_1", ConversationService.DEFAULT_PRICE_QUOTE_FOOTER)
        assert voice_msg.processed is True


@pytest.mark.asyncio
async def test_short_ad_title_echo_does_not_block_quick_reply_and_photos(db_session):
    import json
    from app.models.product import Product
    from app.services.conversation_service import ConversationService

    prod = Product(
        code="T600",
        name="Ang ten TV T600",
        price=120000,
        is_active=True,
        auto_reply_template=json.dumps([
            {"text": "T600 ລາຄາ 120.000 ກີບ + ສົ່ງຟຣີ", "photos": ["https://example.com/t600.jpg"]}
        ]),
    )
    conv = Conversation(
        pancake_conversation_id="p_t600_1",
        page_id="p_1",
        customer_name="T600 Customer",
        status=ConversationStatus.AI_ACTIVE,
    )
    db_session.add_all([prod, conv])
    await db_session.commit()
    await db_session.refresh(conv)

    now = datetime.utcnow()
    # Ad post with CONTENT containing T600
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="[Quảng cáo/Đính kèm]: T600 !! ເສົາອາກາດໂທລະທັດ",
        raw_payload=json.dumps({
            "attachments": [{
                "ad_id": "12025600",
                "post_attachments": [{"description": "T600 !! ເສົາອາກາດໂທລະທັດ"}],
            }]
        }),
        processed=True,
        created_at=now - timedelta(seconds=20),
    ))
    # Short STAFF echo of ad title + photo (no price)
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="T600 !! ເສົາອາກາດໂທລະທັດ",
        processed=True,
        created_at=now - timedelta(seconds=10),
    ))
    cust_msg = Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="ໃນລາວມີຂາຍຢູ່ໃສ",
        processed=False,
        created_at=now,
    )
    db_session.add(cust_msg)
    await db_session.commit()
    await db_session.refresh(cust_msg)

    cs = ConversationService()
    with patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        await cs._reply_to_customer_message(db_session, conv, cust_msg, cust_msg.content)
        mock_send.assert_awaited_once()
        assert "T600" in mock_send.await_args.args[1]
        assert mock_send.await_args.kwargs.get("content_urls") == ["https://example.com/t600.jpg"]


@pytest.mark.asyncio
async def test_strict_post_content_code_matching_t46(db_session):
    import json
    from app.models.product import Product
    from app.services.conversation_service import ConversationService

    p_t46 = Product(
        code="T46",
        name="Quan jogger T46",
        price=149000,
        is_active=True,
        auto_reply_template=json.dumps([
            {"text": "T46 ກາງເກງ jogger ລາຄາ 149,000 ກີບ", "photos": ["https://example.com/t46.jpg"]}
        ]),
    )
    p_wrong = Product(
        code="SP99",
        name="San pham nhieu SP99",
        price=999000,
        is_active=True,
        auto_reply_template=json.dumps([{"text": "WRONG SP99", "photos": []}]),
    )
    conv = Conversation(
        pancake_conversation_id="p_t46_strict_1",
        page_id="p_1",
        customer_name="SP99 Touy Vilaynip",
        status=ConversationStatus.AI_ACTIVE,
    )
    db_session.add_all([p_t46, p_wrong, conv])
    await db_session.commit()
    await db_session.refresh(conv)

    now = datetime.utcnow()
    # Ad post: title/name/image url contain SP99, but post CONTENT (description) contains T46!
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="[Quảng cáo/Đính kèm]: T46 👖 ກາງເກງ jogger ຜ້າກຳມະຢີກັນ (ຜ້າລາຍກັນ)",
        raw_payload=json.dumps({
            "attachments": [{
                "ad_id": "120251771347120670",
                "title": "SP99 Tieu de bai viet",
                "name": "SP99_photo.jpg",
                "post_attachments": [{
                    "title": "SP99 Title",
                    "name": "SP99.jpg",
                    "url": "https://content.pancake.vn/SP99.jpg",
                    "description": "T46 👖 ກາງເກງ jogger ຜ້າກຳມະຢີກັນ (ຜ້າລາຍກັນ)",
                }],
            }]
        }),
        processed=True,
        created_at=now - timedelta(seconds=15),
    ))
    # Customer message mentions SP99 -> MUST be ignored in favor of post CONTENT (T46)!
    cust_msg = Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="SP99 ຊ່ວຍເຊັກລາຄາສິນຄ້າໜ່ອຍໄດ້ໄໝ",
        processed=False,
        created_at=now,
    )
    db_session.add(cust_msg)
    await db_session.commit()
    await db_session.refresh(cust_msg)

    cs = ConversationService()
    with patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        await cs._reply_to_customer_message(db_session, conv, cust_msg, cust_msg.content)
        mock_send.assert_awaited_once()
        assert "T46" in mock_send.await_args.args[1]
        assert "SP99" not in mock_send.await_args.args[1]
        assert mock_send.await_args.kwargs.get("content_urls") == ["https://example.com/t46.jpg"]


@pytest.mark.asyncio
async def test_daily_reset_stats_orders_and_logs(db_session):
    from app.models.order import Order, OrderStatus
    from app.models.system_log import SystemLog
    from app.services.conversation_service import ConversationService

    cs = ConversationService()
    today_start = cs.get_today_start_utc()
    yesterday = today_start - timedelta(hours=5)
    today_now = today_start + timedelta(minutes=30)

    # Yesterday data -> must NOT be counted in today's stats
    old_conv = Conversation(
        pancake_conversation_id="p_old_day",
        page_id="p_1",
        customer_name="Old Customer",
        status=ConversationStatus.CLOSED_ORDER,
        first_customer_message_at=yesterday,
        last_customer_message_at=yesterday,
        created_at=yesterday,
    )
    db_session.add(old_conv)
    await db_session.flush()
    db_session.add(Message(
        conversation_id=old_conv.id, sender=MessageSender.AI, content="Old AI", created_at=yesterday
    ))
    db_session.add(Order(
        conversation_id=old_conv.id, customer_name="Old", total_amount=100000, created_at=yesterday
    ))
    db_session.add(SystemLog(level="info", component="test", message="Old log", created_at=yesterday))

    # Today data -> MUST be counted
    c1 = Conversation(
        pancake_conversation_id="p_today_1",
        page_id="p_1",
        customer_name="Today AI",
        status=ConversationStatus.AI_ACTIVE,
        first_customer_message_at=today_now,
        last_customer_message_at=today_now,
        created_at=today_now,
    )
    c2 = Conversation(
        pancake_conversation_id="p_today_2",
        page_id="p_1",
        customer_name="Today Order",
        status=ConversationStatus.CLOSED_ORDER,
        first_customer_message_at=today_now,
        last_customer_message_at=today_now,
        created_at=today_now,
    )
    c3 = Conversation(
        pancake_conversation_id="p_today_3",
        page_id="p_1",
        customer_name="Today Escalate",
        status=ConversationStatus.ESCALATED,
        first_customer_message_at=today_now,
        last_customer_message_at=today_now,
        created_at=today_now,
    )
    db_session.add_all([c1, c2, c3])
    await db_session.flush()
    db_session.add(Message(conversation_id=c1.id, sender=MessageSender.AI, content="Hi today", created_at=today_now))
    db_session.add(Order(conversation_id=c2.id, customer_name="Today Order", total_amount=200000, created_at=today_now))
    await db_session.commit()

    stats = await cs.get_stats(db_session)
    assert stats["total_conversations"] == 3
    assert stats["ai_active"] == 1
    assert stats["closed_orders"] == 1
    assert stats["escalated"] == 1
    assert stats["ai_messages_sent"] == 1
    assert stats["conversion_rate"] == 33.3


@pytest.mark.asyncio
async def test_no_ai_reply_when_last_message_is_ai_or_staff(db_session):
    from app.services.conversation_service import ConversationService

    cs = ConversationService()
    conv = Conversation(
        pancake_conversation_id="p_no_unsolicited_1",
        page_id="p_1",
        customer_name="Quiet Customer",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)

    now = datetime.utcnow()
    # Customer sent a message earlier (unprocessed), then AI sent Follow-up after it
    cust_msg = Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="ລາຄາເທົ່າໃດ?",
        processed=False,
        created_at=now - timedelta(minutes=35),
    )
    ai_followup = Message(
        conversation_id=conv.id,
        sender=MessageSender.AI,
        content="❤️ ລູກຄ້າສາມາດສັ່ງຊື້ກັບທາງຮ້ານໄດ້ຢ່າງສະບາຍໃຈເດີ",
        processed=True,
        created_at=now - timedelta(minutes=5),
    )
    db_session.add_all([cust_msg, ai_followup])
    await db_session.commit()
    await db_session.refresh(cust_msg)

    # reply_to_pending_message MUST NOT send anything because last message is already AI!
    with patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send:
        await cs.reply_to_pending_message(db_session, conv, cust_msg)
        mock_send.assert_not_awaited()
        assert cust_msg.processed is True


@pytest.mark.asyncio
async def test_pancake_send_message_deduplicates_within_window():
    from unittest.mock import MagicMock
    from app.services.pancake_inbox import PancakeInboxService

    svc = PancakeInboxService()
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json = MagicMock(return_value={"success": True, "id": "m_1"})

    fake_client = AsyncMock()
    fake_client.post = AsyncMock(return_value=fake_resp)

    with patch.object(svc, "_check_configured", return_value=None), \
         patch.object(svc, "_resolve_page", return_value=("p1", "tok1")), \
         patch.object(svc, "_get_client", new=AsyncMock(return_value=fake_client)):
        r1 = await svc.send_message("p1_conv_dup", message="1 ຊຸດ 199,000 ກີບ")
        r2 = await svc.send_message("p1_conv_dup", message="1 ຊຸດ 199,000 ກີບ")

    assert r1.get("success") is True
    assert r2.get("deduplicated") is True
    assert fake_client.post.await_count == 1


def test_polling_worker_bounded_memory_evicts_oldest():
    from collections import OrderedDict
    from app.workers.polling_worker import _set_bounded

    store = OrderedDict()
    for i in range(10):
        _set_bounded(store, f"k{i}", i, max_size=4)
    assert list(store.keys()) == ["k6", "k7", "k8", "k9"]


@pytest.mark.asyncio
async def test_dashboard_conversation_search_messages_and_order_csv(db_session):
    from app.api.dashboard_api import list_conversations, get_conversation_messages, export_orders_csv
    from app.models.order import Order

    now = datetime.utcnow()
    conv = Conversation(
        pancake_conversation_id="p_search_1",
        page_id="p_1",
        customer_name="Somchai Vientiane",
        customer_phone="02055556666",
        status=ConversationStatus.ESCALATED,
        ai_enabled=False,
        updated_at=now,
        created_at=now,
    )
    db_session.add(conv)
    await db_session.flush()
    db_session.add_all([
        Message(conversation_id=conv.id, sender=MessageSender.CUSTOMER, content="ສະບາຍດີ", created_at=now - timedelta(minutes=2)),
        Message(conversation_id=conv.id, sender=MessageSender.AI, content="ສະບາຍດີເຈົ້າ", created_at=now - timedelta(minutes=1)),
        Order(conversation_id=conv.id, customer_name="Somchai Vientiane", customer_phone="02055556666", customer_address="Vientiane", total_amount=199000, created_at=now),
    ])
    await db_session.commit()

    found = await list_conversations(page=1, limit=20, status="escalated", search="0205555", db=db_session)
    assert len(found) == 1
    assert found[0]["customer_name"] == "Somchai Vientiane"

    hist = await get_conversation_messages("p_search_1", limit=50, db=db_session)
    assert len(hist["messages"]) == 2
    assert hist["messages"][0]["sender"] == "customer"
    assert hist["messages"][1]["sender"] == "ai"

    csv_resp = await export_orders_csv(today_only=True, db=db_session)
    chunks = []
    async for chunk in csv_resp.body_iterator:
        chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode("utf-8"))
    csv_text = b"".join(chunks).decode("utf-8-sig")
    assert "Somchai Vientiane" in csv_text
    assert "02055556666" in csv_text


@pytest.mark.asyncio
async def test_dashboard_update_check_endpoint():
    from app.api.dashboard_api import check_system_update

    with patch("updater_core.get_local_version", return_value="1.1.2"), \
         patch("updater_core.load_update_config", return_value={"version_url": "https://example.com/version.json"}), \
         patch("updater.fetch_remote_manifest", return_value={"version": "1.1.3", "changelog": "Fix & UI"}):
        res = await check_system_update()

    assert res["current_version"] == "1.1.2"
    assert res["latest_version"] == "1.1.3"
    assert res["has_update"] is True
    assert res["changelog"] == "Fix & UI"
    assert res["error"] is None


@pytest.mark.asyncio
async def test_zero_token_faqs_and_local_order_extract(db_session):
    from app.services.ai_engine import AIEngine, settings as ai_settings

    eng = AIEngine()
    conv = Conversation(
        pancake_conversation_id="p_faq_0tok",
        page_id="p_1",
        customer_name="Somsak",
        status=ConversationStatus.AI_ACTIVE,
    )
    db_session.add(conv)
    await db_session.flush()
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="ບ້ານໂພນຕ້ອງ ເມືອງຈັນທະບູລີ ວຽງຈັນ 02099887766",
    ))
    await db_session.commit()

    with patch.object(ai_settings, "OPENAI_API_KEY", "KEY_TEST"), \
         patch.object(eng, "_chat_with_fallback", new=AsyncMock()) as mock_chat:
        r_ship = await eng.generate_reply(db_session, conv, "ສົ່ງຟຣີບໍ?")
        r_days = await eng.generate_reply(db_session, conv, "ຈັກມື້ຮອດ?")
        extracted = await eng._extract_order_data(db_session, conv, "")
        mock_chat.assert_not_awaited()

    assert "ສົ່ງຟຣີ" in r_ship["reply"]
    assert "2-3 ມື້" in r_days["reply"]
    assert extracted["customer_phone"] == "02099887766"
    assert "ວຽງຈັນ" in (extracted["customer_address"] or "")


@pytest.mark.asyncio
async def test_five_concurrent_customers_reply_within_3_seconds(db_session):
    import asyncio
    import time
    from app.services.ai_engine import AIEngine, settings as ai_settings

    eng = AIEngine()
    convs = []
    for i in range(5):
        c = Conversation(
            pancake_conversation_id=f"p_conc_{i}",
            page_id="p_1",
            customer_name=f"Khach {i}",
            status=ConversationStatus.AI_ACTIVE,
        )
        db_session.add(c)
        convs.append(c)
    await db_session.commit()

    async def fake_ai(messages, max_tokens=0, temperature=0.0):
        await asyncio.sleep(0.4)  # Giả lập độ trễ thực tế của Gemini Flash
        assert max_tokens <= 180
        return "ໂດຍເຈົ້າ ລາຄາ 149,000 ກີບ ສົ່ງຟຣີເຈົ້າ", "gemini"

    t0 = time.monotonic()
    with patch.object(ai_settings, "OPENAI_API_KEY", "KEY_TEST"), \
         patch.object(eng, "_chat_with_fallback", side_effect=fake_ai):
        results = await asyncio.gather(*(
            eng.generate_reply(db_session, c, f"ລາຄາເທົ່າໃດ? #{idx}")
            for idx, c in enumerate(convs)
        ))
    elapsed = time.monotonic() - t0

    assert len(results) == 5
    assert all("149,000" in r["reply"] for r in results)
    # 5 khách chạy song song phải xong dưới 3 giây (thực tế ~0.4-0.8s)
    assert elapsed < 3.0


@pytest.mark.asyncio
async def test_orders_by_code_chart_stats_accuracy(db_session):
    from app.api.dashboard_api import get_orders_by_code
    from app.models.order import Order, OrderStatus
    from app.models.product import Product
    from app.services.conversation_service import conversation_service

    today_now = conversation_service.get_today_start_utc() + timedelta(hours=2)
    yesterday = conversation_service.get_today_start_utc() - timedelta(hours=3)

    db_session.add_all([
        Product(code="T46", name="Quần jogger T46", price=149000, is_active=True),
        Product(code="CG352", name="Máy bắn đinh CG352", price=299000, is_active=True),
    ])
    c1 = Conversation(pancake_conversation_id="p_chart_1", page_id="p1", customer_name="A", status=ConversationStatus.CLOSED_ORDER, created_at=today_now, updated_at=today_now)
    c2 = Conversation(pancake_conversation_id="p_chart_2", page_id="p1", customer_name="B", status=ConversationStatus.AI_ACTIVE, created_at=today_now, updated_at=today_now)
    c3 = Conversation(pancake_conversation_id="p_chart_3", page_id="p1", customer_name="C", customer_phone="02077778888", status=ConversationStatus.AI_ACTIVE, last_customer_message_at=today_now, created_at=today_now, updated_at=today_now)
    c4 = Conversation(pancake_conversation_id="p_chart_4", page_id="p1", customer_name="D", status=ConversationStatus.CLOSED_ORDER, created_at=yesterday, updated_at=yesterday)
    db_session.add_all([c1, c2, c3, c4])
    await db_session.flush()

    # c2 có đơn đã chốt nhưng chưa ghi product_code → tự giải mã chính xác từ CONTENT bài quảng cáo cg352
    # c3 chỉ có SĐT chưa chốt đơn → KHÔNG được tính vào biểu đồ đơn đã chốt
    db_session.add_all([
        Message(conversation_id=c2.id, sender=MessageSender.CUSTOMER, content="[Quảng cáo/Đính kèm]: cg352... 🔥 ເຄື່ອງຍິງຕະປູໄຟຟ້າ", created_at=today_now),
        Message(conversation_id=c3.id, sender=MessageSender.CUSTOMER, content="[Quảng cáo/Đính kèm]: T46 ກາງເກງ jogger", created_at=today_now),
    ])
    db_session.add_all([
        Order(conversation_id=c1.id, product_code="T46", customer_name="A1", created_at=today_now),
        Order(conversation_id=c1.id, product_code="T46", customer_name="A2", created_at=today_now),
        Order(conversation_id=c2.id, product_code=None, customer_name="B1", created_at=today_now),
        Order(conversation_id=c4.id, product_code="CG352", customer_name="Yesterday", created_at=yesterday),
    ])
    await db_session.commit()

    today_res = await get_orders_by_code(today_only=True, db=db_session)
    assert today_res["total_orders"] == 3
    assert today_res["items"][0]["code"] == "T46"
    assert today_res["items"][0]["orders"] == 2
    assert today_res["items"][1]["code"] == "CG352"
    assert today_res["items"][1]["orders"] == 1

    all_res = await get_orders_by_code(today_only=False, db=db_session)
    assert all_res["total_orders"] == 4
    counts_map = {it["code"]: it["orders"] for it in all_res["items"]}
    assert counts_map == {"T46": 2, "CG352": 2}


@pytest.mark.asyncio
async def test_polling_after_restart_and_followup_never_replies_to_old_customer_message(db_session):
    from app.workers.polling_worker import PollingWorker, _processed_message_ids, _last_conversation_check

    # Giả lập app vừa restart → RAM cache trống rỗng, hội thoại cũ đã tồn tại trong DB từ sáng
    _processed_message_ids.clear()
    _last_conversation_check.clear()

    conv = Conversation(
        pancake_conversation_id="p1_conv_restart_fu",
        page_id="p1",
        customer_name="Souvanthong",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
    )
    db_session.add(conv)
    await db_session.flush()
    db_session.add(Message(
        conversation_id=conv.id,
        pancake_message_id="mid_old_cust_morning",
        sender=MessageSender.CUSTOMER,
        content="ລາຄາເທົ່າໃດ?",
        processed=True,
    ))
    await db_session.commit()

    # Follow-up Mốc 3 vừa gửi xong khiến hội thoại trồi lên đầu Pancake (tin cuối cùng là của Page/AI)
    fake_msgs = {
        "messages": [
            {"id": "mid_old_cust_morning", "message": "ລາຄາເທົ່າໃດ?", "from": {"id": "cust_1", "name": "Souvanthong"}},
            {"id": "mid_unseen_old_cust", "message": "cg645", "from": {"id": "cust_1", "name": "Souvanthong"}},
            {"id": "mid_followup_stage3", "message": "🎁 ມີໂປຣໂມຊັ່ນພິເສດ 15.000 ກີບ", "from": {"id": "p1", "name": "Page"}},
        ]
    }
    worker = PollingWorker()
    with patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=fake_msgs)), \
         patch("app.workers.polling_worker.conversation_service.process_incoming_message", new=AsyncMock()) as mock_proc:
        await worker._process_conversation(
            db_session,
            {"id": "p1_conv_restart_fu", "page_id": "p1", "updated_at": "2026-12-08T16:31:00", "customers": [{"id": "cust_1", "name": "Souvanthong"}]},
            sync_only=False,
        )
        # Tuyệt đối KHÔNG được gọi AI trả lời lại tin nhắn cũ của khách!
        for call in mock_proc.await_args_list:
            assert call.kwargs.get("sender_type") != "customer"


@pytest.mark.asyncio
async def test_no_wrong_product_quote_and_8digit_lao_phone(db_session):
    from app.services.ai_engine import AIEngine
    from app.models.product import Product

    db_session.add_all([
        Product(code="BANBONY", name="Đồng hồ BANBONY", price=449000, is_active=True),
        Product(code="H37", name="Bàn là hơi nước cầm tay", price=699000, is_active=True),
    ])
    await db_session.commit()

    eng = AIEngine()
    # 1. SĐT Lào 8 số viết liền không có số 0 ở đầu (VD: 57744734) + địa chỉ phải nhận diện đủ
    assert eng.has_real_phone("57744734") is True
    assert eng.has_phone_and_address(["ແຂວງຫຼວງນໍ້າທາ\nອານຸສິດບ້ານຂອນ\n57744734"]) is True

    # 2. Khi khách gửi ảnh/hỏi bàn ủi hơi nước, tuyệt đối không đổ nhầm Đồng hồ BANBONY vào prompt
    ctx_unknown = await eng._build_product_context(db_session, "ບໍ່ມີຊື່ສິນຄ້າ")
    assert "BANBONY" not in ctx_unknown
    assert "TUYỆT ĐỐI KHÔNG" in ctx_unknown

    # 3. Khi khớp đúng từ khóa "bàn là" hoặc "H37" thì chỉ đưa đúng Bàn là hơi nước
    ctx_iron = await eng._build_product_context(db_session, "H37 bàn là hơi nước")
    assert "H37" in ctx_iron
    assert "BANBONY" not in ctx_iron


@pytest.mark.asyncio
async def test_customer_receipt_image_closes_silently_and_sticker_ignored(db_session):
    from app.services.conversation_service import ConversationService

    cs = ConversationService()
    # 1. Sticker 👍 của Facebook phải bị bỏ qua, không coi là ảnh sản phẩm
    sticker_payload = {
        "attachments": [
            {"type": "sticker", "sticker_id": "369239263222822", "url": "https://scontent.xx.fbcdn.net/like.png"}
        ]
    }
    assert cs._extract_attachment_urls(sticker_payload, "image") == []

    # 2. Khách gửi ảnh phiếu gửi hàng / SĐT + địa chỉ → lưu SĐT + địa chỉ và chốt đơn IM LẶNG (không nhắn hỏi mã SP)
    receipt_payload = {
        "attachments": [
            {"type": "image", "url": "https://example.com/hal_receipt.jpg"}
        ]
    }
    with patch(
        "app.services.conversation_service.ai_engine.analyze_customer_image",
        new=AsyncMock(return_value="[ORDER_IMAGE_INFO] phone=02057744734 | address=ອານຸສິດ ສາຂາໂພນຕ້ອງ ວຽງຈັນ"),
    ), patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send, \
       patch("app.services.conversation_service.telegram_service.send_message", new=AsyncMock(return_value={"ok": True})):
        await cs.process_incoming_message(
            db=db_session,
            pancake_conversation_id="p_receipt_img_1",
            page_id="p_1",
            message_text="[Hình ảnh]",
            sender_type="customer",
            sender_name="Mos Sis Toos",
            raw_payload=receipt_payload,
        )
        mock_send.assert_not_awaited()

    from sqlalchemy import select
    conv = (await db_session.execute(select(Conversation).where(Conversation.pancake_conversation_id == "p_receipt_img_1"))).scalar_one()
    assert conv.customer_phone == "02057744734"
    assert "ອານຸສິດ" in (conv.customer_address or "")
    assert conv.status == ConversationStatus.CLOSED_ORDER
    assert conv.ai_enabled is False

    # 3. Khi Vision timeout hoặc ảnh mờ → chuyển nhân viên IM LẶNG (không nhắn 'ຮູບພາບບໍ່ຄ່ອຍຊັດເຈນ...')
    with patch(
        "app.services.conversation_service.ai_engine.analyze_customer_image",
        new=AsyncMock(return_value=""),
    ), patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock()) as mock_send2:
        await cs.process_incoming_message(
            db=db_session,
            pancake_conversation_id="p_blurry_img_2",
            page_id="p_1",
            message_text="[Hình ảnh]",
            sender_type="customer",
            sender_name="Blur User",
            raw_payload=receipt_payload,
        )
        mock_send2.assert_not_awaited()


@pytest.mark.asyncio
async def test_comment_threads_never_receive_inbox_ai_or_followup(db_session):
    from app.workers.polling_worker import PollingWorker
    from app.services.followup_service import FollowupService

    # 1. PollingWorker phải bỏ qua hoàn toàn hội thoại có type=COMMENT
    worker = PollingWorker()
    with patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock()) as mock_get_msgs:
        await worker._process_conversation(
            db_session,
            {"id": "p1_post1_cmt1", "type": "COMMENT", "page_id": "p1", "customers": [{"id": "u1", "name": "Aiy Ter"}]},
            sync_only=False,
        )
        mock_get_msgs.assert_not_awaited()

    # 2. FollowupService tuyệt đối không được gửi Follow-up Mốc 1/2/3 vào luồng bình luận đã lưu từ trước
    svc = FollowupService()
    await svc.save_settings(db_session, {"enabled": True, "stage_30m_minutes": 10})
    conv = Conversation(
        pancake_conversation_id="p1_comment_old",
        page_id="p1",
        customer_name="Aiy Ter",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        last_customer_message_at=datetime.utcnow() - timedelta(minutes=25),
    )
    db_session.add(conv)
    await db_session.flush()
    db_session.add(Message(
        conversation_id=conv.id,
        sender=MessageSender.STAFF,
        content="ສະບາຍດີ Aiy Ter , ລົບກວນລູກຄ້າກວດເບິ່ງຂໍ້ຄວາມທີ່ນ້ອງສົ່ງໄປສ່ວນຕົວເດີ",
    ))
    await db_session.commit()

    with patch("app.services.followup_service.pancake_inbox.send_message", new=AsyncMock()) as mock_fu_send:
        sent = await svc.run_followups(db_session, force=True)
        assert sent == 0
        mock_fu_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_private_reply_inbox_dmt43_sends_quick_reply_and_photos(db_session):
    import json
    from app.models.product import Product
    from app.workers.polling_worker import PollingWorker, _processed_message_ids, _last_conversation_check

    _processed_message_ids.clear()
    _last_conversation_check.clear()

    db_session.add(Product(
        code="DMT43",
        name="Cây lau rửa xe DMT43",
        price=149000,
        is_active=True,
        auto_reply_template=json.dumps([
            {"text": "DMT43 ໄມ້ຖູລ້າງລົດ ລາຄາ 149,000 ກີບ ສົ່ງຟຣີ!", "photos": ["https://example.com/dmt43.jpg"]}
        ]),
    ))
    await db_session.commit()

    fake_msgs = {
        "messages": [
            {
                "id": "m_pr_1",
                "message": "Bạn đang phản hồi bình luận của người dùng về bài viết trên Trang của mình. (Link Facebook)",
                "from": {"id": "p1", "name": "Royal Home"},
            },
            {
                "id": "m_pr_2",
                "message": "",
                "from": {"id": "p1", "name": "Royal Home"},
                "attachments": [
                    {
                        "type": "post",
                        "description": "DMT43/ 🚗 ລ້າງລົດເອງງ່າຍໆ ສະດວກສະບາຍ ບໍ່ຕ້ອງງໍ້ຮ້ານ!",
                        "comment": {"content": "ເທົ່າໃດ"},
                    }
                ],
            },
            {
                "id": "m_pr_3",
                "message": "ສະບາຍດີ Thong Chanthaphong",
                "from": {"id": "p1", "name": "Royal Home"},
            },
        ]
    }
    worker = PollingWorker()
    with patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=fake_msgs)), \
         patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send:
        await worker._process_conversation(
            db_session,
            {"id": "p1_thong_dmt43", "type": "INBOX", "page_id": "p1", "updated_at": "2026-12-08T19:16:00", "customers": [{"id": "u_thong", "name": "Thong Chanthaphong"}]},
            sync_only=False,
        )
        assert mock_send.await_count == 1
        assert "DMT43" in mock_send.await_args.args[1]
        assert mock_send.await_args.kwargs.get("content_urls") == ["https://example.com/dmt43.jpg"]


@pytest.mark.asyncio
async def test_ad_card_after_customer_message_still_replies_with_hp125(db_session):
    import json
    from sqlalchemy import select
    from app.models.product import Product
    from app.models.staff import StaffControl
    from app.workers.polling_worker import PollingWorker, _processed_message_ids, _last_conversation_check

    _processed_message_ids.clear()
    _last_conversation_check.clear()

    db_session.add(Product(
        code="HP125",
        name="Tóc giả HP125",
        price=199000,
        is_active=True,
        auto_reply_template=json.dumps([
            {"text": "HP125 ວິກຜົມຄຸນນະພາບດີ ລາຄາ 199,000 ກີບ ສົ່ງຟຣີ!", "photos": ["https://example.com/hp125.jpg"]}
        ]),
    ))
    await db_session.commit()

    # Giả lập đúng ca May Lin: khách nhắn trước (idx=0), Pancake gắn Card quảng cáo 23/11-HP125 sau (idx=1)
    fake_msgs = {
        "messages": [
            {
                "id": "m_maylin_cust_1",
                "message": "ສິນຄ້າຊິ້ນນີ້ລາຄາເທົ່າໃດ?",
                "from": {"id": "u_maylin", "name": "May Lin"},
            },
            {
                "id": "m_maylin_ad_2",
                "message": "",
                "from": {"id": "p1", "name": "Royal Home"},
                "attachments": [
                    {
                        "ad_id": "120252118963330267",
                        "title": "23/11-HP125",
                        "description": "HP125 💇‍♀️✨ ວິກຜົມຄຸນນະພາບດີ - ບ່ຽງລຸກໃໝ່ໃຫ້ສວຍ",
                    }
                ],
            },
        ]
    }

    worker = PollingWorker()
    with patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=fake_msgs)), \
         patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send:
        await worker._process_conversation(
            db_session,
            {"id": "p1_maylin_hp125", "type": "INBOX", "page_id": "p1", "updated_at": "2026-12-09T23:52:54", "customers": [{"id": "u_maylin", "name": "May Lin"}]},
            sync_only=False,
        )
        assert mock_send.await_count == 1
        assert "HP125" in mock_send.await_args.args[1]
        assert mock_send.await_args.kwargs.get("content_urls") == ["https://example.com/hp125.jpg"]

    sc = (await db_session.execute(select(StaffControl).where(StaffControl.pancake_conversation_id == "p1_maylin_hp125"))).scalar_one_or_none()
    assert sc is None or not sc.staff_active


@pytest.mark.asyncio
async def test_ai_providers_fallback_on_429_and_cooldown(tmp_path, monkeypatch):
    from app.config import save_fallback_providers
    from app.services.ai_engine import AIEngine, settings as ai_settings

    prov_file = tmp_path / "ai_providers.json"
    monkeypatch.setattr("app.config.AI_PROVIDERS_FILE", prov_file)
    monkeypatch.setattr(ai_settings, "OPENAI_API_KEY", "sk-primary-1234567890")
    monkeypatch.setattr(ai_settings, "OPENAI_API_KEYS", "")
    monkeypatch.setattr(ai_settings, "OPENAI_BASE_URL", "https://primary.example.com/v1")
    monkeypatch.setattr(ai_settings, "OPENAI_MODEL", "primary-model")

    save_fallback_providers([
        {
            "id": "groq_bak",
            "name": "Groq Backup",
            "base_url": "https://api.groq.com/openai/v1",
            "api_key": "gsk_backup_9999999999",
            "model": "openai/gpt-oss-120b",
            "enabled": True,
        }
    ], path=prov_file)

    engine = AIEngine()
    called_keys: list[str] = []

    async def fake_chat_complete(
        model_name, messages, max_tokens, temperature, json_mode=False, api_key="", base_url=None
    ):
        called_keys.append(api_key)
        if api_key == "sk-primary-1234567890":
            raise RuntimeError("429 Too Many Requests - rate_limit exceeded")
        return "OK từ nguồn dự phòng"

    monkeypatch.setattr(engine, "_chat_complete", fake_chat_complete)

    # Lần 1: Gọi primary gặp 429 → tự chuyển sang groq_bak & đưa primary vào cooldown
    reply1, used_model1 = await engine._chat_with_fallback(
        messages=[{"role": "user", "content": "Xin chào"}],
        max_tokens=50,
        temperature=0.5,
    )
    assert reply1 == "OK từ nguồn dự phòng"
    assert used_model1 == "openai/gpt-oss-120b"
    assert called_keys == ["sk-primary-1234567890", "gsk_backup_9999999999"]

    # Kiểm tra trạng thái cooldown của primary & stats của groq_bak
    all_provs = ai_settings.get_ai_providers()
    assert len(all_provs) == 2
    assert engine.get_provider_runtime_status(all_provs[0])["status"] == "cooldown"
    assert engine.get_provider_runtime_status(all_provs[0])["cooldown_remaining_sec"] > 0
    assert engine.get_provider_runtime_status(all_provs[1])["status"] == "ready"
    assert engine.get_provider_runtime_status(all_provs[1])["ok_count"] == 1

    # Lần 2: Primary đang cooldown → bỏ qua primary, gọi thẳng groq_bak
    called_keys.clear()
    reply2, _ = await engine._chat_with_fallback(
        messages=[{"role": "user", "content": "Còn hàng không?"}],
        max_tokens=50,
        temperature=0.5,
    )
    assert reply2 == "OK từ nguồn dự phòng"
    assert called_keys == ["gsk_backup_9999999999"]


@pytest.mark.asyncio
async def test_ai_providers_vision_400_skips_without_text_cooldown(tmp_path, monkeypatch):
    from app.config import save_fallback_providers
    from app.services.ai_engine import AIEngine, settings as ai_settings

    prov_file = tmp_path / "ai_providers.json"
    monkeypatch.setattr("app.config.AI_PROVIDERS_FILE", prov_file)
    monkeypatch.setattr(ai_settings, "OPENAI_API_KEY", "gsk_text_only_12345678")
    monkeypatch.setattr(ai_settings, "OPENAI_API_KEYS", "")
    monkeypatch.setattr(ai_settings, "OPENAI_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setattr(ai_settings, "OPENAI_MODEL", "openai/gpt-oss-120b")

    save_fallback_providers([
        {
            "id": "gemini_vision",
            "name": "Gemini Vision",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
            "api_key": "AIzaSyVisionKey12345678",
            "model": "gemini-2.5-flash-lite",
            "enabled": True,
        }
    ], path=prov_file)

    engine = AIEngine()
    calls: list[tuple[str, str]] = []

    async def fake_chat_complete(
        model_name, messages, max_tokens, temperature, json_mode=False, api_key="", base_url=None
    ):
        is_img = isinstance(messages[-1].get("content"), list)
        calls.append((api_key, "vision" if is_img else "text"))
        if is_img and api_key == "gsk_text_only_12345678":
            raise RuntimeError("400 Bad Request: model does not support image_url / vision input")
        return "Đã xử lý"

    monkeypatch.setattr(engine, "_chat_complete", fake_chat_complete)

    # Gọi Vision → nguồn #1 báo 400 không hỗ trợ ảnh → nhảy sang Gemini Vision
    res_vis, model_vis = await engine._chat_with_fallback(
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": "Xem ảnh"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA="}},
            ],
        }],
        max_tokens=100,
        temperature=0.2,
    )
    assert res_vis == "Đã xử lý"
    assert model_vis == "gemini-2.5-flash-lite"

    # Nguồn #1 KHÔNG bị cooldown cho chat chữ bình thường
    primary_prov = ai_settings.get_ai_providers()[0]
    assert engine.get_provider_runtime_status(primary_prov)["status"] == "ready"

    calls.clear()
    res_txt, model_txt = await engine._chat_with_fallback(
        messages=[{"role": "user", "content": "Giá bao nhiêu?"}],
        max_tokens=50,
        temperature=0.5,
    )
    assert res_txt == "Đã xử lý"
    assert model_txt == "openai/gpt-oss-120b"
    assert calls == [("gsk_text_only_12345678", "text")]


def test_ai_providers_api_crud_and_key_masking(tmp_path, monkeypatch):
    from app.main import app
    from app.config import load_fallback_providers
    from app.services.ai_engine import ai_engine

    prov_file = tmp_path / "ai_providers.json"
    monkeypatch.setattr("app.config.AI_PROVIDERS_FILE", prov_file)
    ai_engine.reset_clients()

    with TestClient(app) as client:
        # 0a. Chưa mở khóa mật khẩu → các API cấu hình AI phải trả 403
        assert client.get("/api/system/ai-providers").status_code == 403
        assert client.put("/api/system/ai-providers", json={"providers": []}).status_code == 403
        assert client.post("/api/system/ai-providers/test", json={}).status_code == 403
        assert client.post("/api/system/ai-telegram-config", json={"openai_model": "x"}).status_code == 403

        # 0b. Giao diện HTML không được lộ mật khẩu quản trị dạng chữ thường
        r_dash = client.get("/dashboard")
        assert r_dash.status_code == 200
        assert "datk2005" not in r_dash.text

        # 0c. Nhập sai mật khẩu trả 403; nhập đúng 'datk2005' trả 200 + token phiên
        assert client.post("/api/system/ai-admin-unlock", json={"password": "wrong"}).status_code == 403
        r_unlock = client.post("/api/system/ai-admin-unlock", json={"password": "datk2005"})
        assert r_unlock.status_code == 200
        d_unlock = r_unlock.json()
        assert d_unlock["unlocked"] is True
        admin_hdrs = {"X-AI-Admin-Token": d_unlock["token"]}

        # 1. PUT lưu 2 nguồn mới
        r_put = client.put("/api/system/ai-providers", headers=admin_hdrs, json={
            "providers": [
                {
                    "id": "",
                    "name": "Groq Free",
                    "base_url": "https://api.groq.com/openai/v1",
                    "model": "openai/gpt-oss-120b",
                    "api_key": "gsk_super_secret_abcd1234",
                    "enabled": True,
                },
                {
                    "id": "mistral_1",
                    "name": "Mistral Free",
                    "base_url": "https://api.mistral.ai/v1",
                    "model": "mistral-small-latest",
                    "api_key": "mst_secret_key_xyz9876",
                    "enabled": True,
                },
            ]
        })
        assert r_put.status_code == 200
        d_put = r_put.json()
        assert d_put["success"] is True
        assert len(d_put["providers"]) == 2
        saved_groq_id = d_put["providers"][0]["id"]
        assert saved_groq_id.startswith("prov_")

        # 2. GET phải che key, không lộ raw secret
        r_get = client.get("/api/system/ai-providers", headers=admin_hdrs)
        assert r_get.status_code == 200
        d_get = r_get.json()
        assert len(d_get["presets"]) >= 7
        assert len(d_get["providers"]) == 2
        assert d_get["providers"][0]["api_key_masked"] == "gsk_...1234"
        assert "gsk_super_secret_abcd1234" not in r_get.text
        assert "mst_secret_key_xyz9876" not in r_get.text

        # 3. PUT đổi tên & xóa 1 nguồn, để trống api_key của nguồn còn lại → phải giữ nguyên key cũ
        r_upd = client.put("/api/system/ai-providers", headers=admin_hdrs, json={
            "providers": [
                {
                    "id": saved_groq_id,
                    "name": "Groq Renamed",
                    "base_url": "https://api.groq.com/openai/v1",
                    "model": "openai/gpt-oss-120b",
                    "api_key": "",
                    "enabled": True,
                }
            ]
        })
        assert r_upd.status_code == 200
        stored = load_fallback_providers(prov_file)
        assert len(stored) == 1
        assert stored[0]["name"] == "Groq Renamed"
        assert stored[0]["api_key"] == "gsk_super_secret_abcd1234"

        # 4. POST /api/system/ai-providers/test kiểm tra 1 nguồn & giữ key cũ nếu api_key trống
        async def fake_chat_ok(model_name, messages, max_tokens, temperature, json_mode=False, api_key="", base_url=None):
            assert api_key == "gsk_super_secret_abcd1234"
            return "ok"

        monkeypatch.setattr(ai_engine, "_chat_complete", fake_chat_ok)
        r_test = client.post("/api/system/ai-providers/test", headers=admin_hdrs, json={
            "provider": {
                "id": saved_groq_id,
                "name": "Groq Renamed",
                "base_url": "https://api.groq.com/openai/v1",
                "model": "openai/gpt-oss-120b",
                "api_key": "",
            }
        })
        assert r_test.status_code == 200
        d_test = r_test.json()
        assert d_test["ok_count"] == 1
        assert d_test["results"][0]["success"] is True

        # 5. Khóa lại → token bị thu hồi, gọi tiếp phải trả 403
        r_lock = client.post("/api/system/ai-admin-lock", headers=admin_hdrs)
        assert r_lock.status_code == 200
        assert client.get("/api/system/ai-providers", headers=admin_hdrs).status_code == 403

    ai_engine.reset_clients()


@pytest.mark.asyncio
async def test_price_quote_reply_sends_default_phone_address_footer(db_session):
    from datetime import datetime
    from unittest.mock import AsyncMock, patch
    from app.services.conversation_service import ConversationService

    cs = ConversationService()
    conv = Conversation(
        pancake_conversation_id="p_quote_footer_1",
        page_id="page1",
        customer_name="Khách test báo giá",
        detected_language=Language.LAO,
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        order_notified=False,
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)

    # TH1: AI trả lời báo giá (119.000 ກີບ) → gửi đủ 2 tin: (1) báo giá AI, (2) câu mặc định xin SĐT + địa chỉ + COD/freeship
    m1 = Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="1ກ້ອງລາຄາ119ແທ້ບໍ",
        processed=False,
        created_at=datetime.utcnow(),
    )
    db_session.add(m1)
    await db_session.commit()
    await db_session.refresh(m1)

    quote_text = (
        "ແມ່ນແລ້ວເຈົ້າ, ນ້ຳຫອມຟີໂຣໂມນ DMT96 ຮັບ 1 ກ້ອງ ລາຄາ *119.000 ກີບ* ເດີເຈົ້າ ✨\n"
        "ສົ່ງຟຣີ, ເກັບເງິນປາຍທາງ ແລະ ກວດເຄື່ອງກ່ອນຈ່າຍໄດ້ເຈົ້າ."
    )
    with (
        patch(
            "app.services.conversation_service.ai_engine.generate_reply",
            new=AsyncMock(return_value={
                "reply": quote_text,
                "language": Language.LAO,
                "is_escalate": False,
                "is_order_confirmed": False,
                "order_data": None,
            }),
        ),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"ok": True})) as mock_send,
        patch("app.services.conversation_service.staff_control.record_ai_sent", new=AsyncMock()) as mock_rec,
    ):
        await cs._reply_to_customer_message(db_session, conv, m1, m1.content, "")
        assert mock_send.await_count == 2
        assert mock_send.await_args_list[0].args == ("p_quote_footer_1", quote_text)
        assert mock_send.await_args_list[1].args == ("p_quote_footer_1", ConversationService.DEFAULT_PRICE_QUOTE_FOOTER)
        mock_rec.assert_awaited_once_with(
            "p_quote_footer_1",
            sent_texts=[quote_text, ConversationService.DEFAULT_PRICE_QUOTE_FOOTER],
        )

    # TH2: AI trả lời không phải báo giá → chỉ gửi 1 tin, không gửi kèm câu mặc định
    m2 = Message(
        conversation_id=conv.id,
        sender=MessageSender.CUSTOMER,
        content="ມີສີຫຍັງແດ່?",
        processed=False,
        created_at=datetime.utcnow(),
    )
    db_session.add(m2)
    await db_session.commit()
    await db_session.refresh(m2)

    non_quote_text = "ມີສີດຳ ແລະ ສີຂາວເຈົ້າ ລູກຄ້າມັກສີໃດເຈົ້າ?"
    with (
        patch(
            "app.services.conversation_service.ai_engine.generate_reply",
            new=AsyncMock(return_value={
                "reply": non_quote_text,
                "language": Language.LAO,
                "is_escalate": False,
                "is_order_confirmed": False,
                "order_data": None,
            }),
        ),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"ok": True})) as mock_send,
        patch("app.services.conversation_service.staff_control.record_ai_sent", new=AsyncMock()) as mock_rec,
    ):
        await cs._reply_to_customer_message(db_session, conv, m2, m2.content, "")
        assert mock_send.await_count == 1
        assert mock_send.await_args_list[0].args == ("p_quote_footer_1", non_quote_text)
        mock_rec.assert_awaited_once_with("p_quote_footer_1", sent_texts=[non_quote_text])

    # TH3: Kiểm tra không nhân đôi nếu nội dung đã có sẵn footer hoặc đang escalate
    assert cs._is_price_quote_reply(quote_text + "\n" + ConversationService.DEFAULT_PRICE_QUOTE_FOOTER) is False
    assert cs._is_price_quote_reply("ລາຄາ 199,000 kip") is True


@pytest.mark.asyncio
async def test_ai_providers_empty_content_rotates_to_next_provider(tmp_path, monkeypatch):
    from app.config import save_fallback_providers
    from app.services.ai_engine import AIEngine, settings as ai_settings

    prov_file = tmp_path / "ai_providers.json"
    monkeypatch.setattr("app.config.AI_PROVIDERS_FILE", prov_file)
    monkeypatch.setattr(ai_settings, "OPENAI_API_KEY", "sk-empty-1234567890")
    monkeypatch.setattr(ai_settings, "OPENAI_API_KEYS", "")
    monkeypatch.setattr(ai_settings, "OPENAI_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setattr(ai_settings, "OPENAI_MODEL", "openai/gpt-oss-120b")

    save_fallback_providers([
        {
            "id": "or_bak",
            "name": "OpenRouter Backup",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": "sk-or-backup-999999",
            "model": "openrouter/auto",
            "enabled": True,
        }
    ], path=prov_file)

    engine = AIEngine()
    called: list[str] = []

    async def fake_chat_complete(
        model_name, messages, max_tokens, temperature, json_mode=False, api_key="", base_url=None
    ):
        called.append(api_key)
        if api_key == "sk-empty-1234567890":
            return ""
        return "ສະບາຍດີ ມີສົ່ງຟຣີເຈົ້າ"

    monkeypatch.setattr(engine, "_chat_complete", fake_chat_complete)

    reply, model = await engine._chat_with_fallback(
        messages=[{"role": "user", "content": "ສະບາຍດີ"}],
        max_tokens=180,
        temperature=0.5,
    )
    assert reply == "ສະບາຍດີ ມີສົ່ງຟຣີເຈົ້າ"
    assert model == "openrouter/auto"
    assert called == ["sk-empty-1234567890", "sk-or-backup-999999"]


@pytest.mark.asyncio
async def test_returning_customer_new_ad_v40_sends_quick_reply_ignoring_old_hv03357(db_session):
    import json
    from datetime import datetime, timedelta
    from app.models.product import Product
    from app.models.staff import StaffControl
    from app.workers.polling_worker import PollingWorker, _processed_message_ids, _last_conversation_check
    from sqlalchemy import select

    _processed_message_ids.clear()
    _last_conversation_check.clear()

    db_session.add_all([
        Product(
            code="HV03357",
            name="Khoan HV03357",
            price=299000,
            is_active=True,
            auto_reply_template=json.dumps([
                {"text": "HV03357 ລາຄາ 299,000 ກີບ", "photos": ["https://example.com/hv03357.jpg"]}
            ]),
        ),
        Product(
            code="DMT53",
            name="SP DMT53",
            price=199000,
            is_active=True,
            auto_reply_template=json.dumps([
                {"text": "DMT53 sai ma", "photos": ["https://example.com/dmt53.jpg"]}
            ]),
        ),
        Product(
            code="V40",
            name="Dụng cụ buộc thép V40",
            price=149000,
            is_active=True,
            auto_reply_template=json.dumps([
                {"text": "V40 ເຄື່ອງມືມັດເຫຼັກກ້າອັດຕະໂນມັດ ລາຄາ 149,000 ກີບ ສົ່ງຟຣີ!", "photos": ["https://example.com/v40.jpg"]}
            ]),
        ),
    ])
    old_time = datetime.utcnow() - timedelta(days=2)
    conv = Conversation(
        pancake_conversation_id="p1_phet_v40",
        page_id="p1",
        customer_name="ເພັດ ພິມມະສອນ",
        detected_language=Language.LAO,
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        order_notified=True,
        customer_phone="02055558888",
        customer_address="Ban Phonsavanh, Vientiane",
        first_customer_message_at=old_time,
        last_customer_message_at=old_time,
        last_ai_message_at=old_time,
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)

    # Lịch sử cũ ngày 27/11 (HV03357 + SĐT cũ)
    db_session.add_all([
        Message(
            conversation_id=conv.id,
            pancake_message_id="m_old_hv_card",
            sender=MessageSender.SYSTEM,
            content="[Quảng cáo/Đính kèm]: HV03357 máy khoan",
            raw_payload=json.dumps({"ad_id": "111", "attachments": [{"ad_id": "111", "description": "HV03357 máy khoan"}]}),
            processed=True,
            created_at=old_time,
        ),
        Message(
            conversation_id=conv.id,
            pancake_message_id="m_old_cust",
            sender=MessageSender.CUSTOMER,
            content="02055558888 Ban Phonsavanh Vientiane",
            processed=True,
            created_at=old_time,
        ),
        Message(
            conversation_id=conv.id,
            pancake_message_id="m_old_ai_hv",
            sender=MessageSender.AI,
            content="HV03357 ລາຄາ 299,000 ກີບ 02099991111",
            processed=True,
            created_at=old_time,
        ),
    ])
    await db_session.commit()

    # Ngày 29/11: khách cũ bấm quảng cáo 22/11-V40 + thông báo trả lời QC + tin chào Page DMT53 + khách hỏi giá
    fake_msgs_v40 = {
        "messages": [
            {
                "id": "m_v40_ad",
                "message": "",
                "from": {"id": "p1", "name": "Royal Home"},
                "attachments": [
                    {
                        "ad_id": "120252099808380267",
                        "title": "22/11-V40",
                        "description": "V40 🔧 ເຄື່ອງມືມັດເຫຼັກກ້າອັດຕະໂນມັດ – ຕົວຊ່ວຍມືອາຊີບ",
                    }
                ],
            },
            {
                "id": "m_v40_replied_notice",
                "message": "ເພັດ ພິມມະສອນ đã trả lời một quảng cáo.",
                "from": {"id": "p1", "name": "Royal Home"},
            },
            {
                "id": "m_v40_page_greet",
                "message": "ສະບາຍດີ ເພັດ! ເຮົາສາມາດຊ່ວຍຫຍັງທ່ານໄດ້ແດ່? DMT53",
                "from": {"id": "p1", "name": "Royal Home"},
            },
            {
                "id": "m_v40_cust_q",
                "message": "ລາຄາໂປຣທໍ່ໃດ",
                "from": {"id": "u_phet", "name": "ເພັດ ພິມມະສອນ"},
            },
        ]
    }

    worker = PollingWorker()
    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=fake_msgs_v40)),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_phet_v40", "type": "INBOX", "page_id": "p1", "updated_at": "2026-11-29T20:25:00", "customers": [{"id": "u_phet", "name": "ເພັດ ພິມມະສອນ"}]},
            sync_only=False,
        )
        assert mock_send.await_count == 1
        assert "V40" in mock_send.await_args.args[1]
        assert "DMT53" not in mock_send.await_args.args[1]
        assert mock_send.await_args.kwargs.get("content_urls") == ["https://example.com/v40.jpg"]

    sc = (await db_session.execute(select(StaffControl).where(StaffControl.pancake_conversation_id == "p1_phet_v40"))).scalar_one_or_none()
    assert sc is None or not sc.staff_active

    # Tin nhắn hỏi tiếp sau đó sau khi đã nhận mẫu V40: KHÔNG gửi lại mẫu V40 mà chuyển AI trả lời đúng SP V40
    from app.services.staff_control import _ai_last_sent
    _ai_last_sent.clear()

    fake_msgs_v40_followup = {
        "messages": fake_msgs_v40["messages"] + [
            {
                "id": "m_v40_cust_q2",
                "message": "ມີປະກັນບໍ່?",
                "from": {"id": "u_phet", "name": "ເພັດ ພິມມະສອນ"},
            },
        ]
    }
    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=fake_msgs_v40_followup)),
        patch(
            "app.services.conversation_service.ai_engine.generate_reply",
            new=AsyncMock(return_value={
                "reply": "ມີປະກັນປ່ຽນໃໝ່ໃຫ້ເຈົ້າ!",
                "language": Language.LAO,
                "is_escalate": False,
                "is_order_confirmed": False,
                "order_data": None,
            }),
        ) as mock_ai,
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send2,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_phet_v40", "type": "INBOX", "page_id": "p1", "updated_at": "2026-11-29T20:26:00", "customers": [{"id": "u_phet", "name": "ເພັດ ພິມມະສອນ"}]},
            sync_only=False,
        )
        mock_ai.assert_awaited_once()
        assert mock_ai.await_args.kwargs["matched_product"].code == "V40"
        mock_send2.assert_awaited_once_with("p1_phet_v40", "ມີປະກັນປ່ຽນໃໝ່ໃຫ້ເຈົ້າ!")


@pytest.mark.asyncio
async def test_botcake_private_reply_d161_sends_quick_reply_for_new_and_returning_customer(db_session):
    import json
    from datetime import datetime, timedelta
    from app.models.product import Product
    from app.models.staff import StaffControl
    from app.workers.polling_worker import PollingWorker, _processed_message_ids, _last_conversation_check
    from sqlalchemy import select

    _processed_message_ids.clear()
    _last_conversation_check.clear()

    db_session.add(Product(
        code="D161",
        name="Mô tơ quạt D161",
        price=169000,
        is_active=True,
        auto_reply_template=json.dumps([
            {"text": "D161 ມໍເຕີພັດລົມ GARENDE 50W ລາຄາ 169,000 ກີບ ສົ່ງຟຣີ!", "photos": ["https://example.com/d161.jpg"]}
        ]),
    ))
    await db_session.commit()

    def build_botcake_msgs(prefix: str):
        return {
            "messages": [
                {
                    "id": f"{prefix}_notice",
                    "message": "Bạn đang phản hồi bình luận của người dùng về bài viết trên Trang của mình. (Link Facebook)",
                    "from": {"id": "p1", "name": "Royal Home"},
                },
                {
                    "id": f"{prefix}_post",
                    "message": "",
                    "from": {"id": "p1", "name": "Botcake"},
                    "source": "botcake",
                    "attachments": [
                        {
                            "type": "post",
                            "post": {"description": "D161/ ⚡ ມໍເຕີພັດລົມ GARENDE 50W - ປ່ຽນມໍເຕີໃໝ່"},
                            "comment": {"content": "18ນີ້ວລາຄາທໍ່ໃດ"},
                        }
                    ],
                },
                {
                    "id": f"{prefix}_greet",
                    "message": "ສະບາຍດີ ທຸມມາ ອິນໜູແພງ",
                    "from": {"id": "p1", "name": "Royal Home"},
                },
            ]
        }

    worker = PollingWorker()

    # Case A: Khách mới hoàn toàn được Botcake mở Private Reply (kể cả conv_data có gắn comment_id nhưng type=INBOX)
    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=build_botcake_msgs("new"))),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send_new,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_thumma_new", "type": "INBOX", "comment_id": "cmt_999", "page_id": "p1", "updated_at": "2026-12-17T19:33:00", "customers": [{"id": "u_thumma", "name": "ທຸມມາ ອິນໜູແພງ"}]},
            sync_only=False,
        )
        assert mock_send_new.await_count == 1
        assert "D161" in mock_send_new.await_args.args[1]
        assert mock_send_new.await_args.kwargs.get("content_urls") == ["https://example.com/d161.jpg"]

        # Poll lại ngay sau đó không được gửi trùng
        await worker._process_conversation(
            db_session,
            {"id": "p1_thumma_new", "type": "INBOX", "comment_id": "cmt_999", "page_id": "p1", "updated_at": "2026-12-17T19:33:05", "customers": [{"id": "u_thumma", "name": "ທຸມມາ ອິນໜູແພງ"}]},
            sync_only=False,
        )
        assert mock_send_new.await_count == 1

    sc_new = (await db_session.execute(select(StaffControl).where(StaffControl.pancake_conversation_id == "p1_thumma_new"))).scalar_one_or_none()
    assert sc_new is None or not sc_new.staff_active

    # Case B: Khách cũ đã từng chat mua hàng trước đây, hôm nay Botcake tự rep bình luận bài D161 → vẫn phải gửi câu trả lời nhanh D161!
    old_t = datetime.utcnow() - timedelta(days=5)
    old_conv = Conversation(
        pancake_conversation_id="p1_thumma_returning",
        page_id="p1",
        customer_name="ທຸມມາ ອິນໜູແພງ",
        detected_language=Language.LAO,
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        order_notified=False,
        first_customer_message_at=old_t,
        last_customer_message_at=old_t,
        last_ai_message_at=old_t,
    )
    db_session.add(old_conv)
    await db_session.commit()
    await db_session.refresh(old_conv)
    db_session.add(Message(
        conversation_id=old_conv.id,
        pancake_message_id="old_ai_1",
        sender=MessageSender.AI,
        content="Tin tư vấn sản phẩm cũ",
        processed=True,
        created_at=old_t,
    ))
    await db_session.commit()

    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=build_botcake_msgs("ret"))),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send_ret,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_thumma_returning", "type": "INBOX", "comment_id": "cmt_888", "page_id": "p1", "updated_at": "2026-12-17T19:35:00", "customers": [{"id": "u_thumma2", "name": "ທຸມມາ ອິນໜູແພງ"}]},
            sync_only=False,
        )
        assert mock_send_ret.await_count == 1
        assert "D161" in mock_send_ret.await_args.args[1]
        assert mock_send_ret.await_args.kwargs.get("content_urls") == ["https://example.com/d161.jpg"]


@pytest.mark.asyncio
async def test_botcake_duplicate_same_post_dmt34_sends_once_and_staff_dot_stops(db_session):
    import json
    from app.models.product import Product
    from app.models.staff import StaffControl
    from app.workers.polling_worker import PollingWorker, _processed_message_ids, _last_conversation_check
    from app.services.staff_control import _ai_last_sent
    from sqlalchemy import select

    _processed_message_ids.clear()
    _last_conversation_check.clear()
    _ai_last_sent.clear()

    db_session.add_all([
        Product(
            code="DMT34",
            name="Kéo cắt cành DMT34",
            price=189000,
            is_active=True,
            auto_reply_template=json.dumps([
                {"text": "DMT34 ກຳລັງຈັດໂປຣ 189,000 ກີບ ສົ່ງຟຣີທົ່ວປະເທດ!", "photos": ["https://example.com/dmt34.jpg"]}
            ]),
        ),
        Product(
            code="V40",
            name="Máy buộc thép V40",
            price=299000,
            is_active=True,
            auto_reply_template=json.dumps([
                {"text": "V40 ເຄື່ອງມືມັດເຫຼັກກ້າ ລາຄາ 299,000 ກີບ ສົ່ງຟຣີ!", "photos": ["https://example.com/v40.jpg"]}
            ]),
        ),
    ])
    await db_session.commit()

    def build_pr_msgs(idx: int, code: str = "DMT34"):
        desc = (
            "DMT34/ 🔥 ຕົວຊ່ວຍຂອງໃຈຄົນຮັກສວນ!"
            if code == "DMT34"
            else "V40 🔧 ເຄື່ອງມືມັດເຫຼັກກ້າອັດຕະໂນມັດ"
        )
        return [
            {
                "id": f"m_{code}_{idx}_notice",
                "message": "Bạn đang phản hồi bình luận của người dùng về bài viết trên Trang của mình. (Link Facebook)",
                "from": {"id": "p1", "name": "Royal Home"},
            },
            {
                "id": f"m_{code}_{idx}_post",
                "message": "",
                "from": {"id": "p1", "name": "Botcake"},
                "source": "botcake",
                "attachments": [
                    {
                        "type": "post",
                        "post": {"description": desc},
                        "comment": {"content": "ລາຄາ"},
                    }
                ],
            },
            {
                "id": f"m_{code}_{idx}_greet",
                "message": "ສະບາຍດີ ດອກໄກ່ຕີພະມ້າຕໍ່ຄົນ ຕ່ອຍ",
                "from": {"id": "p1", "name": "Royal Home"},
            },
        ]

    worker = PollingWorker()
    batch1 = build_pr_msgs(1, "DMT34") + build_pr_msgs(2, "DMT34")[:-1]

    # Sub-case 1 & 2: Botcake đẩy cùng bài DMT34 2 lần liên tiếp (không có dấu ".") -> chỉ gửi 1 lần Câu trả lời nhanh
    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value={"messages": batch1})),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_dup_dmt34", "type": "INBOX", "comment_id": "c_1", "page_id": "p1", "updated_at": "2026-12-17T20:57:00", "customers": [{"id": "u_d1", "name": "ດອກໄກ່"}]},
            sync_only=False,
        )
        assert mock_send.await_count == 1
        assert "DMT34" in mock_send.await_args.args[1]
        assert mock_send.await_args.kwargs.get("content_urls") == ["https://example.com/dmt34.jpg"]

        # Poll kế tiếp Botcake đẩy thêm lần nữa cùng bài DMT34 -> KHÔNG gửi trùng lần 2 (kể cả khi hết rate limit)
        _ai_last_sent.clear()
        batch2 = batch1 + build_pr_msgs(3, "DMT34")
        with patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value={"messages": batch2})):
            await worker._process_conversation(
                db_session,
                {"id": "p1_dup_dmt34", "type": "INBOX", "comment_id": "c_2", "page_id": "p1", "updated_at": "2026-12-17T20:57:10", "customers": [{"id": "u_d1", "name": "ດອກໄກ່"}]},
                sync_only=False,
            )
            assert mock_send.await_count == 1

    # Sub-case 2b: Khách hỏi tiếp sau khi đã nhận DMT34 -> không gửi lại mẫu DMT34 mà gọi AI trả lời
    _ai_last_sent.clear()
    batch_cust_q = batch1 + build_pr_msgs(3, "DMT34") + [
        {"id": "m_dmt34_cust_q", "message": "ລາຄາເທົ່າໃດ?", "from": {"id": "u_d1", "name": "ດອກໄກ່"}}
    ]
    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value={"messages": batch_cust_q})),
        patch(
            "app.services.conversation_service.ai_engine.generate_reply",
            new=AsyncMock(return_value={
                "reply": "DMT34 ລາຄາ 189,000 ກີບເຈົ້າ!",
                "language": Language.LAO,
                "is_escalate": False,
                "is_order_confirmed": False,
                "order_data": None,
            }),
        ) as mock_ai,
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send_ai,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_dup_dmt34", "type": "INBOX", "comment_id": "c_2", "page_id": "p1", "updated_at": "2026-12-17T20:57:20", "customers": [{"id": "u_d1", "name": "ດອກໄກ່"}]},
            sync_only=False,
        )
        mock_ai.assert_awaited_once()
        assert mock_ai.await_args.kwargs["matched_product"].code == "DMT34"
        from app.services.conversation_service import ConversationService
        assert mock_send_ai.await_count == 2
        assert "189,000" in mock_send_ai.await_args_list[0].args[1]
        assert mock_send_ai.await_args_list[1].args[1] == ConversationService.DEFAULT_PRICE_QUOTE_FOOTER

    # Sub-case 3: Cùng ngày đó nhưng đổi sang MÃ KHÁC (V40) -> PHẢI gửi câu trả lời nhanh của V40!
    _ai_last_sent.clear()
    batch_v40 = batch_cust_q + build_pr_msgs(4, "V40")
    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value={"messages": batch_v40})),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send_v40,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_dup_dmt34", "type": "INBOX", "comment_id": "c_v40", "page_id": "p1", "updated_at": "2026-12-17T21:00:00", "customers": [{"id": "u_d1", "name": "ດອກໄກ່"}]},
            sync_only=False,
        )
        assert mock_send_v40.await_count == 1
        assert "V40" in mock_send_v40.await_args.args[1]
        assert mock_send_v40.await_args.kwargs.get("content_urls") == ["https://example.com/v40.jpg"]

    # Sub-case 4: Đúng kịch bản ảnh 3 - có dấu chấm "." do nhân viên gửi ở cuối -> bot PHẢI DỪNG, gửi 0 tin!
    _ai_last_sent.clear()
    batch_with_dot = build_pr_msgs(10, "DMT34") + build_pr_msgs(11, "DMT34")[:-1] + [
        {"id": "m_staff_dot", "message": ".", "from": {"id": "p1", "name": "Nhân viên Sale"}}
    ]
    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value={"messages": batch_with_dot})),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send_dot,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_dot_dmt34", "type": "INBOX", "comment_id": "c_dot", "page_id": "p1", "updated_at": "2026-12-17T20:58:00", "customers": [{"id": "u_d2", "name": "Khách chấm"}]},
            sync_only=False,
        )
        assert mock_send_dot.await_count == 0

        sc_dot = (await db_session.execute(select(StaffControl).where(StaffControl.pancake_conversation_id == "p1_dot_dmt34"))).scalar_one_or_none()
        assert sc_dot is not None and sc_dot.staff_active is True

        # Kể cả khi timeout 3s nhân viên trôi qua và Botcake đẩy tiếp DMT34 lần nữa, đã có "." của nhân viên trên bài DMT34 thì vẫn không gửi
        sc_dot.staff_active = False
        await db_session.commit()
        batch_after_dot = batch_with_dot + build_pr_msgs(12, "DMT34")
        with patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value={"messages": batch_after_dot})):
            await worker._process_conversation(
                db_session,
                {"id": "p1_dot_dmt34", "type": "INBOX", "comment_id": "c_dot2", "page_id": "p1", "updated_at": "2026-12-17T20:58:15", "customers": [{"id": "u_d2", "name": "Khách chấm"}]},
                sync_only=False,
            )
            assert mock_send_dot.await_count == 0


@pytest.mark.asyncio
async def test_returning_customer_thai_ad_notice_dmt21_sends_quick_reply_immediately(db_session):
    import json
    from datetime import datetime, timedelta
    from app.models.product import Product
    from app.models.staff import StaffControl
    from app.workers.polling_worker import PollingWorker, _processed_message_ids, _last_conversation_check
    from app.services.staff_control import _ai_last_sent
    from sqlalchemy import select

    _processed_message_ids.clear()
    _last_conversation_check.clear()
    _ai_last_sent.clear()

    db_session.add_all([
        Product(
            code="HV03686",
            name="Sản phẩm cũ HV03686",
            price=150000,
            is_active=True,
            auto_reply_template=json.dumps([
                {"text": "HV03686 ລາຄາ 150,000 ກີບ", "photos": ["https://example.com/hv03686.jpg"]}
            ]),
        ),
        Product(
            code="DMT21",
            name="Vỉ hấp inox DMT21",
            price=129000,
            is_active=True,
            auto_reply_template=json.dumps([
                {"text": "DMT21 ຊຶ້ງໜຶ້ງສະແຕນເລດ ລາຄາ 129,000 ກີບ ສົ່ງຟຣີ!", "photos": ["https://example.com/dmt21.jpg"]}
            ]),
        ),
    ])
    await db_session.commit()

    old_t = datetime.utcnow() - timedelta(days=30)
    conv = Conversation(
        pancake_conversation_id="p1_phaya_dmt21",
        page_id="p1",
        customer_name="ຜ້າຍ ຈິດທະຈອນ",
        detected_language=Language.LAO,
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        order_notified=False,
        first_customer_message_at=old_t,
        last_customer_message_at=old_t,
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)

    db_session.add(
        Message(
            conversation_id=conv.id,
            pancake_message_id="m_old_hv03686",
            sender=MessageSender.STAFF,
            content="👉 ສົນໃຈສັ່ງຊື້ - ກະລຸນາຝາກເບີໂທຕິດຕໍ່ ☎️ /HV03686 - NA173",
            processed=True,
            created_at=old_t,
        )
    )
    await db_session.commit()

    fake_msgs = {
        "messages": [
            {
                "id": "m_th_ad_notice",
                "message": "ຜ້າຍ ຈິດທະຈອນ ตอบกลับโฆษณา",
                "from": {"id": "p1", "name": "Royal Home"},
            },
            {
                "id": "m_th_greet",
                "message": "ສະບາຍດີ ຜ້າຍ! ເຮົາສາມາດຊ່ວຍຫຍັງທ່ານໄດ້ແດ່?",
                "from": {"id": "p1", "name": "Royal Home"},
            },
            {
                "id": "m_th_ad_card",
                "message": "",
                "from": {"id": "p1", "name": "Royal Home"},
                "attachments": [
                    {
                        "ad_id": "120252425924410267",
                        "title": "13/12-DMT21",
                        "description": "DMT21/ 🔥 ລາວມືແລ້ວຕ້ອງມີ! ນໍ້າຕາໜ້າສະແຕນເລດ ແຂງແຮງ ທົນທານ",
                    }
                ],
            },
            {
                "id": "m_th_cust_q",
                "message": "ສິນຄ້າຊິ້ນນີ້ລາຄາເທົ່າໃດ?",
                "from": {"id": "u_phaya", "name": "ຜ້າຍ ຈິດທະຈອນ"},
            },
        ]
    }

    worker = PollingWorker()
    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=fake_msgs)),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_phaya_dmt21", "type": "INBOX", "page_id": "p1", "updated_at": "2026-12-17T22:30:00", "customers": [{"id": "u_phaya", "name": "ຜ້າຍ ຈິດທະຈອນ"}]},
            sync_only=False,
        )
        assert mock_send.await_count == 1
        assert "DMT21" in mock_send.await_args.args[1]
        assert mock_send.await_args.kwargs.get("content_urls") == ["https://example.com/dmt21.jpg"]

    sc = (await db_session.execute(select(StaffControl).where(StaffControl.pancake_conversation_id == "p1_phaya_dmt21"))).scalar_one_or_none()
    assert sc is None or not sc.staff_active


@pytest.mark.asyncio
async def test_real_pancake_botcake_private_reply_v150_and_same_msg_staff_dot(db_session):
    import json
    from app.models.product import Product
    from app.models.staff import StaffControl
    from app.workers.polling_worker import PollingWorker, _processed_message_ids, _last_conversation_check
    from app.services.staff_control import _ai_last_sent
    from sqlalchemy import select

    _processed_message_ids.clear()
    _last_conversation_check.clear()
    _ai_last_sent.clear()

    db_session.add(Product(
        code="V150",
        name="Gối công thái học V150",
        price=199000,
        is_active=True,
        auto_reply_template=json.dumps([
            {"text": "V150 ໝອນຮອງຄໍເພື່ອສຸຂະພາບ ລາຄາ 199,000 ກີບ ສົ່ງຟຣີ!", "photos": ["https://example.com/v150.jpg"]}
        ]),
    ))
    await db_session.commit()

    v150_attachments = [
        {
            "comment": {
                "content": "ລາຄາ",
                "conv_id": "p1_chanthavi_v150",
                "from": "Chanthavi Vongvilai",
                "msg_id": "122121_999",
            },
            "name": "V150/ 🧘‍♀️ ໝອນຮອງຄໍເພື່ອສຸຂະພາບ – ນອນສະບາຍ ຜ່ອນຄາຍທຸກອິລິຍະບົດ",
            "post_attachments": [
                {
                    "description": None,
                    "title": None,
                    "type": "video_direct_response",
                    "url": "https://content.pancake.vn/v150.jpg",
                }
            ],
            "post_type": "video",
            "type": "link",
            "url": "https://facebook.com/p1_123",
        }
    ]

    # Case 1: Đúng cấu trúc JSON thật của Pancake khi Botcake tự trả lời bình luận V150 (có admin_name=Botcake & nội dung bài nằm ở att["name"])
    fake_botcake_msgs = {
        "messages": [
            {
                "id": "m_real_v150_notice",
                "message": "<div>Bạn đang phản hồi bình luận của người dùng về bài viết trên Trang của mình. (<a href='https://facebook.com/reel/123' target='_blank'>Link Facebook</a>)</div>",
                "original_message": "Bạn đang phản hồi bình luận của người dùng về bài viết trên Trang của mình. (Link Facebook)",
                "from": {"id": "p1", "name": "Royal Home"},
                "attachments": [],
            },
            {
                "id": "m_real_v150_greet",
                "message": "<div>ສະບາຍດີ Chanthavi Vongvilai</div>",
                "original_message": "ສະບາຍດີ Chanthavi Vongvilai",
                "from": {
                    "admin_id": "p1",
                    "admin_name": "Botcake",
                    "app_id": 556376998159104,
                    "id": "p1",
                    "name": "Royal Home",
                },
                "attachments": v150_attachments,
            },
        ]
    }

    worker = PollingWorker()
    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=fake_botcake_msgs)),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send,
        patch("app.services.conversation_service.ai_engine.generate_reply", new=AsyncMock()) as mock_ai,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_chanthavi_v150", "type": "INBOX", "page_id": "p1", "updated_at": "2026-12-17T19:04:00", "customers": [{"id": "u_chanthavi", "name": "Chanthavi Vongvilai"}]},
            sync_only=False,
        )
        assert mock_send.await_count == 1
        assert "V150" in mock_send.await_args.args[1]
        assert mock_send.await_args.kwargs.get("content_urls") == ["https://example.com/v150.jpg"]
        mock_ai.assert_not_awaited()

    sc1 = (await db_session.execute(select(StaffControl).where(StaffControl.pancake_conversation_id == "p1_chanthavi_v150"))).scalar_one_or_none()
    assert sc1 is None or not sc1.staff_active

    # Case 2: Nhân viên thật (admin_name=FV367_DatMT_MKT_HV) mở Private Reply bằng dấu "." gắn chung lên đúng message có card V150 -> bot PHẢI im lặng (0 tin)
    _ai_last_sent.clear()
    fake_staff_dot_msgs = {
        "messages": [
            {
                "id": "m_real_dot_notice",
                "message": "คุณกำลังตอบกลับความคิดเห็นของผู้ใช้ต่อโพสต์บนเพจของคุณ (Link Facebook)",
                "original_message": "คุณกำลังตอบกลับความคิดเห็นของผู้ใช้ต่อโพสต์บนเพจของคุณ (Link Facebook)",
                "from": {"id": "p1", "name": "Royal Home"},
                "attachments": [],
            },
            {
                "id": "m_real_dot_card",
                "message": ".",
                "original_message": ".",
                "from": {
                    "admin_name": "FV367_DatMT_MKT_HV",
                    "id": "p1",
                    "name": "Royal Home",
                    "uid": "77219850-255a-49c0-80d4-fee644778294",
                },
                "attachments": v150_attachments,
            },
        ]
    }
    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=fake_staff_dot_msgs)),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send_dot,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_staff_dot_v150", "type": "INBOX", "page_id": "p1", "updated_at": "2026-12-17T20:36:00", "customers": [{"id": "u_dot_real", "name": "ໃບສີ"}]},
            sync_only=False,
        )
        assert mock_send_dot.await_count == 0

    sc2 = (await db_session.execute(select(StaffControl).where(StaffControl.pancake_conversation_id == "p1_staff_dot_v150"))).scalar_one_or_none()
    assert sc2 is not None and sc2.staff_active is True


def test_dashboard_updater_never_self_kills_and_uses_ipv4_httpx(tmp_path, monkeypatch):
    from pathlib import Path
    import httpx
    import updater

    root_dir = Path(__file__).resolve().parent.parent

    # 1. stop_app.bat không được dùng taskkill /T (nếu có /T sẽ tự diệt tiến trình updater.py con của web UI)
    stop_bat = (root_dir / "stop_app.bat").read_text(encoding="utf-8")
    assert "taskkill /F /PID" in stop_bat
    assert "/T /PID" not in stop_bat

    # 2. trigger_system_update không gộp DETACHED_PROCESS với CREATE_NO_WINDOW
    dash_api = (root_dir / "app" / "api" / "dashboard_api.py").read_text(encoding="utf-8")
    fn_idx = dash_api.index("async def trigger_system_update")
    fn_block = dash_api[fn_idx:fn_idx + 1200]
    assert "DETACHED_PROCESS" not in fn_block

    # 3. _get_ipv4_httpx_client trả về httpx.Client hợp lệ
    real_client = updater._get_ipv4_httpx_client(10.0)
    assert isinstance(real_client, httpx.Client)
    real_client.close()

    # 4. fetch_remote_manifest & download_file chạy sạch qua httpx MockTransport
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/version.json"):
            return httpx.Response(200, json={"version": "1.1.14", "sha256": "abc"})
        return httpx.Response(200, content=b"PK\x03\x04TESTZIP")

    monkeypatch.setattr(
        updater,
        "_get_ipv4_httpx_client",
        lambda timeout: httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout),
    )

    manifest = updater.fetch_remote_manifest("https://example.com/version.json", timeout=5.0)
    assert manifest["version"] == "1.1.14"

    out_zip = tmp_path / "pkg.zip"
    updater.download_file("https://example.com/pkg.zip", out_zip, timeout=5.0)
    assert out_zip.read_bytes() == b"PK\x03\x04TESTZIP"


@pytest.mark.asyncio
async def test_botcake_private_reply_empty_attachments_uses_activities_dmt34_and_backfill(db_session):
    import json
    from app.models.product import Product
    from app.models.staff import StaffControl
    from app.workers.polling_worker import PollingWorker, _processed_message_ids, _last_conversation_check
    from app.services.staff_control import _ai_last_sent
    from sqlalchemy import select

    _processed_message_ids.clear()
    _last_conversation_check.clear()
    _ai_last_sent.clear()

    db_session.add_all([
        Product(
            code="DMT34",
            name="Kéo cắt cành DMT34",
            price=129000,
            is_active=True,
            auto_reply_template=json.dumps([
                {"text": "DMT34 ✂️ ກรรໄກຕັດກິ່ງໄມ້ ລາຄາ 129,000 ກີບ ສົ່ງຟຣີ!", "photos": ["https://example.com/dmt34.jpg"]}
            ]),
        ),
        Product(
            code="V40",
            name="Máy buộc thép V40",
            price=299000,
            is_active=True,
            auto_reply_template=json.dumps([
                {"text": "V40 🔧 ເຄື່ອງມືມັດເຫຼັກກ້າ ລາຄາ 299,000 ກີບ ສົ່ງຟຣີ!", "photos": ["https://example.com/v40.jpg"]}
            ]),
        ),
    ])
    await db_session.commit()

    worker = PollingWorker()

    # Case 1: Đúng ca Cha Lor (06:00) — messages ban đầu có attachments=[], nhưng activities đã có bài reel/1433973065001019 chứa DMT34/
    fake_cha_lor = {
        "messages": [
            {
                "id": "m_chalo_notice",
                "message": "<div>Bạn đang phản hồi bình luận của người dùng về bài viết trên Trang của mình. (<a href='https://facebook.com/reel/1433973065001019/?comment_id=2013643040021928'>Link Facebook</a>)</div>",
                "original_message": "Bạn đang phản hồi bình luận của người dùng về bài viết trên Trang của mình. Xem bình luận.(https://facebook.com/reel/1433973065001019/?comment_id=2013643040021928)",
                "from": {"id": "p1", "name": "Royal Home"},
                "inserted_at": "2026-12-17T23:00:34.000000",
                "attachments": [],
            },
            {
                "id": "m_chalo_botcake",
                "message": "<div>ສະບາຍດີ Cha Lor</div>",
                "original_message": "ສະບາຍດີ Cha Lor",
                "from": {"admin_id": "p1", "admin_name": "Botcake", "id": "p1", "name": "Royal Home"},
                "inserted_at": "2026-12-17T23:00:35.000000",
                "attachments": [],
            },
        ],
        "activities": [
            {
                "id": "act_old_v40",
                "inserted_at": "2026-12-16T10:00:00.000000",
                "message": "V40 🔧 bài cũ không khớp ID",
                "attachments": {"ids": ["99999999999"], "target": {"id": "99999999999", "url": "https://www.facebook.com/reel/99999999999/"}},
            },
            {
                "id": "act_dmt34",
                "inserted_at": "2026-12-17T23:00:10.000000",
                "message": "DMT34/🌿 ຕັດກິ່ງໄມ້ງ່າຍໆ ດ້ວຍມືດຽວ!",
                "attachments": {"ids": ["1433973065001019"], "target": {"id": "1433973065001019", "url": "https://www.facebook.com/reel/1433973065001019/"}},
            },
        ],
    }

    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=fake_cha_lor)),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send1,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_cha_lor", "type": "INBOX", "page_id": "p1", "updated_at": "2026-12-17T23:00:35", "customers": [{"id": "u_cha", "name": "Cha Lor"}]},
            sync_only=False,
        )
        assert mock_send1.await_count == 1
        assert "DMT34" in mock_send1.await_args.args[1]
        assert "V40" not in mock_send1.await_args.args[1]
        assert mock_send1.await_args.kwargs.get("content_urls") == ["https://example.com/dmt34.jpg"]

    sc1 = (await db_session.execute(select(StaffControl).where(StaffControl.pancake_conversation_id == "p1_cha_lor"))).scalar_one_or_none()
    assert sc1 is None or not sc1.staff_active

    # Case 2: Poll 1 có attachments=[] và activities=[]; Poll 2 Pancake mới bổ sung attachments V40 lên chính msg_id cũ -> tự backfill & gửi V40!
    _ai_last_sent.clear()
    poll1_empty = {
        "messages": [
            {
                "id": "m_tid_notice",
                "message": "Bạn đang phản hồi bình luận của người dùng về bài viết trên Trang của mình.",
                "original_message": "Bạn đang phản hồi bình luận của người dùng về bài viết trên Trang của mình.",
                "from": {"id": "p1", "name": "Royal Home"},
                "inserted_at": "2026-12-17T23:15:00.000000",
                "attachments": [],
            },
            {
                "id": "m_tid_botcake",
                "message": "<div>ສະບາຍດີ ตีด พมมะนี</div>",
                "original_message": "ສະບາຍດີ ตีด พมมะนี",
                "from": {"admin_id": "p1", "admin_name": "Botcake", "id": "p1", "name": "Royal Home"},
                "inserted_at": "2026-12-17T23:15:01.000000",
                "attachments": [],
            },
        ],
        "activities": [],
    }
    poll2_enriched = {
        "messages": [
            poll1_empty["messages"][0],
            {
                "id": "m_tid_botcake",
                "message": "<div>ສະບາຍດີ ตีด พมมะนี</div>",
                "original_message": "ສະບາຍດີ ตีด พมมะนี",
                "from": {"admin_id": "p1", "admin_name": "Botcake", "id": "p1", "name": "Royal Home"},
                "inserted_at": "2026-12-17T23:15:01.000000",
                "attachments": [
                    {
                        "comment": {"content": "ອັນເທົ່າໃດ", "from": "ตีด พมมะนี"},
                        "name": "V40 🔧 ເຄື່ອງມືມັດເຫຼັກກ້າອັດຕະໂນມັດ – ຕົວຊ່ວຍມືອາຊີບ",
                        "post_type": "video",
                        "type": "link",
                    }
                ],
            },
        ],
        "activities": [],
    }

    with (
        patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=poll1_empty)),
        patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send2,
    ):
        await worker._process_conversation(
            db_session,
            {"id": "p1_tid_backfill", "type": "INBOX", "page_id": "p1", "updated_at": "2026-12-17T23:15:01", "customers": [{"id": "u_tid", "name": "ตีด พมมะนี"}]},
            sync_only=False,
        )
        assert mock_send2.await_count == 0

        # Poll 2 Pancake trả thêm attachments trên chính m_tid_botcake
        with patch("app.workers.polling_worker.pancake_inbox.get_conversation_messages", new=AsyncMock(return_value=poll2_enriched)):
            await worker._process_conversation(
                db_session,
                {"id": "p1_tid_backfill", "type": "INBOX", "page_id": "p1", "updated_at": "2026-12-17T23:15:05", "customers": [{"id": "u_tid", "name": "ตีด พมมะนี"}]},
                sync_only=False,
            )
            assert mock_send2.await_count == 1
            assert "V40" in mock_send2.await_args.args[1]
            assert mock_send2.await_args.kwargs.get("content_urls") == ["https://example.com/v40.jpg"]


@pytest.mark.asyncio
async def test_get_conversations_passes_order_by_updated_at_for_returning_customers(monkeypatch):
    import httpx
    from app.services.pancake_inbox import pancake_inbox

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["params"] = dict(request.url.params)
        return httpx.Response(200, json={"success": True, "conversations": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(pancake_inbox, "_check_configured", lambda: None)
    monkeypatch.setattr(pancake_inbox, "_resolve_page", lambda **_kw: ("p1", "tok1"))
    monkeypatch.setattr(pancake_inbox, "_get_client", AsyncMock(return_value=client))

    try:
        res = await pancake_inbox.get_conversations(page=1)
        assert res["success"] is True
        assert captured["params"]["order_by"] == "updated_at"
        assert captured["params"]["page_number"] == "1"
        assert "since" in captured["params"]
        assert "until" in captured["params"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_long_conv_keeps_d134_product_no_random_dmt15_and_humanizes_reply(db_session):
    from datetime import datetime, timedelta
    from app.models.product import Product
    from app.services.ai_engine import AIEngine
    from app.services.conversation_service import ConversationService

    db_session.add_all([
        Product(
            code="D134",
            name="🔥🔥 ໂປຣໂມຊັນ T151 ສຸດຄຸ້ມ 💥",
            price=269000,
            description="ໂຄມໄຟພະລັງງານແສງຕາເວັນ 10W ກັນນ້ຳ IP67",
            is_active=True,
        ),
        Product(
            code="DMT15",
            name="ໂຄມໄຟເຕືອນໄພ LED 24V",
            price=135000,
            description="ໂຄມໄຟພະລັງງານສຳລັບລົດ ສົ່ງຟຣີ",
            is_active=True,
        ),
    ])
    await db_session.commit()

    base_t = datetime.utcnow() - timedelta(minutes=20)
    conv = Conversation(
        pancake_conversation_id="p1_cimkojlub_d134",
        page_id="p1",
        customer_name="Cimkojlub Suab",
        detected_language=Language.LAO,
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)

    # Message 1: Ad Card D134 ở đầu hội thoại, theo sau bởi 32 tin nhắn + echo trùng (giống ca Cimkojlub Suab 37 dòng)
    msgs = [
        Message(
            conversation_id=conv.id,
            sender=MessageSender.SYSTEM,
            content="[Quảng cáo/Đính kèm]: D134/ ໂຄມໄຟພະລັງງານແສງຕາເວັນ 10W",
            created_at=base_t,
        )
    ]
    for i in range(1, 17):
        t = base_t + timedelta(seconds=i * 15)
        msgs.append(Message(
            conversation_id=conv.id,
            sender=MessageSender.AI,
            content=f"ລຸ້ນ T151 ລາຄາ 269,000 ກີບ ຊື້ 1 ແຖມ 1 (ຮອບ {i})",
            created_at=t,
        ))
        # Echo từ Pancake
        msgs.append(Message(
            conversation_id=conv.id,
            sender=MessageSender.STAFF,
            content=f"ລຸ້ນ T151 ລາຄາ 269,000 ກີບ ຊື້ 1 ແຖມ 1 (ຮອບ {i})",
            created_at=t + timedelta(seconds=1),
        ))
    db_session.add_all(msgs)
    await db_session.commit()

    cs = ConversationService()
    eng = AIEngine()

    # 1. Sau >25 tin nhắn, _find_latest_post_product & resolve_conversation_product_code vẫn PHẢI tìm ra D134!
    matched_prod, _anchor_id = await cs._find_latest_post_product(db_session, conv.id)
    assert matched_prod is not None and matched_prod.code == "D134"
    assert await cs.resolve_conversation_product_code(db_session, conv.id) == "D134"

    # 2. _build_product_context với các từ chung chung ("แต่อยากได้อยู่ สินค้าพร้อมส่ง") TUYỆT ĐỐI KHÔNG được đổ nhầm DMT15 (135,000) vào!
    ctx_generic = await eng._build_product_context(db_session, "แต่อยากได้อยู่ ສິນຄ້າມີພ້ອມສົ່ງເດີເຈົ້າ ລາຄາ")
    assert "DMT15" not in ctx_generic
    assert "TUYỆT ĐỐI KHÔNG" in ctx_generic

    # 3. _build_conversation_history phải gộp/loại bỏ echo trùng giữa AI và STAFF
    hist = await eng._build_conversation_history(db_session, conv)
    asst_msgs = [h["content"] for h in hist if h["role"] == "assistant"]
    assert len(asst_msgs) == len(set(asst_msgs))

    # 4. _humanize_reply làm sạch Markdown **/*, bỏ mã [DMT15], bỏ "ສະບາຍດີທ່ານ..." khi đã nói chuyện giữa chừng, đổi từ Thái lai sang Lào
    humanized = eng._humanize_reply(
        "ສະບາຍດີທ່ານ Cimkojlub Suab!\n\n**[DMT15]** ລາຄາ *269,000 ກີບ* ເດີ້ຈ้า",
        has_history=True,
        customer_name="Cimkojlub Suab",
        lang=Language.LAO,
    )
    assert "ສະບາຍດີທ່ານ" not in humanized
    assert "**" not in humanized and "*" not in humanized
    assert "[DMT15]" not in humanized
    assert "จ้า" not in humanized
    assert "269,000 ກີບ" in humanized
