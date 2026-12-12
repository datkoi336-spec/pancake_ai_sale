"""
Cấu hình hệ thống Pancake AI Sale
Đọc từ file .env - không hardcode bất kỳ secret nào
"""
import json
import os
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Optional
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


AI_PROVIDERS_FILE = Path(__file__).resolve().parent.parent / "data" / "ai_providers.json"

AI_PROVIDER_PRESETS: list[dict] = [
    {
        "key": "gemini",
        "name": "Google AI Studio (Gemini Free)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "model": "gemini-3.5-flash-lite",
        "signup_url": "https://aistudio.google.com/apikey",
    },
    {
        "key": "groq",
        "name": "Groq (Free - Siêu nhanh)",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "openai/gpt-oss-120b",
        "signup_url": "https://console.groq.com/keys",
    },
    {
        "key": "mistral",
        "name": "Mistral AI (Free Experiment)",
        "base_url": "https://api.mistral.ai/v1",
        "model": "mistral-small-latest",
        "signup_url": "https://console.mistral.ai/",
    },
    {
        "key": "cerebras",
        "name": "Cerebras (Free ~1M tok/ngày)",
        "base_url": "https://api.cerebras.ai/v1",
        "model": "gpt-oss-120b",
        "signup_url": "https://cloud.cerebras.ai/",
    },
    {
        "key": "nvidia",
        "name": "NVIDIA NIM (Free Dev)",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "model": "meta/llama-3.3-70b-instruct",
        "signup_url": "https://build.nvidia.com",
    },
    {
        "key": "openrouter",
        "name": "OpenRouter (:free)",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "openrouter/auto",
        "signup_url": "https://openrouter.ai/keys",
    },
    {
        "key": "github",
        "name": "GitHub Models (Free)",
        "base_url": "https://models.github.ai/inference",
        "model": "openai/gpt-4o-mini",
        "signup_url": "https://github.com/settings/tokens",
    },
]


def mask_api_key(key: str) -> str:
    """Che bớt API key khi hiển thị ra Dashboard."""
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) >= 10:
        return f"{k[:4]}...{k[-4:]}"
    return "****"


def load_fallback_providers(path: Optional[Path] = None) -> list[dict]:
    """Đọc danh sách nguồn AI dự phòng từ file JSON."""
    target = path or AI_PROVIDERS_FILE
    if not target.exists():
        return []
    try:
        with open(target, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    result: list[dict] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or f"prov_{idx + 1}").strip()
        result.append({
            "id": pid,
            "name": str(item.get("name") or f"Dự phòng #{idx + 1}").strip(),
            "base_url": str(item.get("base_url") or "").strip(),
            "api_key": str(item.get("api_key") or "").strip(),
            "model": str(item.get("model") or "").strip(),
            "enabled": bool(item.get("enabled", True)),
        })
    return result


def save_fallback_providers(providers: list[dict], path: Optional[Path] = None) -> list[dict]:
    """Lưu danh sách nguồn AI dự phòng ra JSON (giữ nguyên api_key cũ nếu để trống)."""
    target = path or AI_PROVIDERS_FILE
    existing_by_id = {p["id"]: p.get("api_key", "") for p in load_fallback_providers(target)}
    cleaned: list[dict] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(providers or []):
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        if not pid or pid in seen_ids:
            pid = f"prov_{secrets.token_hex(4)}"
        seen_ids.add(pid)
        raw_key = str(item.get("api_key") or "").strip()
        api_key = raw_key if raw_key else existing_by_id.get(pid, "")
        cleaned.append({
            "id": pid,
            "name": str(item.get("name") or f"Dự phòng #{idx + 1}").strip(),
            "base_url": str(item.get("base_url") or "").strip(),
            "api_key": api_key,
            "model": str(item.get("model") or "").strip(),
            "enabled": bool(item.get("enabled", True)),
        })
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8") as f:
        json.dump(cleaned, f, ensure_ascii=False, indent=2)
    return cleaned


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── App ──────────────────────────────────────────────────────────────
    APP_NAME: str = "Pancake AI Sale"
    APP_VERSION: str = "1.1.9"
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
    # Thời gian chờ trước khi AI tiếp quản (giây) - mặc định 3s
    STAFF_TAKEOVER_TIMEOUT: int = 3
    # Polling interval khi không dùng webhook (giây)
    POLLING_INTERVAL: int = 3
    # Số tin nhắn lịch sử tối đa đưa vào context AI
    MAX_HISTORY_MESSAGES: int = 5

    # ── Rate limiting ────────────────────────────────────────────────────
    # Khoảng cách tối thiểu giữa 2 tin nhắn AI cùng conversation (giây)
    MIN_REPLY_INTERVAL: int = 2
    # Số tin nhắn AI tối đa mỗi phút
    MAX_AI_MESSAGES_PER_MINUTE: int = 60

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

    def get_ai_providers(self) -> list[dict]:
        """Trả về toàn bộ nguồn AI đang bật (chính từ .env + dự phòng từ JSON), bỏ trùng."""
        providers: list[dict] = []
        seen: set[tuple[str, str, str]] = set()

        primary_base = (self.OPENAI_BASE_URL or "").strip()
        primary_model = (self.OPENAI_MODEL or "gpt-4o-mini").strip()
        for idx, k in enumerate(self.get_openai_api_keys()):
            sig = (primary_base.rstrip("/").lower(), k, primary_model)
            if sig not in seen:
                seen.add(sig)
                providers.append({
                    "id": f"primary_{idx + 1}",
                    "name": f"Chính #{idx + 1}",
                    "base_url": primary_base,
                    "api_key": k,
                    "model": primary_model,
                    "is_primary": True,
                    "key_index": idx,
                })

        for p in load_fallback_providers():
            if not p.get("enabled", True):
                continue
            k = (p.get("api_key") or "").strip()
            m = (p.get("model") or "").strip()
            b = (p.get("base_url") or "").strip()
            if not k or k.startswith("your_") or not m:
                continue
            sig = (b.rstrip("/").lower(), k, m)
            if sig not in seen:
                seen.add(sig)
                providers.append({
                    "id": p["id"],
                    "name": p["name"] or p["id"],
                    "base_url": b,
                    "api_key": k,
                    "model": m,
                    "is_primary": False,
                })

        return providers

    @property
    def is_openai_configured(self) -> bool:
        return bool(self.get_ai_providers())

    @property
    def is_telegram_configured(self) -> bool:
        return bool(self.TELEGRAM_BOT_TOKEN and self.TELEGRAM_STAFF_CHAT_ID)

    def get_missing_configs(self) -> list[str]:
        missing = []
        if not self.PANCAKE_PAGE_ACCESS_TOKEN:
            missing.append("PANCAKE_PAGE_ACCESS_TOKEN")
        if not self.PANCAKE_PAGE_ID:
            missing.append("PANCAKE_PAGE_ID")
        if not self.is_openai_configured:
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
