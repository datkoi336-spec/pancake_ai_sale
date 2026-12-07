"""
Main FastAPI Application - Pancake AI Sale
Điểm khởi động chính của hệ thống
"""
import logging
import logging.handlers
import sys
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse

# Thêm thư mục gốc vào path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import get_settings
from app.database import init_db, close_db
from app.license import verify_license, _PUBLIC_KEY_B64

_EXPECTED_PUB = "PEtySk9WG22QeFbQ7qzKVwPwICy7SANdi/BkOG5OUX4="

# Cấu hình logging
def setup_logging():
    os.makedirs("logs", exist_ok=True)
    handlers = [
        logging.StreamHandler(sys.stdout),
        logging.handlers.TimedRotatingFileHandler(
            "logs/pancake_ai_sale.log",
            when="midnight",
            backupCount=30,
            encoding="utf-8",
        ),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )
    # Giảm noise từ httpx
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

setup_logging()
logger = logging.getLogger(__name__)
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Khởi động và dọn dẹp khi tắt"""
    logger.info(f"🚀 Khởi động {settings.APP_NAME} v{settings.APP_VERSION}")

    # Kiểm tra License Key & toàn vẹn Public Key & Mã nguồn
    from integrity import verify_integrity_manifest
    int_ok, int_msg = verify_integrity_manifest()
    if not int_ok:
        raise RuntimeError(f"Code integrity check failed: {int_msg}")
    if _PUBLIC_KEY_B64 != _EXPECTED_PUB:
        raise RuntimeError("License module integrity check failed")
    lic_ok, lic_msg, _ = verify_license(settings.LICENSE_KEY)
    app.state.licensed = lic_ok
    if not lic_ok:
        logger.warning(f"🔒 {lic_msg} (Hệ thống đang khóa, vui lòng nhập key trên giao diện)")
    else:
        logger.info(f"🔑 {lic_msg}")

    # Khởi tạo database
    await init_db()

    # Kiểm tra cấu hình
    missing = settings.get_missing_configs()
    if missing:
        logger.warning(f"⚠️ Các cấu hình chưa đặt: {', '.join(missing)}")
        logger.warning("Hệ thống sẽ chạy nhưng các tính năng liên quan sẽ bị giới hạn")

    # Khởi động polling worker nếu đã có key và không dùng webhook
    if lic_ok and not settings.USE_WEBHOOK and settings.is_pancake_configured:
        from app.workers.polling_worker import polling_worker
        await polling_worker.start()
        logger.info("🔄 Polling worker đã khởi động")

    logger.info(f"✅ Hệ thống sẵn sàng tại http://{settings.HOST}:{settings.PORT}")
    logger.info(f"📊 Dashboard: http://localhost:{settings.PORT}/dashboard")

    yield

    # Dọn dẹp
    logger.info("🛑 Đang tắt hệ thống...")
    if not settings.USE_WEBHOOK:
        from app.workers.polling_worker import polling_worker
        await polling_worker.stop()

    from app.services.pancake_inbox import pancake_inbox
    from app.services.telegram_service import telegram_service
    from app.services.pancake_pos import pancake_pos
    await pancake_inbox.close()
    await telegram_service.close()
    await pancake_pos.close()
    await close_db()
    logger.info("👋 Hệ thống đã tắt")


# Tạo FastAPI app
app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="Hệ thống AI Tư vấn & Chốt Khách tự động - Pancake Inbox",
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url=None,
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def license_guard_middleware(request: Request, call_next):
    path = request.url.path
    if (
        path.startswith("/api/")
        and not path.startswith("/api/license/")
    ) or path.startswith("/webhook"):
        if not getattr(app.state, "licensed", False):
            ok, msg, _ = verify_license(settings.LICENSE_KEY)
            app.state.licensed = ok
            if not ok:
                return JSONResponse(status_code=403, content={"detail": msg, "license_required": True})
    return await call_next(request)

# Import và đăng ký routes
from app.api.webhook import router as webhook_router
from app.api.dashboard_api import router as dashboard_router

app.include_router(webhook_router)
app.include_router(dashboard_router)


# ── Dashboard HTML ────────────────────────────────────────────────────────────
@app.get("/logo.jpg")
@app.get("/favicon.ico")
async def app_logo():
    """Serve app logo & favicon"""
    logo_path = os.path.join(os.path.dirname(__file__), "dashboard", "logo.jpg")
    if os.path.exists(logo_path):
        return FileResponse(logo_path, media_type="image/jpeg")
    return JSONResponse(status_code=404, content={"detail": "Logo not found"})


@app.get("/", response_class=HTMLResponse)
@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard():
    """Serve dashboard HTML"""
    dashboard_path = os.path.join(os.path.dirname(__file__), "dashboard", "index.html")
    if os.path.exists(dashboard_path):
        with open(dashboard_path, encoding="utf-8") as f:
            return HTMLResponse(f.read())
    return HTMLResponse("""
    <html><body>
    <h2>⚠️ Dashboard chưa được tạo</h2>
    <p>File app/dashboard/index.html không tìm thấy</p>
    <p><a href="/docs">API Docs</a></p>
    </body></html>
    """)


# ── Health check ──────────────────────────────────────────────────────────────
@app.get("/health")
async def health_check():
    from updater_core import BASE_DIR, get_local_version
    missing = settings.get_missing_configs()
    return {
        "status": "ok",
        "version": get_local_version(BASE_DIR) or settings.APP_VERSION,
        "configured": len(missing) == 0,
        "missing_configs": missing,
        "ai_enabled_global": settings.AI_ENABLED_GLOBAL,
    }


# ── Global error handler ──────────────────────────────────────────────────────
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "Lỗi hệ thống nội bộ. Vui lòng kiểm tra logs."},
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=settings.DEBUG,
        log_level="info",
    )
