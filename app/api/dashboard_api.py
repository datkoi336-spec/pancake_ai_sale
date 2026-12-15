"""
API Routes: Dashboard REST API
"""
import asyncio
import csv
import hashlib
import hmac
import io
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, File, Form
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc, or_
import secrets
from app.database import get_db
from app.config import (
    get_settings,
    AI_PROVIDER_PRESETS,
    load_fallback_providers,
    save_fallback_providers,
    mask_api_key,
)
from app.models.conversation import Conversation, ConversationStatus, Message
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


# Khóa bảo vệ phần cấu hình AI & Nguồn AI dự phòng (chỉ giữ trong RAM phiên hiện tại)
_AI_ADMIN_PASSWORD_SHA256 = "20ea62f254da740a3f30341753c3cfdc03b20e59473e5e3a91624dd7f9401584"
_AI_ADMIN_UNLOCK_TOKENS: set[str] = set()


def _is_ai_admin_unlocked(request: Request) -> bool:
    token = (request.headers.get("X-AI-Admin-Token") or "").strip()
    return bool(token and token in _AI_ADMIN_UNLOCK_TOKENS)


def verify_ai_admin_token(request: Request) -> str:
    if not _is_ai_admin_unlocked(request):
        raise HTTPException(403, "Cần nhập mật khẩu quản trị để mở khóa cấu hình AI")
    return "unlocked"


@router.post("/system/ai-admin-unlock")
async def unlock_ai_admin_section(body: dict, _=Depends(verify_auth)):
    """Xác thực mật khẩu quản trị để mở khóa cấu hình AI cho phiên hiện tại."""
    pwd = str((body or {}).get("password") or "")
    digest = hashlib.sha256(pwd.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(digest, _AI_ADMIN_PASSWORD_SHA256):
        raise HTTPException(403, "Mật khẩu không đúng")
    token = secrets.token_hex(24)
    if len(_AI_ADMIN_UNLOCK_TOKENS) >= 50:
        _AI_ADMIN_UNLOCK_TOKENS.clear()
    _AI_ADMIN_UNLOCK_TOKENS.add(token)
    return {"unlocked": True, "token": token}


@router.post("/system/ai-admin-lock")
async def lock_ai_admin_section(request: Request, _=Depends(verify_auth)):
    """Khóa lại phần cấu hình AI ngay lập tức."""
    token = (request.headers.get("X-AI-Admin-Token") or "").strip()
    _AI_ADMIN_UNLOCK_TOKENS.discard(token)
    return {"unlocked": False}


# ── Stats ────────────────────────────────────────────────────────────────────
@router.get("/stats")
async def get_stats(db: AsyncSession = Depends(get_db), _=Depends(verify_auth)):
    return await conversation_service.get_stats(db)


@router.get("/stats/orders-by-code")
async def get_orders_by_code(
    today_only: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """
    Thống kê chính xác 100% các mã sản phẩm ĐÃ CHỐT ĐƠN (khớp đúng số ĐÃ CHỐT ĐƠN trên Tổng quan).
    Tối ưu truy vấn gộp (0 N+1, 0 token AI) → chạy tức thì (<30ms).
    """
    from app.models.order import OrderStatus

    today_start = conversation_service.get_today_start_utc() if today_only else None

    # 1. Lấy đúng danh sách đơn đã chốt (khớp 100% với thẻ ĐÃ CHỐT ĐƠN)
    order_stmt = select(Order).where(Order.status != OrderStatus.CANCELLED)
    if today_start is not None:
        order_stmt = order_stmt.where(Order.created_at >= today_start)
    orders = (await db.execute(order_stmt)).scalars().all()
    if not orders:
        return {"today_only": today_only, "total_orders": 0, "items": []}

    # 2. Nạp danh mục mã SP 1 lần vào RAM
    prod_rows = (
        await db.execute(select(Product.code, Product.name).where(Product.code.is_not(None)))
    ).all()
    code_to_name = {
        (c or "").strip().upper(): (n or "")
        for c, n in prod_rows
        if (c or "").strip()
    }
    known_codes_sorted = sorted(code_to_name.keys(), key=len, reverse=True)

    # 3. Với các đơn chưa có product_code, giải mã 1 lượt từ CONTENT bài quảng cáo của hội thoại tương ứng
    need_conv_ids = list({o.conversation_id for o in orders if not (o.product_code or "").strip() and o.conversation_id})
    conv_resolved_code: dict[int, str] = {}
    if need_conv_ids:
        ad_stmt = (
            select(Message.conversation_id, Message.content, Message.raw_payload)
            .where(Message.conversation_id.in_(need_conv_ids))
            .order_by(Message.created_at.desc(), Message.id.desc())
        )
        for cid, h_content, h_raw in (await db.execute(ad_stmt)).all():
            if cid in conv_resolved_code:
                continue
            is_ad_msg = (
                (h_content and h_content.startswith("[Quảng cáo/Đính kèm]:"))
                or (h_raw and ("ad_id" in h_raw or "post_attachments" in h_raw))
            )
            if not is_ad_msg:
                continue
            post_content = conversation_service._extract_post_content(h_raw, h_content or "")
            if not post_content:
                continue
            cands = product_service.extract_all_candidate_codes("", post_content)
            matched_code = next((c for c in cands if c in code_to_name), None)
            if not matched_code:
                upper_post = post_content.upper()
                for kc in known_codes_sorted:
                    if len(kc) >= 2 and re.search(rf"(?<![A-Z0-9]){re.escape(kc)}(?![A-Z0-9])", upper_post):
                        matched_code = kc
                        break
            if not matched_code and cands:
                matched_code = cands[0]
            if matched_code:
                conv_resolved_code[cid] = matched_code

    # 4. Đếm chính xác theo từng mã sản phẩm trên đúng các đơn đã chốt
    counts: dict[str, int] = {}
    dirty = False
    for o in orders:
        code = (o.product_code or "").strip().upper()
        if not code and o.conversation_id in conv_resolved_code:
            code = conv_resolved_code[o.conversation_id]
            o.product_code = code
            dirty = True
        label = code or "Chưa rõ mã"
        counts[label] = counts.get(label, 0) + 1

    if dirty:
        await db.commit()

    total_orders = sum(counts.values())
    sorted_items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    items = [
        {
            "code": code,
            "name": code_to_name.get(code, ""),
            "orders": cnt,
            "percent": round((cnt / total_orders) * 100, 1) if total_orders > 0 else 0.0,
        }
        for code, cnt in sorted_items
    ]
    return {
        "today_only": today_only,
        "total_orders": total_orders,
        "items": items,
    }


# ── Conversations ─────────────────────────────────────────────────────────────
@router.get("/conversations")
async def list_conversations(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    status: Optional[str] = None,
    search: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    stmt = select(Conversation).order_by(desc(Conversation.updated_at))
    if status:
        stmt = stmt.where(Conversation.status == status)
    if search and search.strip():
        kw = f"%{search.strip()}%"
        stmt = stmt.where(
            or_(
                Conversation.customer_name.ilike(kw),
                Conversation.customer_phone.ilike(kw),
                Conversation.pancake_conversation_id.ilike(kw),
            )
        )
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


@router.get("/conversations/{conversation_id}/messages")
async def get_conversation_messages(
    conversation_id: str,
    limit: int = Query(60, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Lấy lịch sử tin nhắn của một hội thoại để xem trực tiếp trên Dashboard"""
    conv = (
        await db.execute(
            select(Conversation).where(Conversation.pancake_conversation_id == conversation_id)
        )
    ).scalar_one_or_none()
    if not conv:
        raise HTTPException(404, "Không tìm thấy hội thoại")

    msg_stmt = (
        select(Message)
        .where(Message.conversation_id == conv.id)
        .order_by(desc(Message.created_at), desc(Message.id))
        .limit(limit)
    )
    msgs = list(reversed((await db.execute(msg_stmt)).scalars().all()))
    return {
        "conversation": {
            "pancake_conversation_id": conv.pancake_conversation_id,
            "customer_name": conv.customer_name,
            "customer_phone": conv.customer_phone,
            "status": conv.status,
            "ai_enabled": conv.ai_enabled,
            "detected_language": conv.detected_language,
        },
        "messages": [
            {
                "id": m.id,
                "sender": m.sender.value if hasattr(m.sender, "value") else str(m.sender),
                "content": m.content,
                "processed": m.processed,
                "created_at": m.created_at,
            }
            for m in msgs
        ],
    }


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
    today_only: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    stmt = select(Order)
    if today_only:
        stmt = stmt.where(Order.created_at >= conversation_service.get_today_start_utc())
    stmt = stmt.order_by(desc(Order.created_at)).offset((page - 1) * limit).limit(limit)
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


@router.get("/orders/export-csv")
async def export_orders_csv(
    today_only: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Xuất danh sách đơn hàng ra file CSV (UTF-8 BOM mở chuẩn bằng Excel)"""
    stmt = select(Order)
    if today_only:
        stmt = stmt.where(Order.created_at >= conversation_service.get_today_start_utc())
    stmt = stmt.order_by(desc(Order.created_at))
    orders = (await db.execute(stmt)).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Khách hàng", "SĐT", "Địa chỉ", "Tổng tiền", "Phí ship", "Trạng thái", "Telegram", "Thời gian (UTC+7)"])
    for o in orders:
        ts_str = ""
        if o.created_at:
            ts_str = (o.created_at + timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S")
        writer.writerow([
            o.id,
            o.customer_name or "",
            o.customer_phone or "",
            o.customer_address or "",
            o.total_amount or 0,
            o.shipping_fee or 0,
            o.status.value if hasattr(o.status, "value") else str(o.status),
            "Đã gửi" if o.telegram_notified else "Chưa",
            ts_str,
        ])

    today_label = (datetime.utcnow() + timedelta(hours=7)).strftime("%Y-%m-%d")
    filename = f"don-hang-{today_label}.csv" if today_only else f"don-hang-tat-ca-{today_label}.csv"
    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return StreamingResponse(
        iter([csv_bytes]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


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
async def get_system_config(request: Request, _=Depends(verify_auth)):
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
    ai_unlocked = _is_ai_admin_unlocked(request)

    return {
        "secret_key": "" if sec == "CHANGE_ME_BEFORE_PRODUCTION" else sec,
        "pancake_page_access_token": "" if tok.startswith("your_") else tok,
        "pancake_page_id": "" if pid.startswith("your_") else pid,
        "pancake_page_access_token_2": "" if tok2.startswith("your_") else tok2,
        "pancake_page_id_2": "" if pid2.startswith("your_") else pid2,
        "pancake_page_access_token_3": "" if tok3.startswith("your_") else tok3,
        "pancake_page_id_3": "" if pid3.startswith("your_") else pid3,
        "openai_base_url": (settings.OPENAI_BASE_URL or "") if ai_unlocked else "",
        "openai_model": (settings.OPENAI_MODEL or "") if ai_unlocked else "",
        "ai_admin_unlocked": ai_unlocked,
        "has_openai_key": bool(settings.is_openai_configured),
        "openai_keys_count": len(settings.get_openai_api_keys()),
        "ai_providers_count": len(settings.get_ai_providers()),
        "fallback_providers_count": len([p for p in load_fallback_providers() if p.get("enabled", True)]),
        "telegram_staff_chat_id": settings.TELEGRAM_STAFF_CHAT_ID or "",
        "has_telegram_token": bool(settings.TELEGRAM_BOT_TOKEN and not settings.TELEGRAM_BOT_TOKEN.startswith("your_")),
        "needs_setup": needs_setup,
        "machine_id": get_machine_id(),
    }


@router.post("/system/ai-telegram-config")
async def save_ai_telegram_config(
    data: dict,
    _=Depends(verify_auth),
    _admin=Depends(verify_ai_admin_token),
):
    """Cập nhật cấu hình Gemini/OpenAI API Key & Telegram trực tiếp từ Dashboard vào .env."""
    updates: dict[str, str] = {}

    if "openai_api_key" in data and (data.get("openai_api_key") or "").strip():
        updates["OPENAI_API_KEY"] = data["openai_api_key"].strip()
    if "openai_api_keys" in data and data.get("openai_api_keys") is not None:
        raw_keys = str(data.get("openai_api_keys") or "").strip()
        if raw_keys:
            updates["OPENAI_API_KEYS"] = ",".join(
                k.strip() for k in raw_keys.replace("\n", ",").split(",") if k.strip()
            )
    if "openai_base_url" in data and data.get("openai_base_url") is not None:
        updates["OPENAI_BASE_URL"] = str(data.get("openai_base_url") or "").strip()
    if "openai_model" in data and (data.get("openai_model") or "").strip():
        updates["OPENAI_MODEL"] = str(data.get("openai_model") or "").strip()
    if "telegram_bot_token" in data and (data.get("telegram_bot_token") or "").strip():
        updates["TELEGRAM_BOT_TOKEN"] = str(data.get("telegram_bot_token") or "").strip()
    if "telegram_staff_chat_id" in data and data.get("telegram_staff_chat_id") is not None:
        updates["TELEGRAM_STAFF_CHAT_ID"] = str(data.get("telegram_staff_chat_id") or "").strip()

    if not updates:
        raise HTTPException(400, "Không có thông tin mới nào để cập nhật")

    _update_env_values(updates)
    for k, v in updates.items():
        os.environ[k] = v
        setattr(settings, k, v)
    get_settings.cache_clear()

    # Reset client & cooldown cache để áp dụng key mới ngay lập tức
    ai_engine.reset_clients()

    return {
        "success": True,
        "message": f"Đã lưu cấu hình AI & Telegram ({len(settings.get_ai_providers())} nguồn AI) và áp dụng ngay!",
        "openai_keys_count": len(settings.get_openai_api_keys()),
        "ai_providers_count": len(settings.get_ai_providers()),
        "has_telegram_token": bool(settings.TELEGRAM_BOT_TOKEN and not settings.TELEGRAM_BOT_TOKEN.startswith("your_")),
    }


def _masked_provider_dict(p: dict) -> dict:
    raw_key = (p.get("api_key") or "").strip()
    runtime = ai_engine.get_provider_runtime_status(p)
    return {
        "id": p.get("id", ""),
        "name": p.get("name", ""),
        "base_url": p.get("base_url", ""),
        "model": p.get("model", ""),
        "enabled": bool(p.get("enabled", True)),
        "has_key": bool(raw_key and not raw_key.startswith("your_")),
        "api_key_masked": mask_api_key(raw_key),
        **runtime,
    }


@router.get("/system/ai-providers")
async def get_ai_providers_config(_=Depends(verify_auth), _admin=Depends(verify_ai_admin_token)):
    """Lấy nguồn AI chính (.env), danh sách nguồn dự phòng (ẩn key) và preset miễn phí."""
    primary_keys = settings.get_openai_api_keys()
    primary_obj = {
        "id": "primary",
        "name": f"Nguồn chính (.env — {len(primary_keys)} key)" if primary_keys else "Nguồn chính (.env — chưa cài)",
        "base_url": (settings.OPENAI_BASE_URL or "").strip(),
        "model": (settings.OPENAI_MODEL or "").strip(),
        "api_key": primary_keys[0] if primary_keys else "",
        "enabled": bool(primary_keys),
    }
    raw_fallbacks = load_fallback_providers()
    masked_fallbacks = [_masked_provider_dict(p) for p in raw_fallbacks]
    return {
        "primary": _masked_provider_dict(primary_obj),
        "providers": masked_fallbacks,
        "total_active": len(settings.get_ai_providers()),
        "presets": AI_PROVIDER_PRESETS,
    }


@router.put("/system/ai-providers")
async def update_ai_providers_config(
    body: dict,
    _=Depends(verify_auth),
    _admin=Depends(verify_ai_admin_token),
):
    """Lưu danh sách nguồn AI dự phòng & tự xoay vòng vào data/ai_providers.json."""
    incoming = body.get("providers")
    if not isinstance(incoming, list):
        raise HTTPException(400, "Trường 'providers' phải là một danh sách")

    existing_keys = {p["id"]: p.get("api_key", "") for p in load_fallback_providers()}
    for idx, item in enumerate(incoming):
        if not isinstance(item, dict):
            raise HTTPException(400, f"Dòng #{idx + 1} không hợp lệ")
        pid = str(item.get("id") or "").strip()
        raw_key = str(item.get("api_key") or "").strip() or existing_keys.get(pid, "")
        model = str(item.get("model") or "").strip()
        enabled = bool(item.get("enabled", True))
        if enabled and (not raw_key or not model):
            name = str(item.get("name") or f"Dự phòng #{idx + 1}").strip()
            raise HTTPException(400, f"Nguồn '{name}' cần nhập đủ API Key và Model (hoặc bỏ tick bật).")

    saved = save_fallback_providers(incoming)
    ai_engine.reset_clients()

    masked_saved = [_masked_provider_dict(p) for p in saved]
    total_active = len(settings.get_ai_providers())
    return {
        "success": True,
        "message": f"Đã lưu {len(masked_saved)} nguồn dự phòng ({total_active} nguồn AI đang hoạt động)!",
        "providers": masked_saved,
        "total_active": total_active,
    }


@router.post("/system/ai-providers/test")
async def test_ai_providers_endpoint(
    body: Optional[dict] = None,
    _=Depends(verify_auth),
    _admin=Depends(verify_ai_admin_token),
):
    """Test kết nối trực tiếp 1 nguồn AI hoặc tất cả nguồn AI đang cấu hình."""
    payload = body or {}
    single = payload.get("provider")
    if isinstance(single, dict):
        pid = str(single.get("id") or "").strip()
        resolved = dict(single)
        if not (resolved.get("api_key") or "").strip():
            if pid == "primary" or pid.startswith("primary_"):
                keys = settings.get_openai_api_keys()
                resolved["api_key"] = keys[0] if keys else ""
                if not resolved.get("base_url"):
                    resolved["base_url"] = settings.OPENAI_BASE_URL or ""
                if not resolved.get("model"):
                    resolved["model"] = settings.OPENAI_MODEL or "gpt-4o-mini"
            else:
                stored = {p["id"]: p for p in load_fallback_providers()}
                if pid in stored:
                    resolved["api_key"] = stored[pid].get("api_key", "")
                    if not resolved.get("base_url"):
                        resolved["base_url"] = stored[pid].get("base_url", "")
                    if not resolved.get("model"):
                        resolved["model"] = stored[pid].get("model", "")
        res = await ai_engine.test_provider(resolved)
        return {"results": [res], "ok_count": 1 if res["success"] else 0, "total": 1}

    providers = settings.get_ai_providers()
    if not providers:
        return {"results": [], "ok_count": 0, "total": 0}
    results = list(await asyncio.gather(*(ai_engine.test_provider(p) for p in providers)))
    ok_count = sum(1 for r in results if r.get("success"))
    return {"results": results, "ok_count": ok_count, "total": len(results)}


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
async def system_status(
    live_check: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    """Trạng thái các dịch vụ, Follow-up & Khung giờ hoạt động (mặc định 0 token AI)."""
    from app.services.followup_service import followup_service
    from app.services.comment_service import comment_service
    from updater_core import BASE_DIR, get_local_version

    if live_check:
        pancake_status = await pancake_inbox.test_connection()
        openai_status = await ai_engine.test_connection(force=True)
        telegram_status = await telegram_service.test_connection()
    else:
        pages_cnt = len(settings.get_pancake_pages())
        pancake_status = (
            {"success": True, "message": f"✅ Đã cấu hình {pages_cnt} Fanpage"}
            if pages_cnt
            else {"success": False, "message": "⚠️ Chưa cấu hình Pancake Page Token"}
        )
        active_providers = settings.get_ai_providers()
        openai_status = (
            {"success": True, "message": f"✅ Đã cấu hình {len(active_providers)} nguồn AI (chính + dự phòng)"}
            if active_providers
            else {"success": False, "message": "⚠️ Chưa cấu hình OPENAI_API_KEY"}
        )
        telegram_status = (
            {"success": True, "message": "✅ Đã cấu hình Telegram Bot"}
            if settings.is_telegram_configured
            else {"success": False, "message": "⚠️ Chưa cấu hình Telegram"}
        )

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
        "app_version": get_local_version(BASE_DIR) or settings.APP_VERSION,
    }


@router.get("/system/update-check")
async def check_system_update(_=Depends(verify_auth)):
    """Kiểm tra phiên bản mới từ GitHub Auto Update (version.json)."""
    import asyncio
    from updater_core import BASE_DIR, get_local_version, is_newer_version, load_update_config
    from updater import fetch_remote_manifest

    current_ver = get_local_version(BASE_DIR) or settings.APP_VERSION
    cfg = load_update_config(BASE_DIR)
    version_url = (cfg.get("version_url") or "").strip()
    if not version_url:
        return {
            "current_version": current_ver,
            "latest_version": current_ver,
            "has_update": False,
            "changelog": "",
            "error": "Chưa cấu hình version_url trong update_config.json",
        }

    try:
        manifest = await asyncio.to_thread(fetch_remote_manifest, version_url, 8.0)
        latest_ver = str(manifest.get("version") or current_ver).strip()
        has_update = is_newer_version(latest_ver, current_ver)
        changelog = str(manifest.get("changelog") or manifest.get("notes") or "").strip()
        return {
            "current_version": current_ver,
            "latest_version": latest_ver,
            "has_update": has_update,
            "changelog": changelog,
            "error": None,
        }
    except Exception as e:
        logger.warning(f"Kiểm tra cập nhật thất bại: {e}")
        return {
            "current_version": current_ver,
            "latest_version": current_ver,
            "has_update": False,
            "changelog": "",
            "error": f"Không kiểm tra được phiên bản mới: {e}",
        }


@router.post("/system/update-now")
async def trigger_system_update(_=Depends(verify_auth)):
    """Kích hoạt updater.py --once (hoặc updater.pyc) chạy nền độc lập để tự động cập nhật."""
    import subprocess
    import sys
    from updater_core import BASE_DIR

    updater_script = BASE_DIR / "updater.py"
    if not updater_script.exists():
        updater_script = BASE_DIR / "updater.pyc"
    if not updater_script.exists():
        raise HTTPException(404, "Không tìm thấy updater.py hoặc updater.pyc trên máy")

    py_exe = BASE_DIR / "venv" / "Scripts" / "python.exe"
    python_bin = str(py_exe) if py_exe.exists() else sys.executable

    creation_flags = 0
    if os.name == "nt":
        creation_flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )

    try:
        subprocess.Popen(
            [python_bin, str(updater_script), "--once"],
            cwd=str(BASE_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creation_flags,
            close_fds=True,
        )
    except Exception as e:
        logger.error(f"Không thể khởi chạy updater: {e}")
        raise HTTPException(500, f"Không thể khởi chạy tiến trình cập nhật: {e}")

    return {
        "started": True,
        "message": "Đang tải và cập nhật phiên bản mới... Ứng dụng sẽ tự khởi động lại trong giây lát.",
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

    # Tự động chuyển WebP / nén ảnh > 450KB xuống JPEG <= 450KB để không vượt giới hạn 500KB của Pancake
    norm_bytes, norm_ext, _ = pancake_inbox._prepare_image_for_pancake(content, file.filename or "image.jpg")
    ext = f".{norm_ext}"

    root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    data_dir = os.path.join(root_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    rel_path = os.path.join("data", f"followup_{clean_stage}{ext}")
    abs_path = os.path.join(root_dir, rel_path)
    with open(abs_path, "wb") as f:
        f.write(norm_bytes)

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
    today_only: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    _=Depends(verify_auth),
):
    stmt = select(SystemLog).order_by(desc(SystemLog.created_at))
    if today_only:
        stmt = stmt.where(SystemLog.created_at >= conversation_service.get_today_start_utc())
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
