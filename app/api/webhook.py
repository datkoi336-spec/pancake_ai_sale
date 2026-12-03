"""
API Routes: Webhook nhận tin nhắn từ Pancake
"""
import json
import logging
from fastapi import APIRouter, Request, HTTPException, Depends, BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.config import get_settings
from app.services.pancake_inbox import pancake_inbox
from app.services.conversation_service import conversation_service

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(prefix="/webhook", tags=["Webhook"])


@router.post("/pancake")
async def pancake_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """
    Nhận webhook từ Pancake (pages.fm)
    Pancake gửi POST khi có tin nhắn mới
    """
    # Xác minh chữ ký
    signature = request.headers.get("X-Webhook-Secret") or request.headers.get("X-Signature", "")
    body = await request.body()

    if settings.PANCAKE_WEBHOOK_SECRET:
        if not pancake_inbox.verify_webhook_signature(body, signature):
            logger.warning("Webhook signature không hợp lệ - từ chối")
            raise HTTPException(status_code=403, detail="Invalid webhook signature")

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    logger.debug(f"Webhook nhận: {payload.get('type', 'unknown')}")

    # Xử lý webhook bình luận Facebook nếu có
    if str(payload.get("type") or "").lower() == "comment":
        from app.services.comment_service import comment_service
        cfg = await comment_service.get_settings(db)
        if cfg.get("enabled"):
            cm = payload.get("comment") or payload.get("data") or {}
            cm_from = cm.get("from") or payload.get("sender") or {}
            background_tasks.add_task(
                comment_service.handle_comment,
                db=db,
                comment_id=str(cm.get("id") or ""),
                page_id=str(payload.get("page_id") or settings.PANCAKE_PAGE_ID),
                post_id=str(cm.get("post_id") or ""),
                commenter_id=str(cm_from.get("id") or ""),
                commenter_name=str(cm_from.get("name") or ""),
                comment_text=str(cm.get("message") or cm.get("content") or ""),
            )
        return {"ok": True, "type": "comment"}

    # Parse payload
    parsed = pancake_inbox.parse_webhook_payload(payload)
    conv_id = parsed.get("conversation_id")
    if not conv_id:
        return {"ok": True, "note": "no conversation_id"}

    # Xử lý nền để trả về 200 nhanh
    background_tasks.add_task(
        conversation_service.process_incoming_message,
        db=db,
        pancake_conversation_id=conv_id,
        page_id=settings.PANCAKE_PAGE_ID,
        message_text=parsed.get("message", ""),
        sender_type=parsed.get("sender_type", "system"),
        sender_name=parsed.get("sender_name"),
        customer_fb_id=parsed.get("customer_fb_id"),
        pancake_message_id=parsed.get("message_id"),
        raw_payload=payload,
        attachment_text=parsed.get("attachment_text", ""),
    )

    return {"ok": True}


@router.get("/health")
async def webhook_health():
    return {"status": "ok", "webhook": "active"}
