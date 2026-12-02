"""
Telegram Service - Gửi thông báo chốt đơn vào nhóm nhân viên
"""
import logging
from datetime import datetime
from typing import Optional
import httpx
from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"


class TelegramService:
    """
    Telegram Bot API - gửi thông báo cho nhóm nhân viên
    Chống gửi trùng bằng telegram_message_id lưu trong DB
    """

    def __init__(self):
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=30.0)
        return self._client

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    def _api_url(self, method: str) -> str:
        return TELEGRAM_API.format(token=settings.TELEGRAM_BOT_TOKEN, method=method)

    def _check_configured(self):
        if not settings.is_telegram_configured:
            raise ValueError(
                "⚠️ Chưa cấu hình TELEGRAM_BOT_TOKEN hoặc TELEGRAM_STAFF_CHAT_ID"
            )

    async def send_message(
        self,
        text: str,
        chat_id: str = None,
        parse_mode: str = "HTML",
        retry: int = 3,
    ) -> Optional[dict]:
        """
        Gửi tin nhắn tới nhóm Telegram.
        Tự động retry khi lỗi mạng.
        """
        self._check_configured()
        target_chat = chat_id or settings.TELEGRAM_STAFF_CHAT_ID
        client = await self._get_client()

        payload = {
            "chat_id": target_chat,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }

        for attempt in range(retry):
            try:
                resp = await client.post(
                    self._api_url("sendMessage"),
                    json=payload,
                )
                resp.raise_for_status()
                result = resp.json()
                if result.get("ok"):
                    msg_id = result["result"]["message_id"]
                    logger.info(f"✅ Telegram gửi thành công (msg_id={msg_id})")
                    return result["result"]
                else:
                    logger.error(f"Telegram API error: {result}")
                    return None
            except httpx.HTTPStatusError as e:
                logger.error(f"Telegram HTTP error attempt {attempt + 1}: {e.response.status_code}")
                if e.response.status_code == 400:
                    # Lỗi payload → không retry
                    logger.error(f"Telegram 400 body: {e.response.text}")
                    return None
            except httpx.RequestError as e:
                logger.warning(f"Telegram network error attempt {attempt + 1}: {e}")

            if attempt < retry - 1:
                import asyncio
                await asyncio.sleep(2 ** attempt)  # exponential backoff

        logger.error(f"Telegram: gửi thất bại sau {retry} lần thử")
        return None

    def format_order_notification(
        self,
        conversation_id: str,
        page_id: str,
        customer_name: str,
        customer_fb_id: str,
        customer_phone: str,
        customer_address: str,
        items: list[dict],
        total_amount: float,
        shipping_fee: float,
        language: str,
        fanpage_name: str = "",
    ) -> str:
        """
        Format thông báo chốt đơn theo chuẩn yêu cầu
        """
        now = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        
        # Format sản phẩm
        items_text = ""
        for i, item in enumerate(items, 1):
            items_text += (
                f"\n  {i}. <b>{item.get('product_name', 'N/A')}</b>"
                f" | Màu: {item.get('color', 'N/A')}"
                f" | Size: {item.get('size', 'N/A')}"
                f" | SL: {item.get('quantity', 1)}"
                f" | Giá: {float(item.get('price', 0)):,.0f}đ"
            )

        # Link hội thoại Pancake (nếu có)
        pancake_link = (
            f"https://pages.fm/inbox/{page_id}/conversation/{conversation_id}"
            if page_id else "N/A"
        )

        lang_text = "🇻🇳 Tiếng Việt" if language == "vi" else "🇱🇦 Tiếng Lào"

        msg = (
            "🔔 <b>KHÁCH HÀNG ĐÃ CHỐT</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            f"📱 <b>Fanpage:</b> {fanpage_name or page_id}\n"
            f"👤 <b>Tên khách:</b> {customer_name or 'Chưa cung cấp'}\n"
            f"🆔 <b>Facebook ID:</b> {customer_fb_id or 'N/A'}\n"
            f"💬 <b>Conversation ID:</b> {conversation_id}\n"
            f"📦 <b>Sản phẩm:</b>{items_text}\n"
            f"💰 <b>Tổng tiền:</b> {total_amount:,.0f}đ\n"
            f"🚚 <b>Phí vận chuyển:</b> {shipping_fee:,.0f}đ\n"
            f"📞 <b>Số điện thoại:</b> {customer_phone or 'Chưa cung cấp'}\n"
            f"🏠 <b>Địa chỉ:</b> {customer_address or 'Chưa cung cấp'}\n"
            f"🌐 <b>Ngôn ngữ khách:</b> {lang_text}\n"
            f"⏰ <b>Thời gian chốt:</b> {now}\n"
            f"🔗 <b>Link hội thoại:</b> <a href='{pancake_link}'>Mở Pancake Inbox</a>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "⚡ <b>Trạng thái: CHỜ NHÂN VIÊN LÊN ĐƠN</b>"
        )
        return msg

    def format_escalate_notification(
        self,
        conversation_id: str,
        page_id: str,
        customer_name: str,
        reason: str,
    ) -> str:
        now = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        pancake_link = (
            f"https://pages.fm/inbox/{page_id}/conversation/{conversation_id}"
            if page_id else "N/A"
        )
        return (
            "⚠️ <b>CẦN NHÂN VIÊN HỖ TRỢ</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Khách:</b> {customer_name or 'Không rõ'}\n"
            f"💬 <b>Conversation:</b> {conversation_id}\n"
            f"❗ <b>Lý do:</b> {reason}\n"
            f"⏰ <b>Thời gian:</b> {now}\n"
            f"🔗 <a href='{pancake_link}'>Mở Pancake Inbox</a>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "👉 <b>Nhân viên hãy vào xử lý ngay!</b>"
        )

    async def test_connection(self) -> dict:
        """Test gửi tin nhắn thử"""
        try:
            self._check_configured()
            result = await self.send_message(
                "🤖 Pancake AI Sale - Test kết nối Telegram thành công!\n"
                f"⏰ {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"
            )
            if result:
                return {"success": True, "message": "✅ Telegram kết nối thành công"}
            return {"success": False, "message": "❌ Telegram gửi thất bại (không có response)"}
        except Exception as e:
            return {"success": False, "message": f"❌ Telegram lỗi: {str(e)}"}


telegram_service = TelegramService()
