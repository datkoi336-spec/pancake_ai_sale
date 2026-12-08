"""
Kết nối và khởi tạo database SQLite/PostgreSQL
Dùng SQLAlchemy async
"""
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool, StaticPool
from app.config import get_settings
import logging

logger = logging.getLogger(__name__)
settings = get_settings()


def _make_async_url(url: str) -> str:
    """Chuyển đổi URL sync sang async"""
    if url.startswith("sqlite:///"):
        return url.replace("sqlite:///", "sqlite+aiosqlite:///", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+asyncpg://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+asyncpg://", 1)
    return url


ASYNC_DATABASE_URL = _make_async_url(settings.DATABASE_URL)

# Cấu hình engine
engine_kwargs = {}
if "sqlite" in ASYNC_DATABASE_URL:
    if ":memory:" in ASYNC_DATABASE_URL:
        engine_kwargs = {
            "connect_args": {"check_same_thread": False},
            "poolclass": StaticPool,
        }
    else:
        engine_kwargs = {
            "connect_args": {"check_same_thread": False, "timeout": 30},
            "poolclass": NullPool,
        }

engine = create_async_engine(
    ASYNC_DATABASE_URL,
    echo=settings.DEBUG,
    **engine_kwargs,
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    """Dependency cho FastAPI"""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def init_db():
    """Tạo tất cả bảng nếu chưa có và migrate cột mới an toàn"""
    from sqlalchemy import text
    from app.models import conversation, product, order, staff, system_log  # noqa
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if "sqlite" in ASYNC_DATABASE_URL:
            if ":memory:" not in ASYNC_DATABASE_URL:
                await conn.execute(text("PRAGMA journal_mode=WAL"))
                await conn.execute(text("PRAGMA synchronous=NORMAL"))
                await conn.execute(text("PRAGMA busy_timeout=15000"))
            res = await conn.execute(text("PRAGMA table_info(products)"))
            cols = {row[1] for row in res.fetchall()}
            if "code" not in cols:
                await conn.execute(text("ALTER TABLE products ADD COLUMN code VARCHAR(100)"))
            if "auto_reply_template" not in cols:
                await conn.execute(text("ALTER TABLE products ADD COLUMN auto_reply_template TEXT"))

            conv_res = await conn.execute(text("PRAGMA table_info(conversations)"))
            conv_cols = {row[1] for row in conv_res.fetchall()}
            if "last_followup_at" not in conv_cols:
                await conn.execute(text("ALTER TABLE conversations ADD COLUMN last_followup_at DATETIME"))
            if "first_customer_message_at" not in conv_cols:
                await conn.execute(text("ALTER TABLE conversations ADD COLUMN first_customer_message_at DATETIME"))

            order_res = await conn.execute(text("PRAGMA table_info(orders)"))
            order_cols = {row[1] for row in order_res.fetchall()}
            if "product_code" not in order_cols:
                await conn.execute(text("ALTER TABLE orders ADD COLUMN product_code VARCHAR(100)"))
    logger.info("✅ Database initialized")


async def close_db():
    await engine.dispose()
    logger.info("Database connection closed")
