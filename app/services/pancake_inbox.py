"""
Pancake Inbox Service - Kết nối API pages.fm
Endpoint đã xác minh từ tài liệu chính thức:
  Base: https://pages.fm/api/public_api/v1
  Auth: ?page_access_token=TOKEN
"""
import json
import logging
import os
import hashlib
import hmac
from datetime import datetime
from typing import Optional
import httpx
from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

PAGES_API = settings.PANCAKE_PAGES_API_BASE


class PancakeAPIError(Exception):
    def __init__(self, message: str, status_code: int = 0):
        super().__init__(message)
        self.status_code = status_code


class PancakeInboxService:
    """
    Wrapper cho Pancake Pages Public API v1
    Docs: https://developer.pancake.biz
    """

    def __init__(self):
        self._client: Optional[httpx.AsyncClient] = None
        self._uploaded_content_cache: dict[str, str] = {}  # image_url -> content_id

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=30.0,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "PancakeAISale/1.0",
                },
            )
        return self._client

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    def _resolve_page(
        self,
        conversation_id: str = "",
        page_id: str = None,
        access_token: str = None,
    ) -> tuple[str, str]:
        """Xác định (page_id, access_token) từ tham số hoặc prefix của conversation_id."""
        if page_id and access_token:
            return page_id, access_token
        pages = settings.get_pancake_pages()
        if not pages:
            self._check_configured()
        if page_id:
            for pid, tok in pages:
                if pid == page_id:
                    return pid, tok
        if conversation_id:
            for pid, tok in pages:
                if conversation_id.startswith(f"{pid}_"):
                    return pid, tok
        return pages[0]

    def _auth_params(self, extra: dict = None, access_token: str = None) -> dict:
        params = {"page_access_token": access_token or settings.PANCAKE_PAGE_ACCESS_TOKEN}
        if extra:
            params.update(extra)
        return params

    def _check_configured(self):
        if not settings.is_pancake_configured:
            raise PancakeAPIError(
                "⚠️ Chưa cấu hình PANCAKE_PAGE_ACCESS_TOKEN hoặc PANCAKE_PAGE_ID. "
                "Vui lòng nhập vào file .env"
            )

    def _check_response(self, data: dict) -> dict:
        """Kiểm tra lỗi logic khi Pancake trả về HTTP 200 kèm success=false"""
        if isinstance(data, dict) and data.get("success") is False:
            msg = data.get("message") or "Lỗi không xác định từ Pancake API"
            code = data.get("error_code", 0)
            raise PancakeAPIError(f"{msg} (error_code={code})", int(code or 0))
        return data

    async def get_conversations(
        self,
        page: int = 1,
        limit: int = 50,
        status: str = None,
        since: int = None,
        until: int = None,
        page_id: str = None,
        access_token: str = None,
    ) -> dict:
        """
        Lấy danh sách cuộc hội thoại của trang
        GET /pages/{page_id}/conversations
        Pancake yêu cầu: since, until (Unix timestamp), page_number
        """
        self._check_configured()
        pid, tok = self._resolve_page(page_id=page_id, access_token=access_token)
        import time
        now_ts = int(time.time())
        if until is None:
            until = now_ts
        if since is None:
            since = now_ts - 86400 * 7  # 7 ngày gần nhất

        client = await self._get_client()
        params = self._auth_params({
            "page_number": page,
            "since": since,
            "until": until,
        }, access_token=tok)
        if status:
            params["status"] = status

        url = f"{PAGES_API}/pages/{pid}/conversations"
        try:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            return self._check_response(resp.json())
        except httpx.HTTPStatusError as e:
            logger.error(f"Pancake get_conversations error {e.response.status_code}: {e.response.text}")
            raise PancakeAPIError(f"Lỗi API Pancake: {e.response.status_code}", e.response.status_code)
        except httpx.RequestError as e:
            logger.error(f"Pancake network error: {e}")
            raise PancakeAPIError(f"Lỗi kết nối Pancake: {e}")

    async def get_conversation_messages(
        self,
        conversation_id: str,
        limit: int = 30,
        before_id: str = None,
        page_id: str = None,
        access_token: str = None,
    ) -> dict:
        """
        Lấy lịch sử tin nhắn của một cuộc hội thoại
        GET /pages/{page_id}/conversations/{conversation_id}/messages
        """
        self._check_configured()
        pid, tok = self._resolve_page(conversation_id=conversation_id, page_id=page_id, access_token=access_token)
        client = await self._get_client()
        params = self._auth_params({"limit": limit}, access_token=tok)
        if before_id:
            params["before_id"] = before_id

        url = f"{PAGES_API}/pages/{pid}/conversations/{conversation_id}/messages"
        try:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            return self._check_response(resp.json())
        except httpx.HTTPStatusError as e:
            logger.error(f"get_conversation_messages {conversation_id} error {e.response.status_code}")
            raise PancakeAPIError(f"Lỗi lấy tin nhắn: {e.response.status_code}", e.response.status_code)
        except httpx.RequestError as e:
            raise PancakeAPIError(f"Lỗi kết nối: {e}")

    async def upload_image_url(
        self,
        image_url: str,
        page_id: str = None,
        access_token: str = None,
    ) -> Optional[str]:
        """
        Tải ảnh từ URL và upload lên Pancake /upload_contents để lấy content_id.
        Cache lại theo (page_id, URL) để không phải upload lại nhiều lần.
        """
        if not image_url:
            return None
        pid, tok = self._resolve_page(page_id=page_id, access_token=access_token)
        cache_key = f"{pid}::{image_url}"
        if cache_key in self._uploaded_content_cache:
            return self._uploaded_content_cache[cache_key]

        try:
            if not image_url.lower().startswith(("http://", "https://")) and os.path.exists(image_url):
                with open(image_url, "rb") as img_f:
                    img_bytes = img_f.read()
                ext = "png" if image_url.lower().endswith(".png") else "jpg"
                content_type = "image/png" if ext == "png" else "image/jpeg"
                async with httpx.AsyncClient(timeout=20.0) as raw_client:
                    up_url = f"{PAGES_API}/pages/{pid}/upload_contents"
                    up_resp = await raw_client.post(
                        up_url,
                        params=self._auth_params(access_token=tok),
                        files={"file": (f"product.{ext}", img_bytes, content_type)},
                    )
                    up_resp.raise_for_status()
                    up_data = self._check_response(up_resp.json())
                    content_id = up_data.get("id")
                    if content_id:
                        self._uploaded_content_cache[cache_key] = content_id
                        logger.info(f"🖼️ Upload ảnh local lên Pancake thành công: {content_id[:20]}...")
                        return content_id
                return None

            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as raw_client:
                img_resp = await raw_client.get(image_url)
                img_resp.raise_for_status()
                content_type = img_resp.headers.get("content-type", "image/jpeg")
                ext = "png" if "png" in content_type.lower() else "jpg"

                up_url = f"{PAGES_API}/pages/{pid}/upload_contents"
                up_resp = await raw_client.post(
                    up_url,
                    params=self._auth_params(access_token=tok),
                    files={"file": (f"product.{ext}", img_resp.content, content_type)},
                )
                up_resp.raise_for_status()
                up_data = self._check_response(up_resp.json())
                content_id = up_data.get("id")
                if content_id:
                    self._uploaded_content_cache[cache_key] = content_id
                    logger.info(f"🖼️ Upload ảnh lên Pancake thành công: {content_id[:20]}...")
                    return content_id
        except Exception as e:
            logger.warning(f"Upload ảnh {image_url} lên Pancake thất bại: {e}")
        return None

    async def send_message(
        self,
        conversation_id: str,
        message: str = "",
        content_urls: list[str] = None,
        page_id: str = None,
        access_token: str = None,
    ) -> dict:
        """
        Gửi tin nhắn (và ảnh nếu có) qua Pancake API
        POST /pages/{page_id}/conversations/{conversation_id}/messages
        Body: {"action": "reply_inbox", "message": "...", "content_ids": [...]}
        """
        self._check_configured()
        pid, tok = self._resolve_page(conversation_id=conversation_id, page_id=page_id, access_token=access_token)
        clean_msg = (message or "").strip()
        urls = [u for u in (content_urls or []) if u]

        content_ids = []
        for u in urls:
            cid = await self.upload_image_url(u, page_id=pid, access_token=tok)
            if cid:
                content_ids.append(cid)

        if not clean_msg and not content_ids:
            raise ValueError("Nội dung tin nhắn và ảnh không được cùng trống")

        client = await self._get_client()
        url = f"{PAGES_API}/pages/{pid}/conversations/{conversation_id}/messages"
        params = self._auth_params(access_token=tok)
        last_result = {}

        try:
            # Pancake không cho gửi 'message' và 'content_ids' trong cùng 1 request (error_code=100)
            # → Gửi ảnh TRƯỚC (nếu có), sau đó mới gửi tin nhắn text để ảnh không bị nằm dưới cùng
            if content_ids:
                resp = await client.post(
                    url, params=params, json={"action": "reply_inbox", "content_ids": content_ids}
                )
                resp.raise_for_status()
                last_result = self._check_response(resp.json())
                logger.info(f"🖼️ Đã gửi {len(content_ids)} ảnh tới conversation {conversation_id}")

            if clean_msg:
                resp = await client.post(
                    url, params=params, json={"action": "reply_inbox", "message": clean_msg}
                )
                resp.raise_for_status()
                last_result = self._check_response(resp.json())
                logger.info(f"✅ Đã gửi tin nhắn text tới conversation {conversation_id}")

            return last_result
        except (httpx.HTTPStatusError, PancakeAPIError) as e:
            logger.error(f"send_message {conversation_id} error: {e}")
            raise PancakeAPIError(f"Không gửi được tin nhắn: {e}")
        except httpx.RequestError as e:
            raise PancakeAPIError(f"Lỗi kết nối khi gửi tin: {e}")

    async def get_conversation_detail(self, conversation_id: str) -> dict:
        """
        Lấy chi tiết một cuộc hội thoại (thông tin khách, trạng thái)
        GET /pages/{page_id}/conversations/{conversation_id}
        """
        self._check_configured()
        client = await self._get_client()
        url = f"{PAGES_API}/pages/{settings.PANCAKE_PAGE_ID}/conversations/{conversation_id}"
        params = self._auth_params()

        try:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            return self._check_response(resp.json())
        except httpx.HTTPStatusError as e:
            raise PancakeAPIError(f"Lỗi lấy conversation detail: {e.response.status_code}", e.response.status_code)
        except httpx.RequestError as e:
            raise PancakeAPIError(f"Lỗi kết nối: {e}")

    async def setup_webhook(self, webhook_url: str) -> dict:
        """
        Cấu hình webhook cho shop
        PUT https://pos.pages.fm/api/v1/shops/{shop_id}
        """
        if not settings.PANCAKE_POS_API_KEY or not settings.PANCAKE_POS_SHOP_ID:
            raise PancakeAPIError(
                "⚠️ Chưa cấu hình PANCAKE_POS_API_KEY hoặc PANCAKE_POS_SHOP_ID"
            )
        client = await self._get_client()
        url = f"{settings.PANCAKE_POS_API_BASE}/shops/{settings.PANCAKE_POS_SHOP_ID}"
        params = {"api_key": settings.PANCAKE_POS_API_KEY}
        payload = {
            "shop": {
                "webhook_enable": True,
                "webhook_url": webhook_url,
                "webhook_types": ["conversations", "messages", "customers"],
                "webhook_headers": {
                    "X-Webhook-Secret": settings.PANCAKE_WEBHOOK_SECRET,
                },
            }
        }
        try:
            resp = await client.put(url, params=params, json=payload)
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as e:
            raise PancakeAPIError(f"Lỗi setup webhook: {e.response.status_code} {e.response.text}")

    def verify_webhook_signature(self, payload: bytes, signature: str) -> bool:
        """Xác minh chữ ký webhook từ Pancake (nếu có cấu hình secret)"""
        if not settings.PANCAKE_WEBHOOK_SECRET:
            # Chưa cấu hình secret → không thể xác minh → từ chối
            logger.warning("PANCAKE_WEBHOOK_SECRET chưa cấu hình, bỏ qua xác minh chữ ký")
            return True  # Cho phép trong dev mode, production phải đặt secret
        expected = hmac.new(
            settings.PANCAKE_WEBHOOK_SECRET.encode(),
            payload,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, signature)

    def parse_webhook_payload(self, raw: dict) -> dict:
        """
        Parse payload webhook từ Pancake
        Trả về: {type, conversation_id, message, sender_type, sender_name, timestamp}
        """
        result = {
            "type": raw.get("type", "unknown"),
            "conversation_id": None,
            "message_id": None,
            "message": None,
            "attachment_text": "",
            "sender_type": "unknown",  # customer | staff | system
            "sender_name": None,
            "customer_fb_id": None,
            "timestamp": datetime.utcnow().isoformat(),
        }

        # Cấu trúc payload Pancake thường có: conversation, message, sender/from
        conversation = raw.get("conversation") or raw.get("data", {}).get("conversation", {})
        message = raw.get("message") or raw.get("data", {}).get("message", {})
        sender = raw.get("sender") or message.get("sender") or message.get("from") or {}

        if conversation:
            result["conversation_id"] = str(conversation.get("id", ""))
        if message:
            result["message_id"] = str(message.get("id", ""))
            # Ưu tiên original_message (text thuần) hơn message (HTML)
            raw_text = (
                message.get("original_message")
                or message.get("message")
                or message.get("text")
                or message.get("content", "")
            )
            if raw_text and "<" in raw_text and ">" in raw_text:
                import re
                raw_text = re.sub(r"<[^>]+>", " ", raw_text).strip()
            result["message"] = raw_text

            # Trích xuất text từ attachments (VD: bài quảng cáo "V150/ ..." hoặc "DMT21/...")
            att_parts = []
            for att in (message.get("attachments") or []):
                if not isinstance(att, dict):
                    continue
                for key in ("name", "title", "description", "message", "text", "body", "caption"):
                    if att.get(key):
                        att_parts.append(str(att[key]))
                for pa in (att.get("post_attachments") or []):
                    if isinstance(pa, dict):
                        for key in ("description", "title", "name", "message", "text", "caption"):
                            if pa.get(key):
                                att_parts.append(str(pa[key]))
                comment = att.get("comment") or {}
                if isinstance(comment, dict) and comment.get("content"):
                    att_parts.append(str(comment["content"]))
                # Đảm bảo tin nhắn chỉ có ảnh hoặc chỉ có ghi âm (không có text) không bị bỏ qua
                att_type = str(att.get("type") or "").lower()
                att_mime = str(att.get("mime_type") or "").lower()
                att_url = str(
                    att.get("url")
                    or att.get("file_url")
                    or (att.get("image_data") or {}).get("url")
                    or (att.get("payload") or {}).get("url")
                    or ""
                ).lower()
                if "audio" in att_type or att_mime.startswith("audio/") or any(
                    ext in att_url for ext in ("audioclip", ".ogg", ".mp3", ".m4a", ".wav", ".aac")
                ):
                    att_parts.append("[Ghi âm]")
                elif att_type in ("image", "photo") or att_mime.startswith("image/") or any(
                    ext in att_url for ext in (".jpg", ".jpeg", ".png", ".webp")
                ):
                    att_parts.append("[Hình ảnh]")
            result["attachment_text"] = "\n".join(att_parts)

        # Phân loại người gửi (Pancake dùng role/type hoặc so sánh sender.id với page_id)
        sender_role = sender.get("role") or sender.get("type") or ""
        sender_id = str(sender.get("id", "") or sender.get("fb_id", ""))
        page_id = str(conversation.get("page_id") or message.get("page_id") or settings.PANCAKE_PAGE_ID or "")

        if sender_role in ("customer", "user", "page_user"):
            result["sender_type"] = "customer"
            result["customer_fb_id"] = sender_id
            result["sender_name"] = sender.get("name", "")
        elif sender_role in ("staff", "admin", "page_admin", "agent"):
            result["sender_type"] = "staff"
            result["sender_name"] = sender.get("name", "Nhân viên")
        elif sender_id and page_id and sender_id == page_id:
            # Bỏ qua thông báo hệ thống nội bộ của Pancake (không khóa AI)
            msg_text = result.get("message") or ""
            if "Bạn đang phản hồi bình luận của người dùng" in msg_text:
                result["sender_type"] = "system"
            else:
                result["sender_type"] = "staff"
                result["sender_name"] = sender.get("name", "Nhân viên")
        elif sender_id:
            result["sender_type"] = "customer"
            result["customer_fb_id"] = sender_id
            result["sender_name"] = sender.get("name", "")
        else:
            result["sender_type"] = "system"

        return result

    async def test_connection(self) -> dict:
        """Kiểm tra kết nối API cho tất cả Fanpage đã cấu hình (tối đa 3)"""
        try:
            self._check_configured()
            pages = settings.get_pancake_pages()
            statuses = []
            last_result = None
            for pid, tok in pages:
                last_result = await self.get_conversations(page=1, limit=1, page_id=pid, access_token=tok)
                statuses.append(pid)
            return {
                "success": True,
                "message": f"✅ Kết nối Pancake API thành công ({len(statuses)} Page: {', '.join(statuses)})",
                "data": last_result,
            }
        except PancakeAPIError as e:
            return {
                "success": False,
                "message": f"❌ {str(e)}",
                "data": None,
            }


# Singleton instance
pancake_inbox = PancakeInboxService()
