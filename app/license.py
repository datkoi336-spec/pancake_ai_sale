"""
License verification module - Xác thực key bản quyền bằng Public Key (Ed25519).
Không chứa Private Key nên thiết bị khác không thể tự tạo key.
"""
import base64
import hashlib
import json
import os
import platform
import uuid
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Tuple

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

# Chỉ chứa Public Key (chỉ dùng để kiểm tra, không thể tạo key mới)
_PUBLIC_KEY_B64 = "PEtySk9WG22QeFbQ7qzKVwPwICy7SANdi/BkOG5OUX4="
_PUBLIC_KEY = Ed25519PublicKey.from_public_bytes(base64.b64decode(_PUBLIC_KEY_B64))


def _b64_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def get_machine_id() -> str:
    """Tạo mã định danh duy nhất cho máy tính hiện tại."""
    raw = f"{platform.node()}|{uuid.getnode()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _license_file_path() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "license.key")


def _get_current_date() -> date:
    """Ưu tiên lấy ngày thực tế từ HTTP Date header để tránh chỉnh đồng hồ, fallback về ngày máy."""
    for url in ("https://pages.fm", "https://www.google.com"):
        try:
            resp = httpx.head(url, timeout=3.0, follow_redirects=True)
            date_hdr = resp.headers.get("date")
            if date_hdr:
                return parsedate_to_datetime(date_hdr).astimezone(timezone.utc).date()
        except Exception:
            continue
    return datetime.now(timezone.utc).date()


def load_license_key(env_key: str = "") -> Tuple[str, str]:
    """
    Đọc key từ .env hoặc file license.key ở thư mục gốc.
    Trả về: (key_str, machine_error_msg)
    """
    key = (env_key or "").strip()
    if key:
        return key, ""
    key_file = _license_file_path()
    if os.path.exists(key_file):
        with open(key_file, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        if not raw:
            return "", ""
        if raw.startswith("{"):
            try:
                data = json.loads(raw)
                saved_machine = data.get("machine_id", "")
                if saved_machine and saved_machine != get_machine_id():
                    return "", "Máy tính mới chưa kích hoạt. Vui lòng nhập License Key."
                return (data.get("key") or "").strip(), ""
            except Exception:
                return "", "File license.key bị hỏng. Vui lòng nhập lại License Key."
        return raw, ""
    return "", ""


def save_license_key(key: str) -> str:
    """Lưu license key gắn với máy hiện tại vào file license.key."""
    key_file = _license_file_path()
    existing_cfg_machine = ""
    if os.path.exists(key_file):
        try:
            with open(key_file, "r", encoding="utf-8") as f:
                old = json.load(f)
                if old.get("machine_id") == get_machine_id():
                    existing_cfg_machine = old.get("configured_machine_id", "")
        except Exception:
            pass
    data = {
        "key": key.strip(),
        "machine_id": get_machine_id(),
        "configured_machine_id": existing_cfg_machine,
    }
    with open(key_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    return key_file


def is_machine_configured() -> bool:
    """Kiểm tra máy hiện tại đã cài lại cấu hình kết nối trên App chưa."""
    key_file = _license_file_path()
    if not os.path.exists(key_file):
        return False
    try:
        with open(key_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("configured_machine_id") == get_machine_id()
    except Exception:
        return False


def mark_machine_configured() -> None:
    """Đánh dấu máy hiện tại đã hoàn tất cấu hình trên App."""
    key_file = _license_file_path()
    data = {}
    if os.path.exists(key_file):
        try:
            with open(key_file, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            if raw.startswith("{"):
                data = json.loads(raw)
        except Exception:
            data = {}
    data["machine_id"] = get_machine_id()
    data["configured_machine_id"] = get_machine_id()
    with open(key_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def verify_license(env_key: str = "") -> Tuple[bool, str, dict]:
    """
    Kiểm tra tính hợp lệ và hạn dùng của license key.
    Trả về: (hop_le, thong_bao, payload_dict)
    """
    raw_key, machine_err = load_license_key(env_key)
    if machine_err:
        return False, machine_err, {}
    if not raw_key:
        return False, "Chưa nhập License Key để kích hoạt tool.", {}

    if not raw_key.startswith("PAIS-") or "." not in raw_key:
        return False, "Định dạng LICENSE_KEY không hợp lệ.", {}

    try:
        body = raw_key[len("PAIS-"):]
        payload_b64, sig_b64 = body.split(".", 1)
        sig_bytes = _b64_decode(sig_b64)
        _PUBLIC_KEY.verify(sig_bytes, payload_b64.encode("ascii"))

        payload = json.loads(_b64_decode(payload_b64).decode("utf-8"))
        exp_str = payload.get("exp", "")
        exp_date = date.fromisoformat(exp_str)
    except InvalidSignature:
        return False, "LICENSE_KEY sai chữ ký hoặc không hợp lệ.", {}
    except Exception:
        return False, "LICENSE_KEY bị hỏng hoặc không đọc được.", {}

    key_mid = (payload.get("mid") or "").strip()
    if key_mid and key_mid != get_machine_id():
        return False, "LICENSE_KEY này được cấp riêng cho máy khác, không thể dùng trên máy này.", payload

    today = _get_current_date()
    days_left = (exp_date - today).days
    if days_left < 0:
        return False, f"LICENSE_KEY đã hết hạn vào ngày {exp_str}. Vui lòng gia hạn key mới.", payload

    note = payload.get("note", "")
    note_part = f" ({note})" if note else ""
    return True, f"Key hợp lệ{note_part} — Hạn dùng: {exp_str} (còn {days_left} ngày)", {
        **payload,
        "days_left": days_left,
    }
