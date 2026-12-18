"""
AI Sale Engine - Bộ não AI bán hàng tiếng Việt và tiếng Lào
Giai đoạn 6: AI nhận diện ngôn ngữ, tư vấn, chốt khách
"""
import asyncio
import base64
import json
import logging
import re
import time
from datetime import datetime
from typing import Optional
import httpx
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.config import get_settings
from app.models.conversation import Conversation, Message, MessageSender, Language
from app.models.product import Product
from app.models.order import Order, OrderStatus

logger = logging.getLogger(__name__)
settings = get_settings()

# ── Nhận diện ngôn ngữ ──────────────────────────────────────────────────────
# Các ký tự đặc trưng tiếng Lào (Unicode Lao block: 0E80-0EFF)
LAO_CHARS = re.compile(r'[\u0E80-\u0EFF]')
# Các từ tiếng Lào thường dùng khi chat (không có Unicode)
LAO_ROMANIZED = re.compile(
    r'\b(sabaidee|khob chai|bor|ko|pen|yang|dai|mee|ao|si|ja|'
    r'laow|lao|khoy|chao|muan|kin|su|pak|viang|chan)\b',
    re.IGNORECASE,
)

# ── Từ khóa chốt khách ───────────────────────────────────────────────────────
ORDER_INTENT_VI = [
    "mình mua", "tôi mua", "em mua", "cho mình đặt", "cho tôi đặt",
    "mình đặt", "ok mua", "mình lấy", "tôi lấy", "cho mình",
    "đặt hàng", "xác nhận mua", "ship về", "giao về",
    "thanh toán", "chuyển khoản", "mua ngay", "chốt",
]
ORDER_INTENT_LAO = [
    "ao", "si ao", "khoy ao", "chao ao", "confirmed", "ok", "bor sene",
    "si su", "khoy si", "ao leuy",
]

# ── Từ khóa cần chuyển nhân viên ─────────────────────────────────────────────
ESCALATE_KEYWORDS = [
    "nhân viên", "người thật", "gặp người", "khiếu nại", "phàn nàn",
    "trả hàng", "hoàn tiền", "hủy đơn", "đổi hàng", "hàng lỗi", "bị lỗi",
    "hàng hỏng", "bị lừa", "tranh chấp", "giám đốc", "quản lý",
    "hàng bị", "bị hỏng",
    # Lào
    "khoy ja bo", "phak phon", "khu khosong", "ao keun",
]

# ── System prompt ─────────────────────────────────────────────────────────────
SYSTEM_PROMPT_VI = """Nhân viên tư vấn bán hàng thật của shop, nhắn tin Messenger tự nhiên, gần gũi như người thật.
QUY TẮC:
- Chỉ tư vấn theo đúng sản phẩm/giá của cuộc trò chuyện; KHÔNG bịa giá, màu, size, chính sách, KHÔNG tự ý giảm giá và KHÔNG tự liệt kê hay gợi ý sản phẩm khác không liên quan.
- Trả lời ngắn gọn (1-3 câu), xưng em/shop thân thiện, KHÔNG chào lại ("Chào anh/chị ...") khi đã đang nói chuyện dở; KHÔNG dùng ký tự Markdown (** * #) hay đánh số danh sách kiểu AI.
- KHÔNG tự tạo đơn; chỉ thu thập đủ: Tên, SĐT, Địa chỉ, SP, Màu, Size, Số lượng → tóm tắt xác nhận → khách OK thì kết thúc bằng [ORDER_CONFIRMED].
- Khách hủy/đổi trả/khiếu nại → [ESCALATE]."""

SYSTEM_PROMPT_LAO = """ທ່ານແມ່ນພະນັກງານຂາຍຕົວຈິງຂອງຮ້ານ ທີ່ແຊັດລົມກັບລູກຄ້າທາງ Messenger ຢ່າງເປັນທຳມະຊາດຄືຄົນແທ້ໆ.
ກົດລະບຽບ:
- ຕອບເປັນພາສາລາວແທ້ 100% (ຫ້າມປົນພາສາຫວຽດ, ຫ້າມປົນຄຳໄທເຊັ່ນ "ຈ້າ/จ้า/ค่ะ/ครับ", ຫ້າມຕົວອັກສອນແປກ). ແທນຕົວເອງວ່າ "ນ້ອງ", ເອີ້ນລູກຄ້າຢ່າງສະໜິດສະໜົມວ່າ "ລູກຄ້າ" ຫຼື "ເອື້ອຍ/ອ້າຍ", ລົງທ້າຍດ້ວຍ "ເຈົ້າ" / "ເດີ້ເຈົ້າ".
- **ຕອບສັ້ນໆ ເປັນກັນເອງ 1-3 ປະໂຫຍກຄືຄົນພິມແຊັດແທ້ໆ** (ໃຊ້ emoji ໄດ້ 1-2 ອັນພໍ). **ຫ້າມຂຽນແບບ AI ຫຼື ຂຽນເປັນບົດຄວາມ**: ຫ້າມໃຊ້ເຄື່ອງໝາຍ `**` ຫຼື `*`, ຫ້າມລຽງຂໍ້ `1️⃣ 2️⃣ 3️⃣`, ຫ້າມໂຊລະຫັດສິນຄ້າພາຍໃນເຊັ່ນ `[DMT15]`, `[D134]`, ແລະ **ຫ້າມທັກ "ສະບາຍດີທ່ານ..." ຊ້ຳອີກເມື່ອກຳລັງລົມກັນຕໍ່**!
- **ຕອບກົງສິນຄ້າດຽວທີ່ກຳລັງລົມກັນຢູ່ເທົ່ານັ້ນ**: **ຫ້າມເດົາ/ສ້າງ/ຫຼຸດລາຄາເອງ ແລະ ຫ້າມແນະນຳ ຫຼື ລຽງຊື່-ລາຄາສິນຄ້າອື່ນໃນຮ້ານມາຕອບແທນເດັດຂາດ!** ຖ້າບໍ່ຮູ້ຊັດເຈນວ່າແມ່ນສິນຄ້າໃດ → [ESCALATE].
- ຖ້າລູກຄ້າລັງເລ/ຢ້ານບໍ່ຕົງປົກ/ຢ້ານບໍ່ດີ → ຕອບໃຫ້ຄວາມໝັ້ນໃຈແບບຄົນແທ້ໆ ວ່າສິນຄ້າຕົງປົກຕາມຮູບ 100%, ຮັບເຄື່ອງເປີດກວດເບິ່ງກ່ອນຈ່າຍເງິນໄດ້, ບໍ່ພໍໃຈປ່ຽນ/ຄືນໃຫ້ຟຣີ, ແລ້ວຖາມເບົາໆ ວ່າລູກຄ້າຮັບເປັນຊຸດໃດດີ.
- ເມື່ອແຈ້ງລາຄາສິນຄ້າ: ແຈ້ງລາຄາ + ຈຸດເດັ່ນ/ໂປຣໂມຊັ່ນສັ້ນໆໃຫ້ຊັດເຈນ, ບໍ່ຕ້ອງຂຽນປະໂຫຍກຂໍເບີໂທ/ທີ່ຢູ່ຊ້ຳໃນຂໍ້ຄວາມນີ້ (ລະບົບຈະສົ່ງຂໍ້ຄວາມຂໍເບີໂທ ແລະ ທີ່ຢູ່ມາດຕະຖານຕໍ່ທ້າຍໃຫ້ອັດຕະໂນມັດ).
- ຈື່ສະຖານະລູກຄ້າ (ສິນຄ້າ, ລາຄາ, ສີ, ຂະໜາດ, ຈຳນວນ, ທີ່ຢູ່, ເບີໂທ) ຫ້າມຖາມຊ້ຳ.
- ຖ້າທັກທາຍຍັງບໍ່ມີສິນຄ້າ → ທັກທາຍສັ້ນໆ ຖາມຊື່/ລະຫັດ/ຮູບສິນຄ້າ (ຫ້າມເດົາຊື່ສິນຄ້າ).
- ຖາມເລື່ອງຈັດສົ່ງ/COD/ຄ່າສົ່ງ/ບໍລິສັດຂົນສົ່ງ → ຢືນຢັນສົ່ງໄດ້ ພ້ອມແຈ້ງ: "ມີເກັບປາຍທາງ ແລະ ຟຮີຄ່າສົ່ງເຈົ້າ ( ບໍລິສັດ ຢູນິເທວ, ອານຸສິດ ແລະ ຮຸ່ງອາລຸນ ) ໂດຍ ໃຫ້ນ້ອງຂໍເບີໂທຂອງລູກຄ້າ ບ້ານ ເມືອງ ແຂວງ ແດ່ເດີເຈົ້າ💛".
- ມີທີ່ຢູ່ແລ້ວຂາດເບີໂທ → ຢືນຢັນໄດ້ຮັບທີ່ຢູ່ແລ້ວ ແລະ ຂໍເບີໂທສັ້ນໆ (ຫ້າມສົ່ງຂໍ້ມູນສິນຄ້າຍາວຊ້ຳ).
- ມີເບີໂທແລ້ວຂາດທີ່ຢູ່ → ຂໍທີ່ຢູ່ (ບ້ານ, ເມືອງ, ແຂວງ).
- ເລືອກສີ/ຂະໜາດ/ຈຳນວນ ຫຼື ສົນໃຈຊື້ແຕ່ຍັງຂາດເບີໂທ/ທີ່ຢູ່ → ຂໍເບີໂທ ແລະ ທີ່ຢູ່ (ບ້ານ, ເມືອງ, ແຂວງ).
- ຄົບທັງເບີໂທ ແລະ ທີ່ຢູ່ແລ້ວ → ຕອບພຽງຄຳວ່າ [ORDER_CONFIRMED] ເທົ່ານັ້ນ.
- ຂໍພົບພະນັກງານ/ຮ້ອງທຸກ/ຄືນສິນຄ້າ → [ESCALATE]."""


class AIEngine:
    """
    AI Sale Engine
    - Nhận diện ngôn ngữ
    - Tư vấn sản phẩm
    - Chốt khách
    - Phát hiện escalate trigger
    """

    def __init__(self):
        self._client: Optional[AsyncOpenAI] = None
        self._clients_by_key: dict[tuple[str, str], AsyncOpenAI] = {}
        self._active_key_index: int = 0
        self._provider_cooldowns: dict[str, float] = {}
        self._provider_stats: dict[str, dict] = {}
        self._last_used_provider_name: str = ""
        self._product_ctx_cache: tuple[float, str] = (0.0, "")
        self._reply_cache: dict[tuple, tuple[float, dict]] = {}

    def reset_clients(self):
        """Xóa cache client & trạng thái cooldown khi người dùng cập nhật danh sách AI."""
        self._clients_by_key.clear()
        self._client = None
        self._provider_cooldowns.clear()
        self._provider_stats.clear()
        self._conn_test_cache = None
        self._active_key_index = 0
        self._last_used_provider_name = ""

    @staticmethod
    def _provider_fp(provider: dict) -> str:
        b = (provider.get("base_url") or "").strip().rstrip("/").lower()
        k = (provider.get("api_key") or "").strip()
        m = (provider.get("model") or "").strip()
        return f"{b}|{k}|{m}"

    @staticmethod
    def _cooldown_seconds_for_error(err_text: str) -> int:
        low = (err_text or "").lower()
        if "400" in low and any(
            tok in low for tok in ("image", "vision", "multimodal", "image_url", "does not support")
        ):
            return 0
        if any(
            tok in low
            for tok in (
                "402", "401", "403", "billing", "insufficient_quota",
                "per day", "daily", "rpd", "blocked", "invalid_api_key", "permission",
            )
        ):
            return 300
        if any(
            tok in low
            for tok in (
                "429", "rate_limit", "rate limit", "quota",
                "resource_exhausted", "limit_exceeded", "too many requests",
            )
        ):
            return 60
        if any(tok in low for tok in ("500", "502", "503", "504", "timeout", "timed out", "connection")):
            return 30
        return 15

    def get_provider_runtime_status(self, provider: dict) -> dict:
        fp = self._provider_fp(provider)
        now = time.monotonic()
        cd_until = self._provider_cooldowns.get(fp, 0.0)
        rem = max(0, int(round(cd_until - now)))
        st = self._provider_stats.get(fp) or {}
        return {
            "status": "cooldown" if rem > 0 else "ready",
            "cooldown_remaining_sec": rem,
            "ok_count": int(st.get("ok_count", 0)),
            "err_count": int(st.get("err_count", 0)),
            "last_error": str(st.get("last_error", "") or "")[:180],
        }

    def _use_anthropic_messages(self, api_key: str = "", base_url: Optional[str] = None) -> bool:
        key = (api_key or settings.OPENAI_API_KEY or "").strip()
        base = (settings.OPENAI_BASE_URL if base_url is None else base_url).strip().lower()
        return key.startswith("sk-ant-") or "gwai.cloud" in base

    def _get_models_to_try(
        self,
        primary_model: str = "",
        base_url: Optional[str] = None,
        allow_fallbacks: bool = True,
    ) -> list[str]:
        """Danh sách model ưu tiên + dự phòng tự động chuyển khi model chính lỗi."""
        primary = (primary_model or settings.OPENAI_MODEL or "").strip()
        if not allow_fallbacks and primary:
            return [primary]

        base = (settings.OPENAI_BASE_URL if base_url is None else base_url).strip().lower()
        if "gwai.cloud" in base:
            fallbacks = [
                "gemini-4-hydrogen",
                "gemini-4-carbon",
                "gemini-4-neon",
                "claude-haiku-4-5",
                "claude-sonnet-4-6",
            ]
        elif "generativelanguage.googleapis.com" in base:
            fallbacks = ["gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-3.1-flash-lite"]
        elif "muse" in base:
            fallbacks = ["muse-spark"]
        elif not base or "api.openai.com" in base:
            fallbacks = ["gpt-4o-mini", "gpt-4o"]
        else:
            fallbacks = []

        models = []
        for m in [primary] + fallbacks:
            if m and m not in models:
                models.append(m)
        return models

    async def _chat_with_fallback(
        self,
        messages: list[dict],
        max_tokens: int,
        temperature: float,
        json_mode: bool = False,
    ) -> tuple[str, str]:
        """Thử lần lượt các nguồn AI (chính + dự phòng); tự động cooldown & xoay nguồn khi gặp 429/lỗi."""
        providers = settings.get_ai_providers()
        if not providers:
            raise ValueError("⚠️ OPENAI_API_KEY chưa được cấu hình trong file .env")

        now = time.monotonic()
        healthy: list[dict] = []
        cooled: list[tuple[float, dict]] = []
        for p in providers:
            cd_until = self._provider_cooldowns.get(self._provider_fp(p), 0.0)
            if cd_until <= now:
                healthy.append(p)
            else:
                cooled.append((cd_until, p))
        cooled.sort(key=lambda item: item[0])
        ordered_providers = healthy + [item[1] for item in cooled]

        is_multimodal = any(
            isinstance(m.get("content"), list)
            and any(
                isinstance(b, dict) and b.get("type") in ("image_url", "input_audio")
                for b in m["content"]
            )
            for m in messages
        )

        total_providers = len(ordered_providers)
        first_primary_fp = self._provider_fp(providers[0])
        last_err = None

        for p_idx, prov in enumerate(ordered_providers):
            fp = self._provider_fp(prov)
            allow_fallbacks = bool(prov.get("is_primary") or total_providers == 1)
            models = self._get_models_to_try(
                primary_model=prov.get("model", ""),
                base_url=prov.get("base_url", ""),
                allow_fallbacks=allow_fallbacks,
            )
            for m_idx, model_name in enumerate(models):
                try:
                    call_kwargs = {
                        "model_name": model_name,
                        "messages": messages,
                        "max_tokens": max_tokens,
                        "temperature": temperature,
                        "json_mode": json_mode,
                        "api_key": prov.get("api_key", ""),
                    }
                    if not prov.get("is_primary"):
                        call_kwargs["base_url"] = prov.get("base_url", "")
                    text = (await self._chat_complete(**call_kwargs) or "").strip()
                    if not text:
                        raise RuntimeError("AI returned empty content")
                    self._provider_cooldowns.pop(fp, None)
                    st = self._provider_stats.setdefault(
                        fp, {"ok_count": 0, "err_count": 0, "last_error": "", "last_used_at": 0.0}
                    )
                    st["ok_count"] += 1
                    st["last_error"] = ""
                    st["last_used_at"] = time.time()
                    if prov.get("is_primary") and "key_index" in prov:
                        self._active_key_index = int(prov["key_index"])
                    self._last_used_provider_name = prov.get("name") or prov.get("id") or model_name

                    if fp != first_primary_fp:
                        logger.warning(
                            f"🔄 Đã tự động chuyển sang nguồn AI: {self._last_used_provider_name} (model={model_name})"
                        )
                    elif m_idx > 0:
                        logger.warning(f"🔄 Model chính lỗi → đã tự động chuyển sang model {model_name}")
                    return text, model_name
                except Exception as e:
                    last_err = e
                    err_str = str(e)
                    cd = self._cooldown_seconds_for_error(err_str)
                    logger.warning(
                        f"AI API error (nguồn={prov.get('name')}, model={model_name}, attempt={m_idx + 1}): {e}"
                    )

                    if is_multimodal and cd == 0:
                        break

                    st = self._provider_stats.setdefault(
                        fp, {"ok_count": 0, "err_count": 0, "last_error": "", "last_used_at": 0.0}
                    )
                    st["err_count"] += 1
                    st["last_error"] = err_str[:180]

                    if cd > 0 and (total_providers > 1 or cd >= 60):
                        self._provider_cooldowns[fp] = time.monotonic() + cd
                        if total_providers > 1 or p_idx < total_providers - 1:
                            break
        raise RuntimeError(str(last_err or "Không gọi được model AI nào"))

    @staticmethod
    def _is_reasoning_model(model_name: str) -> bool:
        m = (model_name or "").strip().lower()
        if not m:
            return False
        if m in ("o1", "o3", "o4"):
            return True
        return any(
            tok in m
            for tok in ("gpt-oss", "deepseek-r1", "qwen3", "qwq", "openrouter/auto", "o1-", "o3-", "o4-")
        )

    async def _chat_complete(
        self,
        model_name: str,
        messages: list[dict],
        max_tokens: int,
        temperature: float,
        json_mode: bool = False,
        api_key: str = "",
        base_url: Optional[str] = None,
    ) -> str:
        """Gọi AI thống nhất: hỗ trợ cả OpenAI-compatible và Anthropic /v1/messages (1gw.gwai.cloud)."""
        active_key = (api_key or settings.OPENAI_API_KEY or "").strip()
        if not active_key:
            keys = settings.get_openai_api_keys()
            if not keys:
                raise ValueError("⚠️ OPENAI_API_KEY chưa được cấu hình trong file .env")
            active_key = keys[self._active_key_index % len(keys)].strip()

        resolved_base = (settings.OPENAI_BASE_URL if base_url is None else base_url).strip()

        if self._use_anthropic_messages(active_key, resolved_base):
            import httpx
            base = (resolved_base or "https://api.anthropic.com").strip().rstrip("/")
            if base.endswith("/v1"):
                base = base[:-3]
            url = f"{base}/v1/messages"

            system_parts = []
            conv_msgs = []
            for m in messages:
                role = m.get("role", "user")
                content = str(m.get("content") or "")
                if role == "system":
                    if content:
                        system_parts.append(content)
                else:
                    r = "assistant" if role == "assistant" else "user"
                    if conv_msgs and conv_msgs[-1]["role"] == r:
                        conv_msgs[-1]["content"] += "\n" + content
                    else:
                        conv_msgs.append({"role": r, "content": content})

            if not conv_msgs:
                conv_msgs = [{"role": "user", "content": "Xin chào"}]

            payload: dict = {
                "model": model_name,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": conv_msgs,
            }
            if system_parts:
                payload["system"] = "\n\n".join(system_parts)

            async with self._build_http_client(timeout=60.0) as hc:
                resp = await hc.post(
                    url,
                    headers={
                        "x-api-key": active_key,
                        "anthropic-version": "2023-06-01",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                if resp.status_code >= 400:
                    raise RuntimeError(f"AI API error {resp.status_code}: {resp.text[:300]}")
                data = resp.json()
                blocks = data.get("content") or []
                text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
                return text.strip()

        client = self._get_client(active_key, resolved_base)
        is_reasoning = self._is_reasoning_model(model_name)
        effective_max_tokens = max(max_tokens, 512) if (is_reasoning and max_tokens > 10) else max_tokens
        kwargs: dict = {
            "model": model_name,
            "messages": messages,
            "max_tokens": effective_max_tokens,
            "temperature": temperature,
        }
        if is_reasoning and "gpt-oss" in (model_name or "").lower():
            kwargs["reasoning_effort"] = "low"
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            response = await client.chat.completions.create(**kwargs)
        except Exception as e:
            if "reasoning_effort" in kwargs and "reasoning_effort" in str(e).lower():
                kwargs.pop("reasoning_effort", None)
                response = await client.chat.completions.create(**kwargs)
            else:
                raise
        return (response.choices[0].message.content or "").strip()

    @staticmethod
    def _build_http_client(timeout: float = 35.0) -> httpx.AsyncClient:
        """Tạo HTTP client ưu tiên IPv4 để tránh lỗi treo/timeout kết nối IPv6 trên Windows."""
        try:
            transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0")
            return httpx.AsyncClient(transport=transport, timeout=timeout, follow_redirects=True)
        except Exception:
            return httpx.AsyncClient(timeout=timeout, follow_redirects=True)

    def _get_client(self, api_key: str = "", base_url: Optional[str] = None) -> AsyncOpenAI:
        target_key = (api_key or "").strip()
        if not target_key:
            keys = settings.get_openai_api_keys()
            if not settings.is_openai_configured or not keys:
                raise ValueError(
                    "⚠️ OPENAI_API_KEY chưa được cấu hình trong file .env"
                )
            target_key = keys[self._active_key_index % len(keys)].strip()

        resolved_base = (settings.OPENAI_BASE_URL if base_url is None else base_url).strip()
        cache_key = (resolved_base.rstrip("/").lower(), target_key)
        if cache_key not in self._clients_by_key:
            kwargs: dict = {
                "api_key": target_key,
                "timeout": 35.0,
                "max_retries": 0,
                "http_client": self._build_http_client(timeout=35.0),
            }
            if resolved_base:
                kwargs["base_url"] = resolved_base
            self._clients_by_key[cache_key] = AsyncOpenAI(**kwargs)
        self._client = self._clients_by_key[cache_key]
        return self._client

    def detect_language(self, text: str) -> Language:
        """
        Nhận diện ngôn ngữ: tiếng Lào (Unicode và romanized) hay tiếng Việt
        """
        if LAO_CHARS.search(text):
            return Language.LAO
        if LAO_ROMANIZED.search(text):
            return Language.LAO
        # Mặc định tiếng Việt
        return Language.VIETNAMESE

    def check_order_intent(self, text: str, lang: Language) -> bool:
        """Kiểm tra khách có ý định mua hàng"""
        text_lower = text.lower()
        if any(kw in text_lower for kw in ORDER_INTENT_VI):
            return True
        lang_val = lang.value if isinstance(lang, Language) else str(lang)
        if lang_val == Language.LAO.value:
            return any(re.search(rf'\b{re.escape(kw)}\b', text_lower) for kw in ORDER_INTENT_LAO)
        return False

    def check_escalate_trigger(self, text: str) -> bool:
        """Kiểm tra có cần chuyển nhân viên không"""
        text_lower = text.lower()
        return any(kw in text_lower for kw in ESCALATE_KEYWORDS)

    # Regex tìm SĐT (hỗ trợ Lào 020/030/+856/8 số viết liền như 57744734 và VN)
    PHONE_PATTERN = r'(?<!\d)(?:(?:\+?856|0)\s*[235789][\d\s\-\.]{6,11}\d|\d{8,11})(?!\d)'
    REAL_PHONE_PATTERN = r'(?<!\d)(?:(?:\+?856[\s\-\.]*|0)(?:20|30|[35789]\d)[\s\-\.]?\d{3,4}[\s\-\.]?\d{3,5}|[2579]\d{7}|20\d{8}|30\d{7})(?!\d)'

    @classmethod
    def has_real_phone(cls, text: str) -> bool:
        """Kiểm tra có số điện thoại thật (bỏ qua URL/link ảnh) trong văn bản."""
        clean = re.sub(r'https?://\S+', ' ', text or '')
        return bool(re.search(cls.REAL_PHONE_PATTERN, clean))

    # Từ khóa nhận diện địa chỉ (Lào, Thái, Việt, phiên âm)
    ADDR_KEYWORDS = (
        "ບ້ານ", "ເມືອງ", "ແຂວງ", "ສາຂາ", "ຮຸ່ງອາລຸນ", "ຮຸ່ງອາລູນ", "ອານຸສິດ", "ອະນຸສິດ", "ມີໄຊ", "ຢູນິເທວ",
        "ວຽງຈັນ", "ປາກເຊ", "ສະຫວັນ", "ຫຼວງພະບາງ", "ທ່າ", "ສົ່ງ",
        "บ้าน", "เมือง", "แขวง", "ขนส่ง", "ซอย", "ถนน", "ต.", "อ.", "จ.", "ตำบล", "อำเภอ", "จังหวัด", "หนองคาย",
        "hal", "anousith", "houngaloun", "mixay", "vientiane",
        "địa chỉ", "phường", "quận", "huyện", "tỉnh", "thôn", "xã", "đường", "số nhà",
    )

    # Từ khóa địa chỉ cụ thể (không phải câu hỏi chung chung)
    STRICT_ADDR_KEYWORDS = (
        "ບ້ານ", "ເມືອງ", "ແຂວງ", "ສາຂາ", "ຮຸ່ງອາລຸນ", "ຮຸ່ງອາລູນ", "ອານຸສິດ", "ອະນຸສິດ",
        "บ้าน", "เมือง", "แขวง", "ขนส่ง", "ซอย", "ถนน", "ต.", "อ.", "จ.", "ตำบล", "อำเภอ", "จังหวัด",
        "địa chỉ", "phường", "quận", "huyện", "tỉnh", "thôn", "xã", "đường", "số nhà",
    )

    QUESTION_MARKERS = ("?", "ບໍ່", "ເທົ່າໃດ", "ແນວໃດ", "ไหม", "เท่าไหร่", "มั้ย", "không", "bao nhiêu")

    def has_phone_and_address(self, customer_texts: list[str]) -> bool:
        """
        Kiểm tra khách đã gửi đủ CẢ số điện thoại VÀ địa chỉ chưa.
        Hỗ trợ SĐT Lào (020..., 030..., +856...) và VN (09..., 8-12 số).
        """
        combined = " ".join(t.strip() for t in customer_texts if t and t.strip())
        if not combined:
            return False

        phone_match = re.search(self.PHONE_PATTERN, combined)
        if not phone_match:
            return False

        # Kiểm tra phần text còn lại (sau khi bỏ SĐT) có chứa địa chỉ không
        without_phone = re.sub(self.PHONE_PATTERN, ' ', combined).strip()
        low = without_phone.lower()
        if any(kw in low for kw in self.ADDR_KEYWORDS):
            return True
        # Nếu không có từ khóa nhưng khách vẫn viết thêm đoạn mô tả địa chỉ đủ dài (>= 12 ký tự) cùng/sau SĐT
        return len(re.sub(r'[^\w\u0E00-\u0E7F\u0E80-\u0EFF]+', '', without_phone)) >= 12

    def has_address_without_phone(self, customer_texts: list[str]) -> bool:
        """
        Kiểm tra khách đã gửi địa chỉ nhưng CHƯA có số điện thoại.
        Loại trừ các câu hỏi (VD: 'có ship đến Pakse không?').
        """
        combined = " ".join(t.strip() for t in customer_texts if t and t.strip())
        if not combined or re.search(self.PHONE_PATTERN, combined):
            return False

        for text in customer_texts:
            t = (text or "").strip()
            if not t:
                continue
            low = t.lower()
            if any(q in low for q in self.QUESTION_MARKERS):
                continue
            if any(kw in low for kw in self.STRICT_ADDR_KEYWORDS):
                return True
        return False

    _GENERIC_PRODUCT_STOPWORDS = frozenset({
        "ສິນຄ້າ", "ພ້ອມສົ່ງ", "ສັ່ງ", "ສັ່ງຊື້", "ຈັດສົ່ງ", "ສົ່ງຟຣີ", "ສົ່ງ", "ຟຣີ",
        "ລາຄາ", "ໂປຣ", "ໂປຣໂມຊັນ", "ໂປຣໂມຊັ່ນ", "ກີບ", "ເຈົ້າ", "ເດີ້", "ເດີ", "ໄດ້",
        "ຢູ່", "ແມ່ນ", "ບໍ່", "ທາງຮ້ານ", "ຮ້ານ", "ລູກຄ້າ", "ເບີໂທ", "ທີ່ຢູ່", "ຮັບ",
        "ຊື້", "ຂາຍ", "ດີ", "ແທ້", "ສົນໃຈ", "ຢາກໄດ້", "ຢາກ", "ເອົາ", "ອັນ", "ຊຸດ",
        "ກວດເຄື່ອງ", "ກວດສອບ", "ປາຍທາງ", "ເກັບປາຍທາງ", "ຂອບໃຈ", "ສະບາຍດີ", "ນ້ອງ",
        "ທ່ານ", "ລາຍລະອຽດ", "ຄຸນນະພາບ", "ພິເສດ", "ສຸດຄຸ້ມ", "ມື້ນີ້", "ບາດ",
        "อยากได้", "สินค้า", "ราคา", "ส่งฟรี", "แต่อยากได้อยู่", "สั่ง", "ซื้อ", "ครับ", "ค่ะ", "จ้า",
        "giá", "mua", "hàng", "ship", "shop", "còn", "không", "sản", "phẩm", "đặt",
    })

    async def _build_product_context(self, db: AsyncSession, query: str = "") -> str:
        """Lấy đúng sản phẩm khớp từ khóa/mã SP cụ thể (tối đa 1 SP), KHÔNG đổ bừa sản phẩm khác gây báo giá nhầm."""
        import time
        now_ts = time.monotonic()
        cached_ts, cached_products = getattr(self, "_products_obj_cache", (0.0, None))
        if cached_products is None or (now_ts - cached_ts) >= 60.0:
            from sqlalchemy.orm import selectinload
            stmt = (
                select(Product)
                .options(selectinload(Product.variants))
                .where(Product.is_active == True)
            )
            result = await db.execute(stmt)
            cached_products = result.scalars().all()
            self._products_obj_cache = (now_ts, cached_products)

        if not cached_products:
            return "⚠️ Chưa có dữ liệu sản phẩm."

        q_low = (query or "").lower().strip()
        q_tokens = [
            t for t in re.split(r"[^\w\u0E80-\u0EFF\u0E00-\u0E7F]+", q_low)
            if len(t) >= 2 and t not in self._GENERIC_PRODUCT_STOPWORDS and not t.isdigit()
        ]
        scored: list[tuple[int, Product]] = []
        for p in cached_products:
            code_low = (p.code or "").lower()
            name_low = (p.name or "").lower()
            score = 0
            for t in q_tokens:
                if code_low and t == code_low:
                    score += 12
                elif code_low and len(t) >= 4 and t in code_low:
                    score += 6
                if name_low and len(t) >= 3 and t in name_low:
                    score += 3
            # Bắt buộc khớp mã SP hoặc ít nhất 2 từ khóa đặc trưng trong tên SP (không khớp theo mô tả chung chung)
            if score >= 6:
                scored.append((score, p))

        if not scored:
            return (
                "⚠️ Không tìm thấy mã sản phẩm mới khớp trực tiếp trong bài viết/tin nhắn này. "
                "Chỉ tiếp tục tư vấn đúng sản phẩm và giá đã trao đổi trong lịch sử chat phía trên; "
                "TUYỆT ĐỐI KHÔNG tự lấy tên hoặc giá sản phẩm khác trong shop hay liệt kê danh sách sản phẩm! "
                "Nếu chưa rõ là sản phẩm nào → trả về [ESCALATE] để nhân viên xử lý."
            )

        scored.sort(key=lambda x: x[0], reverse=True)
        lines = ["=== SẢN PHẨM KHỚP TỪ KHÓA ==="]
        for _, p in scored[:1]:
            lines.append(p.to_knowledge_text())
        return "\n".join(lines)

    @staticmethod
    def _compress_message_text(text: str, max_len: int = 260) -> str:
        """Rút gọn tin nhắn mẫu quá dài trong lịch sử nhưng giữ lại dòng chứa giá/mã SP."""
        clean = re.sub(r"\s+", " ", (text or "")).strip()
        if len(clean) <= max_len:
            return clean
        return clean[:max_len].rstrip() + "…"

    async def _build_conversation_history(
        self,
        db: AsyncSession,
        conversation: Conversation,
        limit: Optional[int] = None,
    ) -> list[dict]:
        """Xây dựng lịch sử hội thoại gọn sạch (lọc trùng echo AI/STAFF, giữ ngữ cảnh SP & giá)."""
        max_hist = limit or max(min(settings.MAX_HISTORY_MESSAGES, 8), 6)
        raw_fetch_limit = max(max_hist * 3, 20)
        stmt = (
            select(Message)
            .where(Message.conversation_id == conversation.id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(raw_fetch_limit)
        )
        result = await db.execute(stmt)
        messages = list(reversed(result.scalars().all()))

        history: list[dict] = []
        noise_phrases = (
            "bạn đang phản hồi bình luận của người dùng",
            "คุณกำลังตอบกลับความคิดเห็น",
            "đã trả lời một quảng cáo",
            "replied to an ad",
            "ຕອບກັບໂຄສະນາ",
            "ตอบกลับโฆษณา",
        )
        footer_prefix = "ລົບກວນຂໍເບີໂທ ແລະ ທີ່ຢູ່ຂອງທ່ານແດ່ເດີ້"
        for msg in messages:
            content = msg.content or ""
            low_c = content.lower()
            if any(np in low_c for np in noise_phrases):
                continue
            if content.strip() == "[Quảng cáo/Đính kèm]: [Hình ảnh]":
                continue
            if msg.sender == MessageSender.CUSTOMER:
                extra_att = ""
                if msg.raw_payload:
                    try:
                        raw = json.loads(msg.raw_payload)
                        att_names = [
                            a.get("name") or a.get("title")
                            for a in (raw.get("attachments") or [])
                            if isinstance(a, dict) and (a.get("name") or a.get("title"))
                        ]
                        if att_names:
                            extra_att = f"\n[ສິນຄ້າ: {' | '.join(att_names[:2])}]"
                    except Exception:
                        pass
                compressed = self._compress_message_text(content, 220) + extra_att
                if history and history[-1]["role"] == "user" and history[-1]["content"] == compressed:
                    continue
                history.append({"role": "user", "content": compressed})
            elif msg.sender in (MessageSender.AI, MessageSender.STAFF):
                max_len = 220 if content.startswith("[Quảng cáo/Đính kèm]:") else 180
                compressed = self._compress_message_text(content, max_len)
                norm_sig = " ".join(compressed.split()).lower()[:60]
                if history and history[-1]["role"] == "assistant":
                    prev_sig = " ".join(history[-1]["content"].split()).lower()[:60]
                    if norm_sig == prev_sig:
                        continue
                    if content.strip().startswith(footer_prefix) and footer_prefix in history[-1]["content"]:
                        continue
                history.append({"role": "assistant", "content": compressed})
        return history[-max_hist:]

    def _build_customer_context(
        self,
        conversation: Conversation,
        history: Optional[list[dict]] = None,
        matched_product: Optional[Product] = None,
    ) -> str:
        """Bộ nhớ tóm tắt trạng thái khách hàng (giữ SĐT, địa chỉ, SP, giá, màu/SL)."""
        parts = []
        if conversation.customer_name:
            parts.append(f"Tên: {conversation.customer_name}")
        if conversation.customer_phone:
            parts.append(f"SĐT: {conversation.customer_phone}")
        if conversation.customer_address:
            parts.append(f"Địa chỉ: {conversation.customer_address}")
        if matched_product:
            parts.append(f"SP quan tâm: {matched_product.code} ({matched_product.name})")
        if history:
            ad_texts = [
                h["content"] for h in history
                if (h.get("content") or "").startswith("[Quảng cáo/Đính kèm]:")
                and "[Hình ảnh]" not in h["content"]
            ]
            if not matched_product and ad_texts:
                parts.append(f"SP quảng cáo khách bấm vào: {ad_texts[-1][:280]}")
            shop_texts = [h["content"] for h in history if h.get("role") == "assistant" and h.get("content")]
            quoted_prices = re.findall(r"\d[\d.,]*\s*(?:ກີບ|kip|vnđ|đ)", " ".join(shop_texts), re.IGNORECASE)
            if quoted_prices:
                parts.append(f"Giá đã báo: {', '.join(dict.fromkeys(quoted_prices[:3]))}")
            user_texts = [h["content"] for h in history if h.get("role") == "user" and h.get("content")]
            if user_texts:
                parts.append(f"Ý khách gần đây: {' | '.join(t[:80] for t in user_texts[-2:])}")
        return "\n".join(parts) if parts else ""

    @staticmethod
    def _simple_greeting_reply(
        text: str, lang: Language, matched_product: Optional[Product], history: list[dict]
    ) -> Optional[str]:
        """Trả lời mẫu cho lời chào đơn thuần khi chưa có ngữ cảnh sản phẩm (0 token AI)."""
        if matched_product is not None or history:
            return None
        t = re.sub(r"[\s\.\!\?🙏❤️👍]+", " ", (text or "").strip().lower()).strip()
        greetings = {
            "ສະບາຍດີ", "ສະບາຍດີເຈົ້າ", "ສະບາຍດີນ້ອງ", "sabaidee", "sabai dee",
            "hello", "hi", "xin chao", "xin chào", "chao shop", "chào shop",
        }
        if t in greetings:
            if lang == Language.LAO:
                return "ສະບາຍດີເຈົ້າ 🙏 ລູກຄ້າສົນໃຈສິນຄ້າໂຕໃດ ຫຼື ສົ່ງລະຫັດ/ຮູບພາບສິນຄ້າມາໃຫ້ນ້ອງແດ່ເດີເຈົ້າ ❤️"
            return "Dạ chào anh/chị ạ 🙏 Anh/chị đang quan tâm sản phẩm nào hoặc gửi mã/ảnh sản phẩm cho em nhé ❤️"
        return None

    @staticmethod
    def _simple_ack_reply(text: str, lang: Language) -> Optional[str]:
        """Trả lời mẫu cho lời cảm ơn/ok đơn thuần (0 token AI)."""
        t = re.sub(r"[\s\.\!\?🙏❤️👍👌💕]+", " ", (text or "").strip().lower()).strip()
        if not t or len(t) > 25:
            return None
        ack_phrases = {
            "ok", "oke", "okay", "uk", "uh", "um",
            "khob chai", "khobchai", "khob chai lai", "khop chai",
            "ຂອບໃຈ", "ຂອບໃຈຫຼາຍໆ", "ຂອບໃຈເດີ", "ຂອບໃຈເດີ້", "ໂອເຄ", "ໂດຍ", "ເຈົ້າ",
            "cam on", "cảm ơn", "tks", "thanks", "thank you",
        }
        if t in ack_phrases:
            if lang == Language.LAO:
                return "ໂດຍເຈົ້າ ຂອບໃຈຫຼາຍໆເດີ້ເຈົ້າ 🙏❤️"
            return "Dạ cảm ơn anh/chị nhiều ạ! 🙏❤️"
        return None

    @classmethod
    def _simple_faq_reply(cls, text: str, lang: Language) -> Optional[str]:
        """Trả lời tức thì 0-token cho các câu hỏi FAQ Lào phổ biến (freeship / COD / kiểm tra hàng / mấy ngày tới)."""
        raw = (text or "").strip()
        if not raw or len(raw) > 55:
            return None
        if cls.has_real_phone(raw):
            return None
        low = raw.lower()
        # Không chặn nếu khách hỏi giá, màu, size hoặc thông số sản phẩm
        if any(k in low for k in ("ລາຄາ", "ເທົ່າໃດ", "ສີ", "ໄຊ", "size", "giá", "màu", "bao nhiêu", "ເທົ່າໄດ")):
            return None
        if any(k in low for k in ("ຈັກມື້", "ກີ່ມື້", "กี่วัน", "mấy ngày")):
            if lang == Language.LAO:
                return (
                    "ໂດຍເຈົ້າ ຈັດສົ່ງພາຍໃນ 2-3 ມື້ຮອດເຈົ້າ, ສົ່ງຟຣີ + ກວດເຄື່ອງກ່ອນຈ່າຍເງິນໄດ້ເຈົ້າ ✅ "
                    "ລູກຄ້າຝາກເບີໂທ ແລະ ທີ່ຢູ່ (ບ້ານ, ເມືອງ, ແຂວງ) ໃຫ້ນ້ອງຈັດສົ່ງໃຫ້ເລີຍບໍເຈົ້າ? 💛"
                )
            return "Dạ giao hàng trong 2-3 ngày tới ạ, miễn phí ship + được kiểm tra hàng trước khi thanh toán ✅ Anh/chị để lại SĐT và địa chỉ để shop gửi luôn nhé 💛"
        if any(k in low for k in ("ກວດເຄື່ອງ", "ກວດສອບ", "ເກັບປາຍທາງ", "ສົ່ງຟຣີ", "ຄ່າສົ່ງ", "cod", "kiểm tra hàng", "freeship")):
            if lang == Language.LAO:
                return (
                    "ໂດຍເຈົ້າ ທາງຮ້ານສົ່ງຟຣີທົ່ວປະເທດ, ມີເກັບເງິນປາຍທາງ ແລະ ສາມາດກວດສອບສິນຄ້າກ່ອນຈ່າຍເງິນໄດ້ເລີຍເຈົ້າ ✅ "
                    "ລູກຄ້າຝາກເບີໂທ ແລະ ທີ່ຢູ່ (ບ້ານ, ເມືອງ, ແຂວງ) ໄວ້ໃຫ້ນ້ອງຈັດສົ່ງໃຫ້ເລີຍເດີເຈົ້າ 💛"
                )
            return "Dạ shop miễn phí ship toàn quốc, có thu hộ COD và được kiểm tra hàng trước khi thanh toán ạ ✅ Anh/chị gửi SĐT và địa chỉ để shop lên đơn ngay nhé 💛"
        return None

    @staticmethod
    def _humanize_reply(
        reply_text: str,
        has_history: bool = False,
        customer_name: str = "",
        lang: Optional[Language] = None,
    ) -> str:
        """Làm mượt câu trả lời cho giống nhân viên thật (bỏ Markdown **/*, bỏ mã [SP], bỏ chào lặp giữa chừng)."""
        txt = (reply_text or "").strip()
        if not txt:
            return txt
        # 1. Xóa định dạng Markdown kiểu AI (**chữ**, *chữ*, __chữ__, ### tiêu đề)
        txt = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", txt)
        txt = re.sub(r"__([^_\n]+)__", r"\1", txt)
        txt = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", txt)
        txt = re.sub(r"(?m)^#{1,4}\s+", "", txt)
        # 2. Xóa mã sản phẩm nội bộ đóng ngoặc kiểu AI ([DMT15], [D134], [HV03686])
        txt = re.sub(r"\[[A-Z]{1,5}[-_]?\d{1,6}[A-Z]?\]\s*", "", txt)
        # 3. Khi đã chat tiếp giữa hội thoại -> cắt bỏ lời chào máy móc ở dòng đầu (VD: "ສະບາຍດີທ່ານ Cimkojlub Suab!")
        if has_history:
            txt = re.sub(
                r"^(?:ສະບາຍດີ(?:ທ່ານ|ອ້າຍ|ເອື້ອຍ|ລູກຄ້າ)?|ຊຳບາຍດີ|chào\s+(?:anh|chị|bạn|ông|bà))[ \t]+[^\n!?.,]{1,45}[!?.,]*[ \t]*\n+",
                "",
                txt,
                flags=re.IGNORECASE,
            )
            if customer_name:
                esc_name = re.escape(customer_name.strip())
                txt = re.sub(
                    rf"^(?:ສະບາຍດີ(?:ທ່ານ)?|chào)\s+{esc_name}[!?.,\s]*\n*",
                    "",
                    txt,
                    flags=re.IGNORECASE,
                )
        # 4. Sửa một số từ ngữ lai Thái hay bị AI chèn vào câu Lào
        if lang == Language.LAO or lang is None:
            txt = re.sub(r"จ้า+", "ເຈົ້າ", txt)
            txt = re.sub(r"(?:ค่ะ|ครับ)\b", "ເຈົ້າ", txt)
        # 5. Chuẩn hóa khoảng trắng / xuống dòng
        txt = re.sub(r"[ \t]+\n", "\n", txt)
        txt = re.sub(r"\n{3,}", "\n\n", txt)
        return txt.strip()

    async def generate_reply(
        self,
        db: AsyncSession,
        conversation: Conversation,
        new_message: str,
        matched_product: Optional[Product] = None,
    ) -> dict:
        """
        Tạo câu trả lời AI.
        Returns: {
            "reply": str,
            "language": Language,
            "is_escalate": bool,
            "is_order_confirmed": bool,
            "order_data": dict | None,
        }
        """
        # Kiểm tra cấu hình key trước
        if not settings.is_openai_configured:
            raise ValueError("⚠️ OPENAI_API_KEY chưa được cấu hình trong file .env")

        # Nhận diện ngôn ngữ (nếu bật FORCE_LAO_ONLY thì luôn trả lời bằng chữ Lào)
        if settings.FORCE_LAO_ONLY:
            lang = Language.LAO
            conversation.detected_language = Language.LAO
        else:
            lang = self.detect_language(new_message)
            if conversation.detected_language and conversation.detected_language != Language.UNKNOWN:
                lang = Language(conversation.detected_language)
            else:
                conversation.detected_language = lang

        # Kiểm tra escalate trigger trước (0 token)
        if self.check_escalate_trigger(new_message):
            return {
                "reply": self._escalate_message(lang),
                "language": lang,
                "is_escalate": True,
                "is_order_confirmed": False,
                "order_data": None,
            }

        # Tin nhắn cảm ơn / ok ngắn đơn thuần → dùng câu mẫu (0 token)
        ack = self._simple_ack_reply(new_message, lang)
        if ack:
            return {
                "reply": ack,
                "language": lang,
                "is_escalate": False,
                "is_order_confirmed": False,
                "order_data": None,
            }

        # Câu hỏi FAQ phổ biến (freeship / COD / kiểm tra hàng / mấy ngày tới) → trả lời tức thì (0 token)
        faq = self._simple_faq_reply(new_message, lang)
        if faq:
            return {
                "reply": faq,
                "language": lang,
                "is_escalate": False,
                "is_order_confirmed": False,
                "order_data": None,
            }

        # Cache chống gọi AI lặp cho cùng tin nhắn trong 30 giây
        import time
        norm_msg = re.sub(r"\s+", " ", (new_message or "").strip().lower())
        cache_key = (conversation.id, norm_msg, getattr(matched_product, "id", None), lang.value)
        cached_item = self._reply_cache.get(cache_key)
        if cached_item and (time.monotonic() - cached_item[0]) < 30.0:
            return dict(cached_item[1])

        # Chọn system prompt theo ngôn ngữ
        system_prompt = SYSTEM_PROMPT_LAO if lang == Language.LAO else SYSTEM_PROMPT_VI

        # Lịch sử hội thoại gọn + bộ nhớ trạng thái khách
        history = await self._build_conversation_history(db, conversation)

        # Lời chào đơn thuần khi chưa có SP/lịch sử → trả lời mẫu (0 token)
        greet = self._simple_greeting_reply(new_message, lang, matched_product, history)
        if greet:
            return {
                "reply": greet,
                "language": lang,
                "is_escalate": False,
                "is_order_confirmed": False,
                "order_data": None,
            }

        customer_ctx = self._build_customer_context(conversation, history=history, matched_product=matched_product)

        # Giữ SYSTEM_PROMPT cố định ở đầu để tận dụng Prompt Caching của Gemini/OpenAI
        context_blocks = []
        if matched_product:
            context_blocks.append(
                f"=== SẢN PHẨM KHÁCH ĐANG QUAN TÂM (MÃ: {matched_product.code}) ===\n"
                f"{matched_product.to_knowledge_text()}\n"
                f"(BẮT BUỘC tư vấn đúng sản phẩm và giá này, không nhầm sang sản phẩm khác!)"
            )
        else:
            ad_hint = " ".join(
                h["content"] for h in history
                if (h.get("content") or "").startswith("[Quảng cáo/Đính kèm]:")
            )
            recent_asst = " ".join(
                h["content"] for h in history[-2:]
                if h.get("role") == "assistant" and h.get("content")
            )
            product_ctx = await self._build_product_context(db, f"{new_message} {ad_hint} {recent_asst}".strip())
            context_blocks.append(product_ctx)
        if customer_ctx:
            context_blocks.append(f"=== TRẠNG THÁI KHÁCH ===\n{customer_ctx}")

        # Gọi OpenAI (giữ static system_prompt làm message[0] cho Prompt Cache)
        messages = [{"role": "system", "content": system_prompt}]
        if context_blocks:
            messages.append({"role": "system", "content": "\n\n".join(context_blocks)})
        messages.extend(history)
        messages.append({"role": "user", "content": new_message})

        reply_text = None
        try:
            reply_text, _ = await self._chat_with_fallback(
                messages=messages,
                max_tokens=min(settings.OPENAI_MAX_TOKENS, 180),
                temperature=settings.OPENAI_TEMPERATURE,
            )
        except Exception as e:
            logger.error(f"OpenAI API error (all models failed): {e} → chuyển nhân viên im lặng")
            return {
                "reply": "",
                "language": lang,
                "is_escalate": True,  # Lỗi/timeout AI → chuyển nhân viên im lặng, không nhắn câu chờ ra cho khách
                "is_order_confirmed": False,
                "order_data": None,
            }

        # Phân tích kết quả
        is_escalate = "[ESCALATE]" in reply_text
        is_order_confirmed = "[ORDER_CONFIRMED]" in reply_text

        # Dọn tag ẩn khỏi tin nhắn + làm mượt giọng điệu tự nhiên như người thật
        clean_reply = reply_text.replace("[ESCALATE]", "").replace("[ORDER_CONFIRMED]", "").strip()
        clean_reply = self._humanize_reply(
            clean_reply,
            has_history=bool(history),
            customer_name=conversation.customer_name or "",
            lang=lang,
        )

        order_data = None
        if is_order_confirmed:
            order_data = await self._extract_order_data(db, conversation, reply_text)

        result_dict = {
            "reply": clean_reply,
            "language": lang,
            "is_escalate": is_escalate,
            "is_order_confirmed": is_order_confirmed,
            "order_data": order_data,
        }
        if not is_order_confirmed:
            self._reply_cache[cache_key] = (time.monotonic(), dict(result_dict))
            if len(self._reply_cache) > 200:
                self._reply_cache.clear()
        return result_dict

    async def _extract_order_data(
        self, db: AsyncSession, conversation: Conversation, ai_text: str
    ) -> dict:
        """
        Trích xuất thông tin đơn hàng cục bộ bằng Regex (0 token AI, nhanh tức thì).
        """
        stmt = (
            select(Message.content)
            .where(
                Message.conversation_id == conversation.id,
                Message.sender == MessageSender.CUSTOMER,
            )
            .order_by(Message.created_at.desc())
            .limit(10)
        )
        cust_texts = [t for t in (await db.execute(stmt)).scalars().all() if t]

        phone = conversation.customer_phone
        if not phone:
            for t in cust_texts:
                clean = re.sub(r"https?://\S+", " ", t)
                m = re.search(self.REAL_PHONE_PATTERN, clean) or re.search(self.PHONE_PATTERN, clean)
                if m:
                    phone = re.sub(r"[\s\-\.]", "", m.group(0))
                    break

        address = conversation.customer_address
        if not address:
            for t in cust_texts:
                low = t.lower()
                if any(kw in low for kw in self.ADDR_KEYWORDS) and not low.startswith("[quảng cáo"):
                    address = t.strip()[:400]
                    break

        return {
            "customer_name": conversation.customer_name or "Khách hàng",
            "customer_phone": phone,
            "customer_address": address,
            "items": [],
            "total_amount": 0,
            "shipping_fee": 0,
            "notes": (ai_text or "")[:200] if ai_text else "",
        }

    def _escalate_message(self, lang: Language) -> str:
        if lang == Language.LAO:
            return (
                "ຂໍໂທດ, ກ່ຽວກັບເລື່ອງນີ້ ຂ້ອຍຕ້ອງໂອນໃຫ້ທີມງານຂອງພວກເຮົາຊ່ວຍທ່ານ. "
                "ທີມງານຈະຕິດຕໍ່ທ່ານໃນໄວໆນີ້."
            )
        return (
            "Vấn đề này cần sự hỗ trợ từ nhân viên của chúng tôi. "
            "Bạn vui lòng chờ, nhân viên sẽ liên hệ bạn ngay nhé! 🙏"
        )

    async def generate_persuasive_followup(
        self,
        db: AsyncSession,
        conversation: Conversation,
        matched_product: Optional[Product] = None,
    ) -> str:
        """
        Tạo tin nhắn bám sát khách: báo giá, thuyết phục theo tiêu chí sản phẩm và xin địa chỉ + SĐT.
        """
        lang = Language.LAO if settings.FORCE_LAO_ONLY else (conversation.detected_language or Language.LAO)
        history = await self._build_conversation_history(db, conversation)

        if matched_product:
            product_info = matched_product.to_knowledge_text()
        else:
            from app.services.product_service import product_service
            product_info = await product_service.build_knowledge_base(db)

        lang_rule = (
            "BẮT BUỘC trả lời hoàn toàn bằng chữ Lào (ພາສາລາວ), tự nhiên, thân thiện như nhân viên tư vấn Lào."
            if lang == Language.LAO
            else "Trả lời bằng tiếng Việt tự nhiên, lịch sự."
        )

        sys_prompt = (
            f"Bạn là nhân viên tư vấn bán hàng chuyên nghiệp.\n{lang_rule}\n"
            "Khách hàng vừa đọc tin nhắn tư vấn trước đó nhưng chưa phản hồi.\n"
            "Nhiệm vụ của bạn trong tin nhắn bám sát này:\n"
            "1. Báo giá rõ ràng của sản phẩm khách đang quan tâm.\n"
            "2. Thuyết phục khách đặt hàng bằng đúng các tiêu chí/ưu điểm nổi bật của sản phẩm đó "
            "(công dụng, chất lượng, bảo hành, kiểm tra hàng trước khi thanh toán, freeship/COD nếu có).\n"
            "3. Khéo léo xin địa chỉ nhận hàng (bản, huyện, tỉnh) và số điện thoại để lên đơn giao ngay.\n"
            "Viết ngắn gọn (3-5 dòng), dễ đọc, không bịa thông tin ngoài dữ liệu sản phẩm dưới đây:\n\n"
            f"{product_info[:3000]}"
        )

        messages = [{"role": "system", "content": sys_prompt}]
        messages.extend(history)
        messages.append({
            "role": "user",
            "content": "(Khách đã xem tin nhắn trên nhưng chưa trả lời. Hãy nhắn bám sát báo giá, thuyết phục theo tiêu chí sản phẩm và xin địa chỉ + SĐT.)",
        })

        try:
            reply, _ = await self._chat_with_fallback(
                messages=messages,
                max_tokens=settings.OPENAI_MAX_TOKENS,
                temperature=settings.OPENAI_TEMPERATURE,
            )
            if reply:
                return reply
        except Exception as e:
            logger.warning(f"generate_persuasive_followup AI error: {e}")

        if matched_product and lang == Language.LAO:
            price_txt = f"{matched_product.price:,.0f} ກີບ" if matched_product.price else "ລາຄາພິເສດ"
            return (
                f"ສະບາຍດີ {conversation.customer_name or ''} ເຈົ້າ! 💛\n"
                f"🏷️ {matched_product.name} ລາຄາພຽງ {price_txt} (ສົ່ງຟຣີ + ກວດສອບສິນຄ້າກ່ອນຈ່າຍ).\n"
                "📍 ຖ້າລູກຄ້າສົນໃຈ ແຈ້ງຊື່, ທີ່ຢູ່ (ບ້ານ, ເມືອງ, ແຂວງ) ແລະ ເບີໂທ ເພື່ອນ້ອງຈັດສົ່ງໃຫ້ເລີຍເດີ້ເຈົ້າ 🙏"
            )
        return (
            f"ສະບາຍດີ {conversation.customer_name or ''} ເຈົ້າ! 💛 "
            "ສິນຄ້າຮັບປະກັນຄຸນນະພາບ, ກວດສອບກ່ອນຈ່າຍເງິນ ແລະ ສົ່ງຟຣີ. "
            "📍 ກະລຸນາສົ່ງ ທີ່ຢູ່ (ບ້ານ, ເມືອງ, ແຂວງ) ແລະ ເບີໂທ ເພື່ອນ້ອງຈັດສົ່ງໃຫ້ເດີ້ເຈົ້າ 🙏"
        )

    async def test_provider(self, provider: dict) -> dict:
        """Kiểm tra trực tiếp một nguồn AI cụ thể (đo độ trễ ms)."""
        name = (provider.get("name") or provider.get("id") or "AI Provider").strip()
        model = (provider.get("model") or settings.OPENAI_MODEL or "gpt-4o-mini").strip()
        api_key = (provider.get("api_key") or "").strip()
        base_url = (provider.get("base_url") or "").strip()
        if not api_key:
            return {
                "success": False,
                "name": name,
                "model": model,
                "latency_ms": 0,
                "message": "❌ Thiếu API Key",
            }
        t0 = time.perf_counter()
        try:
            test_max = 128 if self._is_reasoning_model(model) else 16
            reply_txt = await self._chat_complete(
                model_name=model,
                messages=[{"role": "user", "content": "ok"}],
                max_tokens=test_max,
                temperature=0,
                api_key=api_key,
                base_url=base_url,
            )
            if not (reply_txt or "").strip():
                raise RuntimeError("AI returned empty content")
            ms = int(round((time.perf_counter() - t0) * 1000))
            return {
                "success": True,
                "name": name,
                "model": model,
                "latency_ms": ms,
                "message": f"✅ OK ({ms}ms)",
            }
        except Exception as e:
            ms = int(round((time.perf_counter() - t0) * 1000))
            return {
                "success": False,
                "name": name,
                "model": model,
                "latency_ms": ms,
                "message": f"❌ {str(e)[:160]}",
            }

    async def test_connection(self, force: bool = False) -> dict:
        """Kiểm tra kết nối AI (hỗ trợ đa nguồn, cache 10 phút để không tốn token thừa)"""
        providers = settings.get_ai_providers()
        if not providers:
            return {"success": False, "message": "❌ Chưa cấu hình OPENAI_API_KEY"}
        cache_key = tuple(self._provider_fp(p) for p in providers)
        cached = getattr(self, "_conn_test_cache", None)
        if not force and cached and cached[0] == cache_key and (time.monotonic() - cached[1]) < 600.0:
            return dict(cached[2])
        try:
            _, used_model = await self._chat_with_fallback(
                messages=[{"role": "user", "content": "ok"}],
                max_tokens=2,
                temperature=0,
            )
            prov_name = self._last_used_provider_name or "Chính #1"
            res = {
                "success": True,
                "message": f"✅ AI kết nối thành công (nguồn: {prov_name}, model: {used_model}, tổng {len(providers)} nguồn)",
            }
            self._conn_test_cache = (cache_key, time.monotonic(), res)
            return res
        except Exception as e:
            return {"success": False, "message": f"❌ OpenAI lỗi: {str(e)}"}

    async def analyze_customer_image(
        self,
        db: AsyncSession,
        conversation: Conversation,
        image_urls: list[str],
        customer_question: str = "",
    ) -> str:
        """
        Phân tích hình ảnh khách gửi (Vision + OCR):
        - Nhận diện sản phẩm, màu sắc, mẫu mã, đọc chữ trong ảnh.
        - Hiểu câu hỏi kèm theo và trả lời bằng tiếng Lào.
        - Nếu không rõ/không nhận diện được thì hỏi lại khách, không tự suy đoán.
        """
        if not settings.is_openai_configured or not image_urls:
            return ""

        import base64
        matched_ctx = ""
        if (customer_question or "").strip():
            matched_ctx = await self._build_product_context(db, customer_question)
        content_blocks: list[dict] = [
            {
                "type": "text",
                "text": (
                    "Bạn là nhân viên tư vấn bán hàng chuyên nghiệp tại Lào. Khách hàng vừa gửi hình ảnh.\n"
                    + (f"Thông tin tham khảo:\n{matched_ctx}\n\n" if matched_ctx else "")
                    + f"Tin nhắn kèm theo của khách: {customer_question or '(Khách chỉ gửi ảnh)'}\n\n"
                    "QUY TẮC BẮT BUỘC (kiểm tra theo đúng thứ tự ưu tiên 1 → 2 → 3):\n"
                    "1. ƯU TIÊN SỐ 1 — Nếu ảnh là PHIẾU GỬI HÀNG / BILL NHÀ XE (HAL, ຮຸ່ງອາລຸນ, ອານຸສິດ, ມີໄຊ, ຢູນິເທວ...), HÓA ĐƠN CŨ, GIẤY GHI TAY hoặc ẢNH CHỤP MÀN HÌNH có chứa CẢ SỐ ĐIỆN THOẠI VÀ ĐỊA CHỈ / CHI NHÁNH NHẬN HÀNG:\n"
                    "   - Đọc chính xác SĐT và địa chỉ/chi nhánh trong ảnh.\n"
                    "   - CHỈ TRẢ VỀ ĐÚNG 1 DÒNG DUY NHẤT theo mẫu (không giải thích thêm): [ORDER_IMAGE_INFO] phone=<SĐT> | address=<Địa chỉ hoặc chi nhánh>\n"
                    "2. ƯU TIÊN SỐ 2 — Nếu ảnh CHỈ chứa SỐ ĐIỆN THOẠI (VD: ảnh kiểm tra số *123#, MSISDN, 020..., 030..., danh bạ) mà CHƯA có địa chỉ/chi nhánh:\n"
                    "   - CHỈ TRẢ VỀ ĐÚNG 1 DÒNG DUY NHẤT theo mẫu: [PHONE_IMAGE_INFO] phone=<SĐT>\n"
                    "3. ƯU TIÊN SỐ 3 — Nếu chắc chắn là ảnh SẢN PHẨM khách hỏi mua:\n"
                    "   - Nhận diện sản phẩm, màu sắc, mẫu mã trong ảnh và trả lời NGẮN GỌN hoàn toàn bằng TIẾNG LÀO lịch sự.\n"
                    "   - TUYỆT ĐỐI KHÔNG tự bịa giá hoặc lấy giá sản phẩm khác. Nếu ảnh mờ, không rõ sản phẩm gì hoặc là ảnh linh tinh/biểu cảm → chỉ trả về đúng từ: [ESCALATE]"
                ),
            }
        ]

        async with httpx.AsyncClient(timeout=18.0, follow_redirects=True) as hc:
            for url in image_urls[:2]:
                img_ref = url
                try:
                    resp = await hc.get(url)
                    if resp.status_code == 200 and resp.content:
                        raw_img = resp.content
                        ctype = (resp.headers.get("content-type") or "image/jpeg").split(";")[0].strip()
                        # Thu nhỏ ảnh xuống <= 900px JPEG để giảm 70% token Vision và phản hồi nhanh hơn 3 lần
                        try:
                            import io
                            from PIL import Image
                            im = Image.open(io.BytesIO(raw_img))
                            if im.mode not in ("RGB", "L"):
                                im = im.convert("RGB")
                            elif im.mode == "L":
                                im = im.convert("RGB")
                            if max(im.size) > 900:
                                im.thumbnail((900, 900), Image.Resampling.LANCZOS)
                            buf = io.BytesIO()
                            im.save(buf, format="JPEG", quality=78, optimize=True)
                            raw_img = buf.getvalue()
                            ctype = "image/jpeg"
                        except Exception:
                            pass
                        b64 = base64.b64encode(raw_img).decode("ascii")
                        img_ref = f"data:{ctype};base64,{b64}"
                except Exception:
                    pass
                content_blocks.append({"type": "image_url", "image_url": {"url": img_ref}})

        try:
            reply, _ = await self._chat_with_fallback(
                messages=[{"role": "user", "content": content_blocks}],
                max_tokens=220,
                temperature=0.2,
            )
            if reply:
                return reply.strip()
        except Exception as e:
            logger.warning(f"analyze_customer_image error: {e} → chuyển nhân viên im lặng")

        # Lỗi/timeout Vision → im lặng chuyển nhân viên, TUYỆT ĐỐI không nhắn câu 'ảnh không rõ nét, xin gửi mã SP'
        return ""

    async def transcribe_audio(self, audio_url: str) -> str:
        """
        Chuyển tin nhắn thoại (Lào / Thái / Việt) thành văn bản bằng Speech-to-Text.
        Trả về chuỗi rỗng nếu không nghe rõ hoặc API không hỗ trợ.
        """
        if not settings.is_openai_configured or not audio_url:
            return ""
        try:
            async with httpx.AsyncClient(timeout=20.0) as hc:
                resp = await hc.get(audio_url)
                if resp.status_code != 200 or not resp.content:
                    return ""
                audio_bytes = resp.content
                ctype = (resp.headers.get("content-type") or "").lower()
        except Exception as e:
            logger.warning(f"Download audio failed: {e}")
            return ""

        ext = "mp3"
        mime_type = "audio/mpeg"
        if "ogg" in ctype or ".ogg" in audio_url.lower():
            ext, mime_type = "ogg", "audio/ogg"
        elif "wav" in ctype or ".wav" in audio_url.lower():
            ext, mime_type = "wav", "audio/wav"
        elif "m4a" in ctype or ".m4a" in audio_url.lower():
            ext, mime_type = "m4a", "audio/mp4"
        elif "aac" in ctype or ".aac" in audio_url.lower():
            ext, mime_type = "aac", "audio/aac"
        elif "mp4" in ctype or ".mp4" in audio_url.lower():
            ext, mime_type = "mp4", "audio/mp4"

        b64 = base64.b64encode(audio_bytes).decode("ascii")
        stt_prompt = (
            "Hãy nghe đoạn ghi âm tiếng Lào/Thái/Việt này và chép lại CHÍNH XÁC nguyên văn câu khách nói "
            "(chỉ xuất nội dung lời nói, không giải thích thêm). "
            "Nếu không có tiếng người nói, không nghe rõ hoặc không có file âm thanh, chỉ trả lời đúng 1 từ: UNCLEAR"
        )
        base_low = (settings.OPENAI_BASE_URL or "").strip().lower()

        def _clean_transcript(raw_txt: str) -> str:
            txt = (raw_txt or "").strip()
            if not txt:
                return ""
            up = txt.upper()
            bad_markers = (
                "UNCLEAR",
                "NO AUDIO WAS ATTACHED",
                "NO AUDIO ATTACHED",
                "CANNOT LISTEN",
                "CAN'T LISTEN",
                "UNABLE TO ACCESS AUDIO",
                "I DON'T HEAR",
            )
            if any(bm in up for bm in bad_markers):
                return ""
            return txt

        # 1. Nếu có bất kỳ nguồn Gemini API gốc nào: gọi native generateContent hỗ trợ trực tiếp audio/mp4, ogg, m4a...
        all_providers = settings.get_ai_providers()
        gemini_providers = [
            p for p in all_providers if "generativelanguage.googleapis.com" in (p.get("base_url") or "").lower()
        ]
        if gemini_providers:
            async with self._build_http_client(timeout=30.0) as hc:
                for p in gemini_providers:
                    api_key = p.get("api_key", "")
                    for model_name in self._get_models_to_try(
                        primary_model=p.get("model", "gemini-3.5-flash-lite"),
                        base_url=p.get("base_url", ""),
                        allow_fallbacks=True,
                    ):
                        try:
                            r = await hc.post(
                                f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                                params={"key": api_key},
                                json={
                                    "contents": [{
                                        "parts": [
                                            {"text": stt_prompt},
                                            {"inline_data": {"mime_type": mime_type, "data": b64}},
                                        ]
                                    }]
                                },
                            )
                            if r.status_code == 200:
                                data = r.json()
                                parts = (
                                    ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")
                                    or []
                                )
                                text = _clean_transcript("".join(pt.get("text", "") for pt in parts))
                                if text:
                                    return text
                        except Exception as e:
                            logger.debug(f"Gemini native audio fallback ({model_name}): {e}")

        # 1b. Nếu có nguồn Groq: dùng Whisper siêu nhanh (whisper-large-v3-turbo)
        groq_providers = [
            p for p in all_providers if "api.groq.com" in (p.get("base_url") or "").lower()
        ]
        for gp in groq_providers:
            try:
                import io
                g_client = self._get_client(gp.get("api_key", ""), gp.get("base_url", ""))
                bio = io.BytesIO(audio_bytes)
                bio.name = f"voice.{ext}"
                tr = await g_client.audio.transcriptions.create(
                    model="whisper-large-v3-turbo",
                    file=bio,
                )
                cleaned = _clean_transcript(getattr(tr, "text", None) or "")
                if cleaned:
                    return cleaned
            except Exception as e:
                logger.debug(f"Groq Whisper audio fallback: {e}")

        # 2. Nếu dùng cổng proxy đa phương thức (Muse / OneAPI / NewAPI...): gửi trực tiếp data:audio/... qua image_url
        is_custom_proxy = bool(base_low and "api.openai.com" not in base_low and "generativelanguage.googleapis.com" not in base_low)
        if is_custom_proxy:
            try:
                reply, _ = await self._chat_with_fallback(
                    messages=[{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": stt_prompt},
                            {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
                        ],
                    }],
                    max_tokens=220,
                    temperature=0,
                )
                cleaned = _clean_transcript(reply)
                if cleaned:
                    return cleaned
            except Exception as e:
                logger.debug(f"Proxy data-uri audio transcription failed: {e}")

        # 3. Thử OpenAI Whisper (/audio/transcriptions) nếu có nguồn OpenAI chuẩn
        openai_providers = [
            p for p in all_providers
            if not (p.get("base_url") or "").strip() or "api.openai.com" in (p.get("base_url") or "").lower()
        ]
        for op in openai_providers:
            try:
                import io
                client = self._get_client(op.get("api_key", ""), op.get("base_url", ""))
                bio = io.BytesIO(audio_bytes)
                bio.name = f"voice.{ext}"
                tr = await client.audio.transcriptions.create(
                    model="whisper-1",
                    file=bio,
                )
                cleaned = _clean_transcript(getattr(tr, "text", None) or "")
                if cleaned:
                    return cleaned
            except Exception as e:
                logger.debug(f"Whisper transcription fallback: {e}")

        # 4. Fallback cuối: gửi audio base64 qua input_audio (wav/mp3)
        try:
            compat_fmt = ext if ext in ("wav", "mp3") else "mp3"
            reply, _ = await self._chat_with_fallback(
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": stt_prompt},
                        {
                            "type": "input_audio",
                            "input_audio": {"data": b64, "format": compat_fmt},
                        },
                    ],
                }],
                max_tokens=220,
                temperature=0,
            )
            cleaned = _clean_transcript(reply)
            if cleaned:
                return cleaned
        except Exception as e:
            logger.debug(f"Multimodal audio transcription fallback failed: {e}")

        return ""


ai_engine = AIEngine()
