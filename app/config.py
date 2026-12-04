"""
Cấu hình hệ thống Pancake AI Sale
Đọc từ file .env - không hardcode bất kỳ secret nào
"""
import os
from functools import lru_cache
from typing import Optional
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── App ──────────────────────────────────────────────────────────────
    APP_NAME: str = "Pancake AI Sale"
    APP_VERSION: str = "1.0.4"
    DEBUG: bool = False

    @field_validator("DEBUG", mode="before")
    @classmethod
    def _parse_debug(cls, v):
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in ("true", "1", "yes", "on", "debug")
        return False
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    SECRET_KEY: str = "CHANGE_ME_BEFORE_PRODUCTION"
    LICENSE_KEY: str = ""

    # ── Database ─────────────────────────────────────────────────────────
    DATABASE_URL: str = "sqlite:///./pancake_ai_sale.db"

    # ── Pancake Pages API (tối đa 3 Fanpage) ─────────────────────────────
    # Lấy từ: pages.fm → Cài đặt → Công cụ → Public API access token
    PANCAKE_PAGE_ACCESS_TOKEN: str = ""
    PANCAKE_PAGE_ID: str = ""
    PANCAKE_PAGE_ACCESS_TOKEN_2: str = ""
    PANCAKE_PAGE_ID_2: str = ""
    PANCAKE_PAGE_ACCESS_TOKEN_3: str = ""
    PANCAKE_PAGE_ID_3: str = ""
    PANCAKE_PAGES_API_BASE: str = "https://pages.fm/api/public_api/v1"

    # ── Pancake POS API ───────────────────────────────────────────────────
    # Lấy từ: pos.pages.fm → Cấu hình → Nâng cao → Webhook/API → API Key
    PANCAKE_POS_API_KEY: str = ""
    PANCAKE_POS_SHOP_ID: str = ""
    PANCAKE_POS_API_BASE: str = "https://pos.pages.fm/api/v1"

    # ── Webhook bảo mật ──────────────────────────────────────────────────
    PANCAKE_WEBHOOK_SECRET: str = ""
    FACEBOOK_PAGE_ACCESS_TOKEN: str = ""

    # ── OpenAI / Gemini (OpenAI-compatible) ──────────────────────────────
    # Lấy từ: platform.openai.com hoặc aistudio.google.com/apikey
    OPENAI_API_KEY: str = ""
    OPENAI_API_KEYS: str = ""  # Danh sách key dự phòng, phân cách bằng dấu phẩy
    OPENAI_BASE_URL: str = ""  # Để trống = OpenAI; Gemini = https://generativelanguage.googleapis.com/v1beta/openai/
    OPENAI_MODEL: str = "gpt-4o-mini"
    OPENAI_MAX_TOKENS: int = 500
    OPENAI_TEMPERATURE: float = 0.7

    # ── Telegram ─────────────────────────────────────────────────────────
    # Bot Token lấy từ @BotFather trên Telegram
    TELEGRAM_BOT_TOKEN: str = ""
    # Chat ID của nhóm nhân viên (âm nếu là group)
    TELEGRAM_STAFF_CHAT_ID: str = ""

    # ── Logic nhân viên ──────────────────────────────────────────────────
    # Thời gian chờ trước khi AI tiếp quản (giây) - mặc định 30s
    STAFF_TAKEOVER_TIMEOUT: int = 30
    # Polling interval khi không dùng webhook (giây)
    POLLING_INTERVAL: int = 10
    # Số tin nhắn lịch sử tối đa đưa vào context AI
    MAX_HISTORY_MESSAGES: int = 8

    # ── Rate limiting ────────────────────────────────────────────────────
    # Khoảng cách tối thiểu giữa 2 tin nhắn AI cùng conversation (giây)
    MIN_REPLY_INTERVAL: int = 2
    # Số tin nhắn AI tối đa mỗi phút
    MAX_AI_MESSAGES_PER_MINUTE: int = 10

    # ── Dashboard ────────────────────────────────────────────────────────
    DASHBOARD_USERNAME: str = "admin"
    DASHBOARD_PASSWORD: str = "CHANGE_ME"

    # ── Tính năng ────────────────────────────────────────────────────────
    AI_ENABLED_GLOBAL: bool = True
    USE_WEBHOOK: bool = True  # False = dùng polling
    FORCE_LAO_ONLY: bool = True  # True = AI chỉ nhắn bằng chữ Lào

    def get_pancake_pages(self) -> list[tuple[str, str]]:
        """Trả về danh sách (page_id, access_token) hợp lệ (tối đa 3 Page)."""
        raw_pairs = [
            (self.PANCAKE_PAGE_ID, self.PANCAKE_PAGE_ACCESS_TOKEN),
            (self.PANCAKE_PAGE_ID_2, self.PANCAKE_PAGE_ACCESS_TOKEN_2),
            (self.PANCAKE_PAGE_ID_3, self.PANCAKE_PAGE_ACCESS_TOKEN_3),
        ]
        pages: list[tuple[str, str]] = []
        seen: set[str] = set()
        for pid, tok in raw_pairs:
            p = (pid or "").strip()
            t = (tok or "").strip()
            if p and t and not p.startswith("your_") and not t.startswith("your_") and p not in seen:
                seen.add(p)
                pages.append((p, t))
        return pages

    @property
    def is_pancake_configured(self) -> bool:
        return bool(self.get_pancake_pages())

    def get_openai_api_keys(self) -> list[str]:
        """Trả về danh sách API Key AI hợp lệ (chính + dự phòng, bỏ trùng)."""
        raw_items = [self.OPENAI_API_KEY] + (self.OPENAI_API_KEYS or "").replace("\n", ",").split(",")
        keys: list[str] = []
        seen: set[str] = set()
        for k in raw_items:
            clean = (k or "").strip()
            if clean and not clean.startswith("your_") and clean not in seen:
                seen.add(clean)
                keys.append(clean)
        return keys

    @property
    def is_openai_configured(self) -> bool:
        return bool(self.get_openai_api_keys())

    @property
    def is_telegram_configured(self) -> bool:
        return bool(self.TELEGRAM_BOT_TOKEN and self.TELEGRAM_STAFF_CHAT_ID)

    def get_missing_configs(self) -> list[str]:
        missing = []
        if not self.PANCAKE_PAGE_ACCESS_TOKEN:
            missing.append("PANCAKE_PAGE_ACCESS_TOKEN")
        if not self.PANCAKE_PAGE_ID:
            missing.append("PANCAKE_PAGE_ID")
        if not self.OPENAI_API_KEY:
            missing.append("OPENAI_API_KEY")
        if not self.TELEGRAM_BOT_TOKEN:
            missing.append("TELEGRAM_BOT_TOKEN")
        if not self.TELEGRAM_STAFF_CHAT_ID:
            missing.append("TELEGRAM_STAFF_CHAT_ID")
        if self.SECRET_KEY == "CHANGE_ME_BEFORE_PRODUCTION":
            missing.append("SECRET_KEY (bảo mật)")
        if self.DASHBOARD_PASSWORD == "CHANGE_ME":
            missing.append("DASHBOARD_PASSWORD (bảo mật)")
        return missing


@lru_cache()
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache():
    """Dùng trong tests để reset cache"""
    get_settings.cache_clear()
