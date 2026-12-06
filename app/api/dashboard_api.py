"""
API Routes: Dashboard REST API
"""
import logging
import os
import re
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, File, Form
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
import secrets
from app.database import get_db
from app.config import get_settings
from app.models.conversation import Conversation, ConversationStatus
from app.models.product import Product
from app.models.order import Order
from app.models.system_log import SystemLog, AppSetting
from app.services.conversation_service import conversation_service
from app.services.staff_control import staff_control
from app.services.product_service import product_service
from app.services.pancake_inbox import pancake_inbox
from app.services.telegram_service import telegram_service
from app.services.ai_engine import ai_engine
from app.services.pancake_pos import pancake_pos
from app.license import verify_license, save_license_key, get_machine_id, is_machine_configured, mark_machine_configured

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(prefix="/api", tags=["Dashboard API"])
security = HTTPBasic()


@router.get("/license/status")
async def get_license_status():
    """Kiểm tra trạng thái bản quyền hiện tại"""
    ok, msg, info = verify_license(settings.LICENSE_KEY)
    return {
        "valid": ok,
        "message": msg,
        "machine_id": get_machine_id(),
        "expires_at": info.get("exp"),
        "days_left": info.get("days_left"),
        "note": info.get("note"),
    }


@router.post("/license/activate")
async def activate_license(data: dict, request: Request):
    """Kích hoạt License Key mới và khởi động bot nếu hợp lệ"""
    key = (data.get("key") or "").strip()
    ok, msg, info = verify_license(key)
    if not ok:
        raise HTTPException(400, msg)

    save_license_key(key)
    request.app.state.licensed = True
    if not settings.USE_WEBHOOK and settings.is_pancake_configured:
        from app.workers.polling_worker import polling_worker
        if not getattr(polling_worker, "_running", False):
            await polling_worker.start()

    return {
        "valid": True,
        "message": msg,
        "expires_at": info.get("exp"),
        "days_left": info.get("days_left"),
    }


def verify_auth():
    """Đã tắt yêu cầu đăng nhập Dashboard theo yêu cầu"""
    return settings.DASHBOARD_USERNAME


# ── Stats ────────────────────────────────────────────────────────────────────
@router.get("/stats")
async def get_stats(db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    return await conversation_service.get_stats(db)


# ── Conversations ─────────────────────────────────────────────────────────────
@router.get("/conversations")
async def list_conversations(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    status: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    stmt = select(Conversation).order_by(desc(Conversation.updated_at))
    if status:
        stmt = stmt.where(Conversation.status == status)
    stmt = stmt.offset((page - 1) * limit).limit(limit)
    result = await db.execute(stmt)
    convs = result.scalars().all()
    return [
        {
            "id": c.id,
            "pancake_conversation_id": c.pancake_conversation_id,
            "customer_name": c.customer_name,
            "customer_phone": c.customer_phone,
            "status": c.status,
            "ai_enabled": c.ai_enabled,
            "detected_language": c.detected_language,
            "first_customer_message_at": c.first_customer_message_at,
            "last_customer_message_at": c.last_customer_message_at,
            "is_new_customer": bool(
                c.first_customer_message_at
                and c.last_customer_message_at
                and c.first_customer_message_at == c.last_customer_message_at
            ),
            "order_notified": c.order_notified,
            "created_at": c.created_at,
        }
        for c in convs
    ]


@router.post("/conversations/{conversation_id}/toggle-ai")
async def toggle_ai(
    conversation_id: str,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Bật/tắt AI cho một conversation"""
    stmt = select(Conversation).where(
        Conversation.pancake_conversation_id == conversation_id
    )
    result = await db.execute(stmt)
    conv = result.scalar_one_or_none()
    if not conv:
        raise HTTPException(404, "Không tìm thấy conversation")

    if conv.ai_enabled:
        await staff_control.disable_ai_manual(db, conversation_id, "Dashboard")
        return {"ai_enabled": False, "message": "AI đã tắt"}
    else:
        await staff_control.enable_ai_manual(db, conversation_id)
        return {"ai_enabled": True, "message": "AI đã bật"}


@router.post("/conversations/{conversation_id}/escalate")
async def escalate_conversation(
    conversation_id: str,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Chuyển conversation sang nhân viên"""
    await staff_control.escalate_to_staff(db, conversation_id, "Nhân viên yêu cầu từ dashboard")
    return {"message": "Đã chuyển sang nhân viên"}


# ── Products ──────────────────────────────────────────────────────────────────
@router.get("/products")
async def list_products(
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    products = await product_service.get_all_products(db)
    return [
        {
            "id": p.id,
            "code": p.code,
            "name": p.name,
            "price": p.price,
            "description": p.description,
            "auto_reply_template": p.auto_reply_template,
            "shipping_fee": p.shipping_fee,
            "is_active": p.is_active,
            "variants_count": len(p.variants),
        }
        for p in products
    ]


@router.post("/products")
async def create_product(
    data: dict,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    product = await product_service.create_product(db, data)
    return {"id": product.id, "name": product.name, "message": "Tạo sản phẩm thành công"}


@router.put("/products/{product_id}")
async def update_product(
    product_id: int,
    data: dict,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    product = await product_service.update_product(db, product_id, data)
    if not product:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    return {"message": "Cập nhật thành công"}


@router.delete("/products/{product_id}")
async def delete_product(
    product_id: int,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    success = await product_service.delete_product(db, product_id)
    if not success:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    return {"message": "Đã xóa sản phẩm"}


@router.post("/products/bulk-delete")
async def bulk_delete_products(
    data: dict,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Xóa nhiều sản phẩm được chọn hoặc xóa toàn bộ"""
    delete_all = bool(data.get("all", False))
    ids = data.get("ids") or []
    deleted = await product_service.delete_products_bulk(
        db, product_ids=ids, delete_all=delete_all
    )
    return {"deleted": deleted, "message": f"Đã xóa {deleted} sản phẩm"}


@router.post("/products/import-csv")
async def import_products_csv(
    data: dict,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Import sản phẩm từ CSV text"""
    csv_content = data.get("csv", "")
    if not csv_content:
        raise HTTPException(400, "Nội dung CSV rỗng")
    result = await product_service.import_from_csv(db, csv_content)
    return result


@router.post("/products/import-xlsx")
async def import_products_xlsx(
    file: UploadFile = File(...),
    replace_all: bool = Form(False),
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Import mã sản phẩm từ file .xlsx (Pancake quick_replies)"""
    filename = (file.filename or "").lower()
    if not filename.endswith((".xlsx", ".xlsm")):
        raise HTTPException(400, "Vui lòng chọn file Excel (.xlsx)")
    content = await file.read()
    if not content:
        raise HTTPException(400, "File XLSX rỗng")
    try:
        return await product_service.import_from_xlsx(db, content, replace_all=replace_all)
    except Exception as e:
        raise HTTPException(400, f"Không đọc được file XLSX: {e}")


@router.post("/products/sync-pancake")
async def sync_products_from_pancake(
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Đồng bộ sản phẩm từ Pancake POS"""
    result = await pancake_pos.sync_products_to_db(db)
    return result


# ── Orders ────────────────────────────────────────────────────────────────────
@router.get("/orders")
async def list_orders(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    stmt = select(Order).order_by(desc(Order.created_at)).offset((page - 1) * limit).limit(limit)
    result = await db.execute(stmt)
    orders = result.scalars().all()
    return [
        {
            "id": o.id,
            "customer_name": o.customer_name,
            "customer_phone": o.customer_phone,
            "customer_address": o.customer_address,
            "total_amount": o.total_amount,
            "shipping_fee": o.shipping_fee,
            "status": o.status,
            "telegram_notified": o.telegram_notified,
            "closed_at": o.closed_at,
            "created_at": o.created_at,
        }
        for o in orders
    ]


def _update_env_values(updates: dict[str, str]) -> None:
    """Cập nhật các biến cấu hình vào file .env (giữ nguyên comment và các dòng khác)."""
    root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env_path = os.path.join(root_dir, ".env")
    example_path = os.path.join(root_dir, ".env.example")
    if not os.path.exists(env_path) and os.path.exists(example_path):
        with open(example_path, "r", encoding="utf-8") as src:
            content = src.read()
    elif os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as src:
            content = src.read()
    else:
        content = ""

    lines = content.splitlines()
    remaining = dict(updates)
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            k = line.split("=", 1)[0].strip()
            if k in remaining:
                new_lines.append(f"{k}={remaining.pop(k)}")
                continue
        new_lines.append(line)

    for k, v in remaining.items():
        new_lines.append(f"{k}={v}")

    with open(env_path, "w", encoding="utf-8") as dst:
        dst.write("\n".join(new_lines) + "\n")


@router.get("/system/config")
async def get_system_config(_=Depends(verify_auth)):
    """Lấy cấu hình kết nối hiện tại (tối đa 3 Page) & kiểm tra máy mới có cần cài lại không."""
    sec = settings.SECRET_KEY or ""
    tok = settings.PANCAKE_PAGE_ACCESS_TOKEN or ""
    pid = settings.PANCAKE_PAGE_ID or ""
    tok2 = settings.PANCAKE_PAGE_ACCESS_TOKEN_2 or ""
    pid2 = settings.PANCAKE_PAGE_ID_2 or ""
    tok3 = settings.PANCAKE_PAGE_ACCESS_TOKEN_3 or ""
    pid3 = settings.PANCAKE_PAGE_ID_3 or ""

    has_valid_secret = bool(sec and sec != "CHANGE_ME_BEFORE_PRODUCTION" and len(sec) >= 16)
    has_valid_token = bool(tok and not tok.startswith("your_"))
    has_valid_pid = bool(pid and not pid.startswith("your_"))
    needs_setup = (not is_machine_configured()) or not (has_valid_secret and has_valid_token and has_valid_pid)

    return {
        "secret_key": "" if sec == "CHANGE_ME_BEFORE_PRODUCTION" else sec,
        "pancake_page_access_token": "" if tok.startswith("your_") else tok,
        "pancake_page_id": "" if pid.startswith("your_") else pid,
        "pancake_page_access_token_2": "" if tok2.startswith("your_") else tok2,
        "pancake_page_id_2": "" if pid2.startswith("your_") else pid2,
        "pancake_page_access_token_3": "" if tok3.startswith("your_") else tok3,
        "pancake_page_id_3": "" if pid3.startswith("your_") else pid3,
        "needs_setup": needs_setup,
        "machine_id": get_machine_id(),
    }


@router.post("/system/config")
async def save_system_config(data: dict, _=Depends(verify_auth)):
    """Lưu SECRET_KEY và tối đa 3 cặp PANCAKE_PAGE_ID / PANCAKE_PAGE_ACCESS_TOKEN vào .env."""
    secret_key = (data.get("secret_key") or "").strip() or secrets.token_hex(32)
    token = (data.get("pancake_page_access_token") or "").strip()
    page_id = (data.get("pancake_page_id") or "").strip()
    token2 = (data.get("pancake_page_access_token_2") or "").strip()
    page_id2 = (data.get("pancake_page_id_2") or "").strip()
    token3 = (data.get("pancake_page_access_token_3") or "").strip()
    page_id3 = (data.get("pancake_page_id_3") or "").strip()

    if len(secret_key) < 16:
        raise HTTPException(400, "SECRET_KEY phải dài ít nhất 16 ký tự")
    if not token or token.startswith("your_"):
        raise HTTPException(400, "Vui lòng nhập PANCAKE_PAGE_ACCESS_TOKEN (Page 1) hợp lệ")
    if not page_id or page_id.startswith("your_"):
        raise HTTPException(400, "Vui lòng nhập PANCAKE_PAGE_ID (Page 1) hợp lệ")
    if bool(token2) != bool(page_id2):
        raise HTTPException(400, "Page 2: cần nhập đủ cả PANCAKE_PAGE_ID_2 và PANCAKE_PAGE_ACCESS_TOKEN_2 (hoặc để trống cả 2)")
    if bool(token3) != bool(page_id3):
        raise HTTPException(400, "Page 3: cần nhập đủ cả PANCAKE_PAGE_ID_3 và PANCAKE_PAGE_ACCESS_TOKEN_3 (hoặc để trống cả 2)")

    updates = {
        "SECRET_KEY": secret_key,
        "PANCAKE_PAGE_ACCESS_TOKEN": token,
        "PANCAKE_PAGE_ID": page_id,
        "PANCAKE_PAGE_ACCESS_TOKEN_2": token2,
        "PANCAKE_PAGE_ID_2": page_id2,
        "PANCAKE_PAGE_ACCESS_TOKEN_3": token3,
        "PANCAKE_PAGE_ID_3": page_id3,
    }
    _update_env_values(updates)

    for k, v in updates.items():
        os.environ[k] = v
    settings.SECRET_KEY = secret_key
    settings.PANCAKE_PAGE_ACCESS_TOKEN = token
    settings.PANCAKE_PAGE_ID = page_id
    settings.PANCAKE_PAGE_ACCESS_TOKEN_2 = token2
    settings.PANCAKE_PAGE_ID_2 = page_id2
    settings.PANCAKE_PAGE_ACCESS_TOKEN_3 = token3
    settings.PANCAKE_PAGE_ID_3 = page_id3
    get_settings.cache_clear()

    mark_machine_configured()

    if not settings.USE_WEBHOOK and settings.is_pancake_configured:
        from app.workers.polling_worker import polling_worker
        if not getattr(polling_worker, "_running", False):
            await polling_worker.start()

    pages_count = len(settings.get_pancake_pages())
    return {
        "success": True,
        "message": f"Đã lưu cấu hình thành công ({pages_count}/3 Fanpage)!",
        "secret_key": secret_key,
        "pancake_page_id": page_id,
    }


# ── System ────────────────────────────────────────────────────────────────────
@router.get("/system/status")
async def system_status(db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    """Trạng thái các dịch vụ, Follow-up & Khung giờ hoạt động"""
    from app.services.followup_service import followup_service
    from app.services.comment_service import comment_service

    pancake_status = await pancake_inbox.test_connection()
    openai_status = await ai_engine.test_connection()
    telegram_status = await telegram_service.test_connection()

    missing = settings.get_missing_configs()
    fu_cfg = await followup_service.get_settings(db)
    in_sched, sched_msg = followup_service.is_within_schedule(None, fu_cfg)
    queued_count = await followup_service.count_queued_followups(db)
    sent_today = await followup_service.count_today_followups(db)
    cm_cfg = await comment_service.get_settings(db)

    return {
        "pancake": pancake_status,
        "openai": openai_status,
        "telegram": telegram_status,
        "ai_enabled_global": settings.AI_ENABLED_GLOBAL,
        "followup_enabled": fu_cfg["enabled"],
        "schedule_enabled": fu_cfg["schedule_enabled"],
        "schedule_in_window": in_sched,
        "schedule_status": sched_msg,
        "schedule_start": fu_cfg["schedule_start"],
        "schedule_end": fu_cfg["schedule_end"],
        "schedule_days": fu_cfg["schedule_days"],
        "queued_followups": queued_count,
        "sent_today_followups": sent_today,
        "comments_enabled": cm_cfg["enabled"],
        "missing_configs": missing,
        "app_version": settings.APP_VERSION,
    }


@router.post("/system/toggle-ai-global")
async def toggle_ai_global(_=Depends(verify_auth)):
    """Bật/tắt AI toàn hệ thống"""
    settings.AI_ENABLED_GLOBAL = not settings.AI_ENABLED_GLOBAL
    return {
        "ai_enabled_global": settings.AI_ENABLED_GLOBAL,
        "message": f"AI {'đã bật' if settings.AI_ENABLED_GLOBAL else 'đã tắt'} toàn hệ thống",
    }


@router.get("/system/followup-settings")
async def get_followup_settings(
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Lấy cấu hình Follow-up 3 mốc, Khung giờ hoạt động & Lịch sử"""
    from app.services.followup_service import followup_service
    cfg = await followup_service.get_settings(db)
    in_sched, sched_msg = followup_service.is_within_schedule(None, cfg)
    sent_today = await followup_service.count_today_followups(db)
    queued_count = await followup_service.count_queued_followups(db)
    history = await followup_service.get_followup_history(db, limit=30)
    return {
        **cfg,
        "in_schedule": in_sched,
        "schedule_status": sched_msg,
        "sent_today": sent_today,
        "queued_count": queued_count,
        "history": history,
    }


@router.put("/system/followup-settings")
async def update_followup_settings(
    body: dict,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Cập nhật cấu hình Follow-up 3 mốc & Khung giờ hoạt động"""
    from app.services.followup_service import followup_service
    saved = await followup_service.save_settings(db, body)
    in_sched, sched_msg = followup_service.is_within_schedule(None, saved)
    sent_today = await followup_service.count_today_followups(db)
    queued_count = await followup_service.count_queued_followups(db)
    return {
        **saved,
        "in_schedule": in_sched,
        "schedule_status": sched_msg,
        "sent_today": sent_today,
        "queued_count": queued_count,
        "message_status": "Đã lưu cấu hình Follow-up & Khung giờ hoạt động",
    }


@router.post("/system/followup-upload-photo")
async def upload_followup_photo(
    stage: str = Form(...),
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Upload ảnh đính kèm cho mốc Follow-up (30m / 2h / 4h)."""
    import os
    from app.models.system_log import AppSetting

    clean_stage = stage.strip().lower()
    if clean_stage not in ("30m", "2h", "4h"):
        raise HTTPException(status_code=400, detail="Mốc không hợp lệ (chỉ hỗ trợ 30m, 2h, 4h)")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="File ảnh trống")

    ext = os.path.splitext(file.filename or "image.jpg")[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        ext = ".jpg"

    root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    data_dir = os.path.join(root_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    rel_path = os.path.join("data", f"followup_{clean_stage}{ext}")
    abs_path = os.path.join(root_dir, rel_path)
    with open(abs_path, "wb") as f:
        f.write(content)

    key = f"followup_{clean_stage}_photo"
    norm_path = rel_path.replace("\\", "/")
    existing = (await db.execute(select(AppSetting).where(AppSetting.key == key))).scalar_one_or_none()
    if existing:
        existing.value = norm_path
    else:
        db.add(AppSetting(key=key, value=norm_path))
    await db.commit()

    return {"status": "ok", "stage": clean_stage, "photo_path": norm_path}


@router.post("/system/followup-run-now")
async def run_followup_now(
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Chạy kiểm tra và gửi ngay 1 lượt Follow-up"""
    from app.services.followup_service import followup_service
    sent = await followup_service.run_followups(db, force=True)
    sent_today = await followup_service.count_today_followups(db)
    queued_count = await followup_service.count_queued_followups(db)
    return {"sent_now": sent, "sent_today": sent_today, "queued_count": queued_count}


@router.get("/system/comment-settings")
async def get_comment_settings(db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    from app.services.comment_service import comment_service
    cfg = await comment_service.get_settings(db)
    history = await comment_service.get_history(db, limit=25)
    return {**cfg, "history": history}


@router.put("/system/comment-settings")
async def update_comment_settings(body: dict, db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    from app.services.comment_service import comment_service
    saved = await comment_service.save_settings(
        db,
        enabled=bool(body.get("enabled", False)),
        facebook_token=body.get("facebook_token"),
    )
    return {**saved, "message": "Đã lưu cấu hình trả lời bình luận Facebook"}


@router.get("/system/comment-check-permissions")
async def check_comment_permissions(db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    from app.services.comment_service import comment_service
    return await comment_service.check_facebook_permissions(db)


@router.get("/logs")
async def get_logs(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    level: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    stmt = select(SystemLog).order_by(desc(SystemLog.created_at))
    if level:
        stmt = stmt.where(SystemLog.level == level)
    stmt = stmt.offset((page - 1) * limit).limit(limit)
    result = await db.execute(stmt)
    logs = result.scalars().all()
    return [
        {
            "id": l.id,
            "level": l.level,
            "component": l.component,
            "message": l.message,
            "conversation_id": l.conversation_id,
            "created_at": l.created_at,
        }
        for l in logs
    ]
