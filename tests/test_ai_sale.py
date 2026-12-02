"""
Test Suite - Giai đoạn 7
Kiểm thử toàn bộ các tình huống quan trọng của AI Sale
"""
import asyncio
import json
import pytest
import pytest_asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.pool import StaticPool

# Setup test database
TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

@pytest_asyncio.fixture(scope="function")
async def db_session():
    """Tạo database in-memory cho mỗi test"""
    engine = create_async_engine(
        TEST_DATABASE_URL,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    
    # Import models
    from app.database import Base
    import app.models  # noqa: trigger model registration
    
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    
    async with session_factory() as session:
        yield session
    
    await engine.dispose()


@pytest_asyncio.fixture
async def sample_conversation(db_session):
    """Tạo conversation mẫu"""
    from app.models.conversation import Conversation, ConversationStatus, Language
    conv = Conversation(
        pancake_conversation_id="TEST_CONV_001",
        page_id="TEST_PAGE_001",
        customer_fb_id="FB_001",
        customer_name="Nguyễn Văn Test",
        status=ConversationStatus.AI_ACTIVE,
        ai_enabled=True,
        detected_language=Language.VIETNAMESE,
    )
    db_session.add(conv)
    await db_session.commit()
    await db_session.refresh(conv)
    return conv


@pytest_asyncio.fixture
async def sample_product(db_session):
    """Tạo sản phẩm mẫu"""
    from app.models.product import Product, ProductVariant
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    product = Product(
        name="Áo thun cotton unisex",
        price=150000,
        description="Áo thun cotton 100% thoáng mát",
        shipping_fee=30000,
        warranty_policy="Bảo hành 30 ngày",
        return_policy="Đổi trả 7 ngày",
        is_active=True,
    )
    db_session.add(product)
    await db_session.flush()

    for color in ["Đen", "Trắng", "Xanh navy"]:
        for size in ["S", "M", "L", "XL"]:
            v = ProductVariant(product_id=product.id, color=color, size=size, price=150000)
            db_session.add(v)

    await db_session.commit()

    # Eager load variants để dùng được trong async context
    stmt = select(Product).where(Product.id == product.id).options(selectinload(Product.variants))
    result = await db_session.execute(stmt)
    return result.scalar_one()


# ══════════════════════════════════════════════════════════════════════════════
# TEST 1: Khách hỏi giá
# ══════════════════════════════════════════════════════════════════════════════
class TestPriceInquiry:
    def test_detect_price_question_vi(self):
        """Test nhận diện câu hỏi giá tiếng Việt - không phải order intent"""
        import importlib
        import app.services.ai_engine as ae_module
        importlib.reload(ae_module)
        engine = ae_module.AIEngine()
        # Chỉ hỏi giá thuần túy - không chứa từ mua/đặt/chốt
        price_queries = ["bao nhiêu tiền vậy", "giá như thế nào", "cost bao nhiêu"]
        for q in price_queries:
            assert not engine.check_order_intent(q, "vi"), f"'{q}' không nên là order intent"

    def test_detect_language_vietnamese(self):
        """Test nhận diện tiếng Việt"""
        from app.services.ai_engine import ai_engine, Language
        vi_texts = ["giá bao nhiêu", "áo này có màu gì", "size M còn không ạ"]
        for text in vi_texts:
            lang = ai_engine.detect_language(text)
            assert lang == Language.VIETNAMESE, f"'{text}' phải là tiếng Việt"

    @pytest.mark.asyncio
    async def test_product_knowledge_text(self, db_session, sample_product):
        """Test sản phẩm xuất ra text đúng format"""
        # Reload với eager load
        from app.models.product import Product
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        stmt = select(Product).where(Product.id == sample_product.id).options(selectinload(Product.variants))
        result = await db_session.execute(stmt)
        p = result.scalar_one()
        text = p.to_knowledge_text()
        assert "Áo thun cotton unisex" in text
        assert "150" in text  # Giá
        assert "Đen" in text or "Trắng" in text


# ══════════════════════════════════════════════════════════════════════════════
# TEST 2: Khách hỏi màu
# ══════════════════════════════════════════════════════════════════════════════
class TestColorInquiry:
    @pytest.mark.asyncio
    async def test_product_has_colors(self, db_session, sample_product):
        """Test sản phẩm có thông tin màu sắc"""
        from app.models.product import ProductVariant
        from sqlalchemy import select
        stmt = select(ProductVariant).where(ProductVariant.product_id == sample_product.id)
        result = await db_session.execute(stmt)
        variants = result.scalars().all()
        colors = [v.color for v in variants if v.color]
        assert "Đen" in colors
        assert "Trắng" in colors
        assert "Xanh navy" in colors

    @pytest.mark.asyncio
    async def test_product_service_search(self, db_session, sample_product):
        """Test tìm kiếm sản phẩm"""
        from app.services.product_service import ProductService
        ps = ProductService()
        # Dùng get_all_products vì sample_product đã được tạo trong cùng session
        products = await ps.get_all_products(db_session)
        assert len(products) > 0
        assert any(p.name == "Áo thun cotton unisex" for p in products)


# ══════════════════════════════════════════════════════════════════════════════
# TEST 3: Khách hỏi size
# ══════════════════════════════════════════════════════════════════════════════
class TestSizeInquiry:
    @pytest.mark.asyncio
    async def test_product_has_sizes(self, db_session, sample_product):
        """Test sản phẩm có thông tin kích thước"""
        from app.models.product import ProductVariant
        from sqlalchemy import select
        stmt = select(ProductVariant).where(ProductVariant.product_id == sample_product.id)
        result = await db_session.execute(stmt)
        variants = result.scalars().all()
        sizes = [v.size for v in variants if v.size]
        assert "S" in sizes
        assert "M" in sizes
        assert "L" in sizes
        assert "XL" in sizes


# ══════════════════════════════════════════════════════════════════════════════
# TEST 4: Khách mặc cả (không được giảm giá tự động)
# ══════════════════════════════════════════════════════════════════════════════
class TestBargaining:
    def test_bargain_not_order_intent(self):
        """Mặc cả không phải order intent"""
        from app.services.ai_engine import ai_engine
        bargain_texts = ["giảm giá đi", "rẻ hơn được không", "còn bớt không"]
        for t in bargain_texts:
            # Không phải order intent, không phải escalate
            assert not ai_engine.check_order_intent(t, "vi")
            assert not ai_engine.check_escalate_trigger(t)

    def test_system_prompt_no_discount_instruction(self):
        """System prompt phải có hướng dẫn không tự giảm giá"""
        from app.services.ai_engine import SYSTEM_PROMPT_VI
        assert "KHÔNG tự ý giảm giá" in SYSTEM_PROMPT_VI or "giảm giá" in SYSTEM_PROMPT_VI


# ══════════════════════════════════════════════════════════════════════════════
# TEST 5: Khách đặt nhiều sản phẩm
# ══════════════════════════════════════════════════════════════════════════════
class TestMultipleProducts:
    @pytest.mark.asyncio
    async def test_order_multiple_items(self, db_session, sample_conversation):
        """Test tạo đơn với nhiều sản phẩm"""
        from app.models.order import Order, OrderStatus
        import json
        
        items = [
            {"product_name": "Áo thun", "color": "Đen", "size": "M", "quantity": 2, "price": 150000},
            {"product_name": "Áo thun", "color": "Trắng", "size": "L", "quantity": 1, "price": 150000},
        ]
        order = Order(
            conversation_id=sample_conversation.id,
            customer_name="Test Customer",
            customer_phone="0901234567",
            customer_address="123 Đường Test, HCM",
            items_json=json.dumps(items, ensure_ascii=False),
            total_amount=450000,
            shipping_fee=30000,
            status=OrderStatus.PENDING_STAFF,
        )
        db_session.add(order)
        await db_session.commit()
        
        loaded_items = json.loads(order.items_json)
        assert len(loaded_items) == 2
        assert loaded_items[0]["quantity"] == 2


# ══════════════════════════════════════════════════════════════════════════════
# TEST 6: Khách nói tiếng Lào
# ══════════════════════════════════════════════════════════════════════════════
class TestLaoLanguage:
    def test_detect_lao_unicode(self):
        """Test nhận diện tiếng Lào Unicode"""
        from app.services.ai_engine import ai_engine, Language
        lao_texts = [
            "ສະບາຍດີ",        # Sabaidee
            "ລາຄາ ເທົ່າໃດ",   # Giá bao nhiêu
            "ມີສີ ຫຍັງ ແດ່",  # Có màu gì
        ]
        for text in lao_texts:
            lang = ai_engine.detect_language(text)
            assert lang == Language.LAO, f"'{text}' phải là tiếng Lào"

    def test_detect_lao_romanized(self):
        """Test nhận diện tiếng Lào romanized"""
        from app.services.ai_engine import ai_engine, Language
        lao_romanized = ["sabaidee", "khob chai", "ao leuy", "khoy ao si"]
        for text in lao_romanized:
            lang = ai_engine.detect_language(text)
            assert lang == Language.LAO, f"'{text}' phải nhận diện là tiếng Lào"

    def test_lao_order_intent(self):
        """Test nhận diện ý định mua hàng tiếng Lào"""
        from app.services.ai_engine import ai_engine
        lao_buy_texts = ["ao leuy", "khoy si ao", "confirmed"]
        for text in lao_buy_texts:
            assert ai_engine.check_order_intent(text, "lo"), f"'{text}' phải là order intent"

    def test_lao_escalate_message(self):
        """Test tin nhắn escalate tiếng Lào"""
        from app.services.ai_engine import ai_engine, Language
        msg = ai_engine._escalate_message(Language.LAO)
        assert len(msg) > 20  # Có nội dung


# ══════════════════════════════════════════════════════════════════════════════
# TEST 7: Khách gửi thiếu thông tin
# ══════════════════════════════════════════════════════════════════════════════
class TestIncompleteInfo:
    @pytest.mark.asyncio
    async def test_missing_phone_in_order(self, db_session, sample_conversation):
        """Test đơn hàng thiếu SĐT"""
        from app.models.order import Order, OrderStatus
        order = Order(
            conversation_id=sample_conversation.id,
            customer_name="Test",
            customer_phone=None,  # Thiếu SĐT
            customer_address="123 Test",
            items_json="[]",
            total_amount=150000,
            status=OrderStatus.PENDING_STAFF,
        )
        db_session.add(order)
        await db_session.commit()
        assert order.customer_phone is None


# ══════════════════════════════════════════════════════════════════════════════
# TEST 8: Nhân viên đang chat - AI không được gửi
# ══════════════════════════════════════════════════════════════════════════════
class TestStaffControl:
    @pytest.mark.asyncio
    async def test_ai_blocked_when_staff_active(self, db_session, sample_conversation):
        """AI không được gửi khi nhân viên đang hoạt động"""
        from app.services.staff_control import StaffControlService
        from app.models.staff import StaffControl
        
        # Ghi nhận nhân viên vừa gửi tin
        staff_ctrl = StaffControl(
            pancake_conversation_id="TEST_CONV_001",
            staff_active=True,
            last_staff_action_at=datetime.utcnow(),  # Vừa mới gửi
        )
        db_session.add(staff_ctrl)
        await db_session.commit()
        
        scs = StaffControlService()
        can_send, reason = await scs.can_ai_send(db_session, "TEST_CONV_001")
        
        assert not can_send, "AI phải bị chặn khi nhân viên đang hoạt động"
        assert "nhân viên" in reason.lower() or "staff" in reason.lower()

    @pytest.mark.asyncio
    async def test_ai_allowed_after_timeout(self, db_session, sample_conversation):
        """AI được gửi sau khi nhân viên hết timeout"""
        from app.services.staff_control import StaffControlService
        from app.models.staff import StaffControl
        
        # Nhân viên gửi tin cách đây 200s (vượt timeout 120s)
        old_time = datetime.utcnow() - timedelta(seconds=200)
        staff_ctrl = StaffControl(
            pancake_conversation_id="TEST_CONV_001",
            staff_active=True,
            last_staff_action_at=old_time,
            ai_manually_disabled=False,
        )
        db_session.add(staff_ctrl)
        await db_session.commit()
        
        scs = StaffControlService()
        can_send, reason = await scs.can_ai_send(db_session, "TEST_CONV_001")
        # Sau timeout, AI được tiếp quản
        assert can_send, f"AI phải được phép sau timeout. Reason: {reason}"

    @pytest.mark.asyncio
    async def test_ai_blocked_manual_disable(self, db_session, sample_conversation):
        """AI không tự bật khi bị tắt thủ công"""
        from app.services.staff_control import StaffControlService
        from app.models.staff import StaffControl
        
        staff_ctrl = StaffControl(
            pancake_conversation_id="TEST_CONV_001",
            ai_manually_disabled=True,  # Nhân viên tắt thủ công
            staff_active=False,
        )
        db_session.add(staff_ctrl)
        await db_session.commit()
        
        scs = StaffControlService()
        can_send, reason = await scs.can_ai_send(db_session, "TEST_CONV_001")
        assert not can_send, "AI không được tự bật khi đã bị tắt thủ công"

    @pytest.mark.asyncio
    async def test_record_staff_message(self, db_session, sample_conversation):
        """Test ghi nhận tin nhắn nhân viên"""
        from app.services.staff_control import StaffControlService
        from app.models.staff import StaffControl
        from sqlalchemy import select
        
        scs = StaffControlService()
        await scs.record_staff_message(db_session, "TEST_CONV_001", "Nhân viên A")
        
        stmt = select(StaffControl).where(StaffControl.pancake_conversation_id == "TEST_CONV_001")
        result = await db_session.execute(stmt)
        sc = result.scalar_one_or_none()
        
        assert sc is not None
        assert sc.staff_active is True
        assert sc.staff_name == "Nhân viên A"


# ══════════════════════════════════════════════════════════════════════════════
# TEST 9: Nhân viên tiếp quản giữa lúc AI đang xử lý
# ══════════════════════════════════════════════════════════════════════════════
class TestStaffTakeover:
    @pytest.mark.asyncio
    async def test_disable_ai_manual(self, db_session, sample_conversation):
        """Test nhân viên tắt AI thủ công"""
        from app.services.staff_control import StaffControlService
        from app.models.conversation import ConversationStatus
        from sqlalchemy import select
        
        scs = StaffControlService()
        await scs.disable_ai_manual(db_session, "TEST_CONV_001", "Nhân viên B")
        
        # Reload conversation
        from app.models.conversation import Conversation
        stmt = select(Conversation).where(Conversation.pancake_conversation_id == "TEST_CONV_001")
        result = await db_session.execute(stmt)
        conv = result.scalar_one_or_none()
        
        assert conv.ai_enabled is False
        assert conv.status == ConversationStatus.AI_DISABLED

    @pytest.mark.asyncio
    async def test_enable_ai_after_staff(self, db_session, sample_conversation):
        """Test bật lại AI sau khi nhân viên xử lý xong"""
        from app.services.staff_control import StaffControlService
        
        scs = StaffControlService()
        # Tắt trước
        await scs.disable_ai_manual(db_session, "TEST_CONV_001")
        # Bật lại
        await scs.enable_ai_manual(db_session, "TEST_CONV_001")
        
        can_send, _ = await scs.can_ai_send(db_session, "TEST_CONV_001")
        assert can_send


# ══════════════════════════════════════════════════════════════════════════════
# TEST 10: Khách yêu cầu gặp nhân viên
# ══════════════════════════════════════════════════════════════════════════════
class TestEscalateToStaff:
    def test_detect_escalate_keywords(self):
        """Test phát hiện từ khóa cần chuyển nhân viên"""
        from app.services.ai_engine import ai_engine
        escalate_texts = [
            "tôi muốn gặp nhân viên",
            "cho tôi khiếu nại",
            "hàng lỗi quá",
            "tôi muốn hủy đơn",
            "muốn trả hàng",
        ]
        for text in escalate_texts:
            assert ai_engine.check_escalate_trigger(text), f"'{text}' phải trigger escalate"

    @pytest.mark.asyncio
    async def test_escalate_conversation(self, db_session, sample_conversation):
        """Test chuyển conversation sang nhân viên"""
        from app.services.staff_control import StaffControlService
        from app.models.conversation import Conversation, ConversationStatus
        from sqlalchemy import select
        
        scs = StaffControlService()
        await scs.escalate_to_staff(db_session, "TEST_CONV_001", "Khách yêu cầu")
        
        stmt = select(Conversation).where(Conversation.pancake_conversation_id == "TEST_CONV_001")
        result = await db_session.execute(stmt)
        conv = result.scalar_one_or_none()
        
        assert conv.status == ConversationStatus.ESCALATED
        assert conv.ai_enabled is False


# ══════════════════════════════════════════════════════════════════════════════
# TEST 11: Telegram gửi lỗi
# ══════════════════════════════════════════════════════════════════════════════
class TestTelegramError:
    @pytest.mark.asyncio
    async def test_telegram_not_configured(self):
        """Test khi Telegram chưa cấu hình"""
        from app.services.telegram_service import TelegramService
        with patch('app.services.telegram_service.settings') as mock_settings:
            mock_settings.is_telegram_configured = False
            mock_settings.TELEGRAM_BOT_TOKEN = ""
            mock_settings.TELEGRAM_STAFF_CHAT_ID = ""
            ts = TelegramService()
            try:
                ts._check_configured()
                assert False, "Phải raise ValueError"
            except ValueError as e:
                assert "Chưa cấu hình" in str(e)

    def test_telegram_format_order_notification(self):
        """Test format thông báo đơn hàng Telegram"""
        from app.services.telegram_service import TelegramService
        ts = TelegramService()
        msg = ts.format_order_notification(
            conversation_id="CONV_001",
            page_id="PAGE_001",
            customer_name="Nguyễn Văn A",
            customer_fb_id="FB_001",
            customer_phone="0901234567",
            customer_address="123 Đường Test",
            items=[{"product_name": "Áo thun", "color": "Đen", "size": "M", "quantity": 1, "price": 150000}],
            total_amount=150000,
            shipping_fee=30000,
            language="vi",
        )
        assert "KHÁCH HÀNG ĐÃ CHỐT" in msg
        assert "Nguyễn Văn A" in msg
        assert "0901234567" in msg
        assert "150.000" in msg or "150,000" in msg
        assert "CHỜ NHÂN VIÊN LÊN ĐƠN" in msg


# ══════════════════════════════════════════════════════════════════════════════
# TEST 12: Webhook gửi trùng
# ══════════════════════════════════════════════════════════════════════════════
class TestDuplicateWebhook:
    @pytest.mark.asyncio
    async def test_duplicate_message_id_ignored(self, db_session, sample_conversation):
        """Test tin nhắn trùng ID bị bỏ qua"""
        from app.services.conversation_service import ConversationService
        from app.models.conversation import MessageSender
        from sqlalchemy import select
        from app.models.conversation import Message
        
        cs = ConversationService()
        
        # Lưu tin đầu tiên
        msg1 = await cs.save_message(
            db_session, sample_conversation, MessageSender.CUSTOMER,
            "Xin chào", pancake_message_id="MSG_001"
        )
        await db_session.commit()
        
        # Lưu tin trùng (cùng ID)
        msg2 = await cs.save_message(
            db_session, sample_conversation, MessageSender.CUSTOMER,
            "Xin chào (duplicate)", pancake_message_id="MSG_001"
        )
        await db_session.commit()
        
        # Phải trả về cùng message
        assert msg1.id == msg2.id
        
        # Chỉ có 1 tin trong DB với ID đó
        stmt = select(Message).where(Message.pancake_message_id == "MSG_001")
        result = await db_session.execute(stmt)
        msgs = result.scalars().all()
        assert len(msgs) == 1


# ══════════════════════════════════════════════════════════════════════════════
# TEST 13: AI chốt khách nhưng không tạo đơn tự động trên Pancake
# ══════════════════════════════════════════════════════════════════════════════
class TestNoAutoOrder:
    def test_pancake_pos_service_has_no_create_order(self):
        """PancakePOS service không có phương thức tạo đơn"""
        from app.services.pancake_pos import PancakePOSService
        pos = PancakePOSService()
        # Hệ thống không có method create_order
        assert not hasattr(pos, 'create_order'), "KHÔNG được có method create_order"
        assert not hasattr(pos, 'submit_order'), "KHÔNG được có method submit_order"

    def test_order_status_pending_staff(self):
        """Đơn hàng AI tạo phải ở trạng thái PENDING_STAFF"""
        from app.models.order import OrderStatus
        # Trạng thái mặc định phải là chờ nhân viên
        assert OrderStatus.PENDING_STAFF == "pending_staff"

    @pytest.mark.asyncio
    async def test_order_saved_pending_staff(self, db_session, sample_conversation):
        """Đơn hàng được lưu với trạng thái PENDING_STAFF"""
        from app.models.order import Order, OrderStatus
        
        order = Order(
            conversation_id=sample_conversation.id,
            customer_name="Test",
            status=OrderStatus.PENDING_STAFF,
            items_json="[]",
            total_amount=0,
        )
        db_session.add(order)
        await db_session.commit()
        
        assert order.status == OrderStatus.PENDING_STAFF


# ══════════════════════════════════════════════════════════════════════════════
# TEST 14: AI Engine - Language detection
# ══════════════════════════════════════════════════════════════════════════════
class TestAIEngineLanguage:
    def test_not_configured_raises(self):
        """Test lỗi khi OpenAI chưa cấu hình"""
        from app.services.ai_engine import AIEngine
        with patch('app.services.ai_engine.settings') as mock_settings:
            mock_settings.is_openai_configured = False
            mock_settings.OPENAI_API_KEY = ""
            engine = AIEngine()
            engine._client = None
            with pytest.raises(ValueError, match="OPENAI_API_KEY"):
                engine._get_client()

    def test_vi_not_lao(self):
        """Tiếng Việt không bị nhầm thành Lào"""
        from app.services.ai_engine import ai_engine, Language
        vi_texts = [
            "Cho tôi hỏi về giá sản phẩm",
            "Áo này có màu đen không ạ",
            "Size M còn hàng không?",
        ]
        for text in vi_texts:
            lang = ai_engine.detect_language(text)
            assert lang == Language.VIETNAMESE, f"'{text}' phải là tiếng Việt, không phải {lang}"


# ══════════════════════════════════════════════════════════════════════════════
# TEST 15: Conversation Service - Stats
# ══════════════════════════════════════════════════════════════════════════════
class TestConversationStats:
    @pytest.mark.asyncio
    async def test_get_stats_empty(self, db_session):
        """Test stats khi chưa có data"""
        from app.services.conversation_service import ConversationService
        cs = ConversationService()
        stats = await cs.get_stats(db_session)
        
        assert "total_conversations" in stats
        assert "ai_active" in stats
        assert "closed_orders" in stats
        assert "conversion_rate" in stats
        assert stats["total_conversations"] == 0

    @pytest.mark.asyncio
    async def test_get_or_create_conversation(self, db_session):
        """Test tạo conversation mới"""
        from app.services.conversation_service import ConversationService
        cs = ConversationService()
        
        conv = await cs.get_or_create_conversation(
            db_session,
            pancake_conversation_id="NEW_CONV_001",
            page_id="PAGE_001",
            customer_name="Khách mới",
        )
        await db_session.commit()
        
        assert conv.pancake_conversation_id == "NEW_CONV_001"
        assert conv.customer_name == "Khách mới"
        
        # Gọi lại - phải trả về cùng conversation
        conv2 = await cs.get_or_create_conversation(
            db_session,
            pancake_conversation_id="NEW_CONV_001",
            page_id="PAGE_001",
        )
        assert conv2.id == conv.id


# ══════════════════════════════════════════════════════════════════════════════
# TEST 16: Product Import CSV
# ══════════════════════════════════════════════════════════════════════════════
class TestProductImport:
    @pytest.mark.asyncio
    async def test_import_valid_csv(self, db_session):
        """Test import CSV hợp lệ"""
        from app.services.product_service import ProductService
        ps = ProductService()
        
        csv_content = """name,price,description,color,size,shipping_fee,warranty,return_policy
Áo thun test,100000,Mô tả test,Đen,M,20000,30 ngày,7 ngày
Quần jeans test,250000,Quần đẹp,Xanh,32,30000,60 ngày,14 ngày"""
        
        result = await ps.import_from_csv(db_session, csv_content)
        assert result["created"] == 2
        assert len(result["errors"]) == 0

    @pytest.mark.asyncio
    async def test_import_csv_missing_name(self, db_session):
        """Test import CSV thiếu tên"""
        from app.services.product_service import ProductService
        ps = ProductService()
        
        csv_content = """name,price
,100000"""
        
        result = await ps.import_from_csv(db_session, csv_content)
        assert result["created"] == 0
        assert len(result["errors"]) > 0
        assert "Thiếu tên" in result["errors"][0]


# ══════════════════════════════════════════════════════════════════════════════
# TEST 17: Nhận diện mã sản phẩm (/V150, V150/, DMT65/) & tin tự động
# ══════════════════════════════════════════════════════════════════════════════
class TestProductCodeMatching:
    def test_extract_code_from_ad_attachment(self):
        from app.services.product_service import ProductService
        ps = ProductService()
        assert ps.extract_product_code("ສິນຄ້າຊິ້ນນີ້ລາຄາເທົ່າໃດ?", "V150/ ໝອນຮອງຄໍເພື່ອສຸຂະພາບ") == "V150"
        assert ps.extract_product_code("ຂໍລາຄາແດ່", "DMT65/🔥 ຊື້ 1 ແຖມ 1") == "DMT65"
        assert ps.extract_product_code("/v150", "") == "V150"

    @pytest.mark.asyncio
    async def test_get_product_by_code_and_auto_reply(self, db_session):
        from app.services.product_service import ProductService
        ps = ProductService()
        await ps.create_product(db_session, {
            "code": "V150",
            "name": "Gối tựa cổ V150",
            "price": 150000,
            "auto_reply_template": "Chào bạn, gối tựa cổ V150 giá 150.000đ ạ!",
        })
        found = await ps.get_product_by_code(db_session, "/v150")
        assert found is not None
        assert found.code == "V150"
        assert "150.000đ" in found.auto_reply_template

    def test_has_phone_and_address_lao(self):
        from app.services.ai_engine import ai_engine
        assert ai_engine.has_phone_and_address(["020 55551234 ບ້ານດົງໂດກ ເມືອງໄຊທານີ"]) is True
        assert ai_engine.has_phone_and_address(["ຊື້2ແຖມ2ບໍ່ຊື້ແດ່2ກ່ອງສົ່ງຮຸ່ງອາລຸນທ່າມ່ວງເມືອງຫາດຊາຍຟອງ 22211496"]) is True
        assert ai_engine.has_phone_and_address(["02055551234"]) is False
        assert ai_engine.has_phone_and_address(["ບ້ານດົງໂດກ ນະຄອນຫຼວງວຽງຈັນ"]) is False

    def test_lao_prompt_includes_cod_and_shipping_policy(self):
        from app.services.ai_engine import SYSTEM_PROMPT_LAO
        assert "ມີເກັບປາຍທາງ ແລະ ຟຮີຄ່າສົ່ງເຈົ້າ ( ບໍລິສັດ ຢູນິເທວ, ອານຸສິດ ແລະ ຮຸ່ງອາລຸນ )" in SYSTEM_PROMPT_LAO
        assert "ໂດຍ ໃຫ້ນ້ອງຂໍເບີໂທຂອງລູກຄ້າ ບ້ານ ເມືອງ ແຂວງ ແດ່ເດີເຈົ້າ💛" in SYSTEM_PROMPT_LAO

    def test_has_address_without_phone(self):
        from app.services.ai_engine import ai_engine
        # Địa chỉ Thái/Lào không có SĐT (mã bưu điện 5 số 43000 không phải SĐT)
        assert ai_engine.has_address_without_phone([
            "ขาวทอง อึนทะวง, ขนส่งลุงทอม, บ้านใหม่โพนสูง, 712ซอยพรมดำรีย์ต.ในเมือง.อเมืองหนองคาย.หนองคาย, ลาว 43000"
        ]) is True
        assert ai_engine.has_address_without_phone(["ບ້ານດົງໂດກ ເມືອງໄຊທານີ ນະຄອນຫຼວງວຽງຈັນ"]) is True
        # Đã có SĐT thì không vào nhánh thiếu SĐT
        assert ai_engine.has_address_without_phone(["ບ້ານດົງໂດກ ເມືອງໄຊທານີ 02055551234"]) is False
        # Câu hỏi về giao hàng / điểm đến không bị nhầm là địa chỉ
        assert ai_engine.has_address_without_phone(["ສົ່ງໄປປາກເຊບໍ່?"]) is False
        assert ai_engine.has_address_without_phone(["ມີເກັບປາຍທາງບໍ່"]) is False

    @pytest.mark.asyncio
    async def test_send_message_photos_before_text(self):
        from unittest.mock import AsyncMock, MagicMock
        from app.services.pancake_inbox import PancakeInboxService

        svc = PancakeInboxService()
        svc._check_configured = MagicMock()
        svc.upload_image_url = AsyncMock(return_value="cid_123")

        sent_payloads = []
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json = MagicMock(return_value={"success": True})

        mock_client = MagicMock()
        async def fake_post(url, params=None, json=None):
            sent_payloads.append(json)
            return mock_resp
        mock_client.post = fake_post
        svc._get_client = AsyncMock(return_value=mock_client)

        await svc.send_message(
            "conv_1",
            "✅ ມີບໍລິການຈ່າຍປາຍທາງ ແລະ ຟີຄ່າສົ່ງເຈົ້າ",
            content_urls=["https://example.com/img.jpg"],
        )

        assert len(sent_payloads) == 2
        assert "content_ids" in sent_payloads[0]
        assert "message" in sent_payloads[1]

    @pytest.mark.asyncio
    async def test_daily_followup_settings_and_send(self, db_session):
        from datetime import datetime, timedelta
        from unittest.mock import AsyncMock, patch
        from app.models.conversation import Conversation, ConversationStatus, Message, MessageSender
        from app.services.followup_service import FollowupService

        svc = FollowupService()
        cfg = await svc.get_settings(db_session)
        assert cfg["enabled"] is False
        assert cfg["delay_minutes"] == 60

        saved = await svc.save_settings(
            db_session,
            enabled=True,
            delay_minutes=30,
            message="ສະບາຍດີ {name} ຍັງສົນໃຈຢູ່ບໍ່ເຈົ້າ?",
        )
        assert saved["enabled"] is True
        assert saved["delay_minutes"] == 30

        now_utc = datetime.utcnow()
        eligible = Conversation(
            pancake_conversation_id="FU_ELIGIBLE",
            page_id="P1",
            customer_name="Somchai",
            status=ConversationStatus.AI_ACTIVE,
            ai_enabled=True,
            last_customer_message_at=now_utc - timedelta(minutes=40),
            last_ai_message_at=now_utc - timedelta(minutes=35),
        )
        closed = Conversation(
            pancake_conversation_id="FU_CLOSED",
            page_id="P1",
            customer_name="Done",
            status=ConversationStatus.CLOSED_ORDER,
            ai_enabled=True,
            order_notified=True,
            last_customer_message_at=now_utc - timedelta(minutes=40),
        )
        has_phone_field = Conversation(
            pancake_conversation_id="FU_HAS_PHONE",
            page_id="P1",
            customer_name="PhoneField",
            customer_phone="02055551234",
            status=ConversationStatus.AI_ACTIVE,
            ai_enabled=True,
            last_customer_message_at=now_utc - timedelta(minutes=40),
            last_ai_message_at=now_utc - timedelta(minutes=35),
        )
        has_phone_msg = Conversation(
            pancake_conversation_id="FU_HAS_PHONE_MSG",
            page_id="P1",
            customer_name="PhoneMsg",
            status=ConversationStatus.AI_ACTIVE,
            ai_enabled=True,
            last_customer_message_at=now_utc - timedelta(minutes=40),
            last_ai_message_at=now_utc - timedelta(minutes=35),
        )
        db_session.add_all([eligible, closed, has_phone_field, has_phone_msg])
        await db_session.flush()
        db_session.add(Message(
            conversation_id=has_phone_msg.id,
            sender=MessageSender.CUSTOMER,
            content="ເບີໂທ 020 99887766",
            processed=True,
        ))
        await db_session.commit()

        with patch("app.services.followup_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send:
            sent = await svc.run_daily_followup(db_session)
            assert sent == 1
            mock_send.assert_awaited_once_with("FU_ELIGIBLE", "ສະບາຍດີ Somchai ຍັງສົນໃຈຢູ່ບໍ່ເຈົ້າ?")

            # Chạy lại lần 2 trong ngày không được gửi trùng
            sent_again = await svc.run_daily_followup(db_session)
            assert sent_again == 0

    @pytest.mark.asyncio
    async def test_unreplied_45s_timeout_without_phone_including_escalated(self, db_session):
        from datetime import datetime, timedelta
        from unittest.mock import AsyncMock, patch
        from app.models.conversation import Conversation, ConversationStatus, Message, MessageSender
        from app.services.staff_control import StaffControlService, settings
        from app.workers.polling_worker import PollingWorker

        now = datetime.utcnow()
        scs = StaffControlService()
        over_timeout = timedelta(seconds=settings.STAFF_TAKEOVER_TIMEOUT + 5)

        # Hội thoại từng ESCALATED nhưng khách nhắn tin mới không có SĐT quá timeout
        conv_esc = Conversation(
            pancake_conversation_id="ESC_45S",
            page_id="P1",
            customer_name="KhachEsc",
            status=ConversationStatus.ESCALATED,
            ai_enabled=True,
            last_customer_message_at=now - over_timeout,
        )
        # Hội thoại khách nhắn tin CÓ SĐT -> không tự động nhắn lại
        conv_phone = Conversation(
            pancake_conversation_id="PHONE_45S",
            page_id="P1",
            customer_name="KhachPhone",
            status=ConversationStatus.AI_ACTIVE,
            ai_enabled=True,
            last_customer_message_at=now - over_timeout,
        )
        db_session.add_all([conv_esc, conv_phone])
        await db_session.flush()

        msg_esc = Message(
            conversation_id=conv_esc.id,
            sender=MessageSender.CUSTOMER,
            content="ສິນຄ້າລາຄາເທົ່າໃດ?",
            processed=False,
            created_at=now - over_timeout,
        )
        msg_phone = Message(
            conversation_id=conv_phone.id,
            sender=MessageSender.CUSTOMER,
            content="020 55551234",
            processed=False,
            created_at=now - over_timeout,
        )
        db_session.add_all([msg_esc, msg_phone])
        await db_session.commit()

        allowed, reason = await scs.can_ai_send(db_session, "ESC_45S")
        assert allowed is True, reason

        worker = PollingWorker()
        worker._started_at = now - timedelta(minutes=5)
        with patch("app.workers.polling_worker.conversation_service.reply_to_pending_message", new=AsyncMock()) as mock_reply:
            await worker._check_unreplied_conversations(db_session)
            mock_reply.assert_awaited_once()
            called_conv = mock_reply.await_args.args[1]
            assert called_conv.pancake_conversation_id == "ESC_45S"

    @pytest.mark.asyncio
    async def test_poll_once_sorts_by_updated_at_before_slice(self):
        from unittest.mock import AsyncMock, patch
        from app.workers.polling_worker import PollingWorker

        # Giả lập 40 hội thoại chưa sắp xếp, hội thoại mới nhất nằm ở cuối (index 39)
        fake_convs = [
            {"id": f"OLD_{i}", "updated_at": f"2026-11-30T01:00:{i:02d}.000000"}
            for i in range(39)
        ]
        fake_convs.append({"id": "NEWEST_AT_END", "updated_at": "2026-11-30T09:04:23.000000"})

        seen_ids = []
        worker = PollingWorker()
        worker._initial_sync_done = True

        async def fake_process(db, conv_data, sync_only=False):
            seen_ids.append(conv_data["id"])

        with (
            patch("app.workers.polling_worker.settings.PANCAKE_PAGE_ACCESS_TOKEN", "tok"),
            patch("app.workers.polling_worker.settings.PANCAKE_PAGE_ID", "pid"),
            patch("app.workers.polling_worker.pancake_inbox.get_conversations", new=AsyncMock(return_value={"conversations": fake_convs})),
            patch.object(worker, "_process_conversation", side_effect=fake_process),
            patch.object(worker, "_check_unreplied_conversations", new=AsyncMock()),
            patch("app.services.followup_service.followup_service.run_daily_followup", new=AsyncMock(return_value=0)),
        ):
            await worker._poll_once()

        assert seen_ids[0] == "NEWEST_AT_END"
        assert len(seen_ids) == 30

    @pytest.mark.asyncio
    async def test_skip_auto_reply_template_when_staff_already_sent_quick_reply(self, db_session):
        from unittest.mock import AsyncMock, patch
        from app.models.conversation import Conversation, ConversationStatus, Language, Message, MessageSender
        from app.services.conversation_service import ConversationService
        from app.services.product_service import ProductService

        ps = ProductService()
        await ps.create_product(db_session, {
            "code": "DMT33",
            "name": "Bộ cờ lê DMT33",
            "price": 299000,
            "auto_reply_template": '[{"text": "Mẫu tự động DMT33", "photos": ["https://example.com/1.jpg"]}]',
        })

        conv = Conversation(
            pancake_conversation_id="STAFF_QR_CONV",
            page_id="P1",
            customer_name="Khach",
            status=ConversationStatus.AI_ACTIVE,
            ai_enabled=True,
        )
        db_session.add(conv)
        await db_session.flush()

        # Card quảng cáo đính kèm + thông báo trả lời quảng cáo + lời chào DMT53 không tính là sale đã gửi câu trả lời nhanh
        cs = ConversationService()
        db_session.add_all([
            Message(
                conversation_id=conv.id,
                sender=MessageSender.STAFF,
                content="[Quảng cáo/Đính kèm]: DMT33 Bộ cờ lê đa năng...\nGiá cực ưu đãi",
                processed=True,
            ),
            Message(
                conversation_id=conv.id,
                sender=MessageSender.STAFF,
                content="Khach đã trả lời một quảng cáo.",
                processed=True,
            ),
            Message(
                conversation_id=conv.id,
                sender=MessageSender.STAFF,
                content="ສະບາຍດີ Khach! ເຮົາສາມາດຊ່ວຍຫຍັງທ່ານໄດ້ແດ່? DMT53",
                processed=True,
            ),
        ])
        await db_session.flush()
        assert await cs._staff_already_sent_quick_reply(db_session, conv.id, "DMT33") is False

        # Sale gửi câu trả lời nhanh có giá & mã
        db_session.add(Message(
            conversation_id=conv.id,
            sender=MessageSender.STAFF,
            content="ລາຄາພິເສດມື້ນີ້ 299.000 ກີບ\nHV05102 - DMT33",
            processed=True,
        ))
        cust_msg = Message(
            conversation_id=conv.id,
            sender=MessageSender.CUSTOMER,
            content="ຊື້1ຊຸດເດີ້",
            processed=False,
        )
        db_session.add(cust_msg)
        await db_session.commit()

        assert await cs._staff_already_sent_quick_reply(db_session, conv.id, "DMT33") is True

        fake_ai_reply = {
            "reply": "ໂດຍ 1 ຊຸດ ລາຄາ 299.000 ກີບ + ສົ່ງຟຣີເຈົ້າ ຂໍເບີໂທ ແລະ ທີ່ຢູ່ແດ່ເດີເຈົ້າ",
            "language": Language.LAO,
            "is_escalate": False,
            "is_order_confirmed": False,
            "order_data": None,
        }
        with (
            patch("app.services.conversation_service.ai_engine.generate_reply", new=AsyncMock(return_value=fake_ai_reply)) as mock_ai,
            patch("app.services.conversation_service.staff_control.can_ai_send", new=AsyncMock(return_value=(True, "OK"))),
            patch("app.services.conversation_service.staff_control.record_ai_sent", new=AsyncMock()),
            patch("app.services.conversation_service.pancake_inbox.send_message", new=AsyncMock(return_value={"success": True})) as mock_send,
        ):
            await cs._reply_to_customer_message(db_session, conv, cust_msg, "ຊື້1ຊຸດເດີ້")
            mock_ai.assert_awaited_once()
            mock_send.assert_awaited_once_with("STAFF_QR_CONV", fake_ai_reply["reply"])


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short", "-x"])
