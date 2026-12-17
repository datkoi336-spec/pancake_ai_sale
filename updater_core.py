"""
Shared core utilities for Silent Auto Update system.
Handles config loading, MACHINE_ID, protected paths, SHA256, Ed25519 signatures,
file locking, Telegram notifications, and fleet status tracking.
"""
import base64
import fnmatch
import hashlib
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from dotenv import dotenv_values

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_PUBLIC_KEY_B64 = "PEtySk9WG22QeFbQ7qzKVwPwICy7SANdi/BkOG5OUX4="

PROTECTED_EXACT = {
    ".env",
    "license.key",
    "update_config.json",
    "updater_state.json",
    "machines_status.json",
}
PROTECTED_DIRS = {
    "data",
    "logs",
    "venv",
    ".venv",
    "backups",
    "updates",
    "dist",
    ".git",
    "__pycache__",
    ".pytest_cache",
}
PROTECTED_GLOBS = (
    ".env.*",
    "*.db",
    "*.db-shm",
    "*.db-wal",
    "*.sqlite",
    "*.sqlite3",
)


def setup_updater_logger(name: str = "updater", base_dir: Path = BASE_DIR) -> logging.Logger:
    logs_dir = base_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger(name)
    if not log.handlers:
        log.setLevel(logging.INFO)
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
        fh = logging.FileHandler(logs_dir / "updater.log", encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(fh)
        log.addHandler(sh)
    return log


def get_machine_id() -> str:
    """Match app/license.py machine ID generation."""
    raw = f"{platform.node()}|{uuid.getnode()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return {} if default is None else default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {} if default is None else default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def load_update_config(base_dir: Path = BASE_DIR) -> dict:
    cfg_path = base_dir / "update_config.json"
    example_path = base_dir / "update_config.example.json"
    cfg = load_json(example_path, {})
    if cfg_path.exists():
        cfg.update(load_json(cfg_path, {}))
    if not cfg.get("machine_id"):
        cfg["machine_id"] = get_machine_id()
    if not cfg.get("machine_name"):
        cfg["machine_name"] = platform.node() or cfg["machine_id"]
    if not cfg_path.exists() and example_path.exists():
        save_json(cfg_path, cfg)
    return cfg


def get_local_version(base_dir: Path = BASE_DIR) -> str:
    ver_data = load_json(base_dir / "version.json", {})
    if ver_data.get("version"):
        return str(ver_data["version"]).strip()
    env_vals = dotenv_values(base_dir / ".env") if (base_dir / ".env").exists() else {}
    return str(env_vals.get("APP_VERSION") or "1.0.0").strip()


def parse_version(version_str: str) -> tuple[int, ...]:
    clean = (version_str or "0.0.0").strip().lstrip("vV")
    parts = []
    for part in clean.split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer_version(remote_ver: str, local_ver: str) -> bool:
    return parse_version(remote_ver) > parse_version(local_ver)


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _b64_urlsafe_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def verify_release_signature(
    version: str,
    sha256_hex: str,
    signature_b64: str,
    public_key_b64: Optional[str] = None,
) -> bool:
    if not signature_b64 or not sha256_hex or not version:
        return False
    try:
        key_b64 = public_key_b64 or DEFAULT_PUBLIC_KEY_B64
        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(key_b64))
        sig_bytes = _b64_urlsafe_decode(signature_b64.strip())
        message = f"{version.strip()}|{sha256_hex.strip().lower()}".encode("utf-8")
        pub.verify(sig_bytes, message)
        return True
    except (InvalidSignature, Exception):
        return False


def is_protected_relpath(rel_path: str) -> bool:
    """Return True if relative path must NEVER be overwritten or deleted."""
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm:
        return True
    parts = norm.split("/")
    if parts[0] in PROTECTED_DIRS:
        return True
    name = parts[-1]
    if norm in PROTECTED_EXACT or name in PROTECTED_EXACT:
        return True
    for pattern in PROTECTED_GLOBS:
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(norm, pattern):
            return True
    return False


class FileLock:
    """Cross-process file lock (Windows msvcrt / POSIX fcntl fallback)."""

    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._fp = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = open(self.lock_path, "a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt
                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fp.seek(0)
            self._fp.truncate()
            self._fp.write(f"{os.getpid()}\n")
            self._fp.flush()
            return True
        except OSError:
            self.release()
            return False

    def release(self) -> None:
        if self._fp is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    self._fp.seek(0)
                    msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError(f"Lock already held: {self.lock_path}")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


def read_telegram_creds(base_dir: Path = BASE_DIR) -> tuple[str, str]:
    env_file = base_dir / ".env"
    if not env_file.exists():
        return "", ""
    vals = dotenv_values(env_file)
    token = str(vals.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = str(vals.get("TELEGRAM_STAFF_CHAT_ID") or "").strip()
    if token.startswith("your_") or not token or not chat_id:
        return "", ""
    return token, chat_id


def send_telegram_notification(
    text: str,
    base_dir: Path = BASE_DIR,
    config: Optional[dict] = None,
    logger: Optional[logging.Logger] = None,
) -> bool:
    if config and not config.get("telegram_notify", True):
        return False
    token, chat_id = read_telegram_creds(base_dir)
    if not token or not chat_id:
        if logger:
            logger.debug("Telegram not configured in .env; skipping notification.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload_dict = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        import httpx
        with httpx.Client(
            transport=httpx.HTTPTransport(local_address="0.0.0.0"),
            timeout=5.0,
        ) as client:
            resp = client.post(url, json=payload_dict)
            return resp.status_code == 200
    except ImportError:
        pass
    except Exception as exc:
        if logger:
            logger.warning(f"Telegram notification failed: {type(exc).__name__}")
        return False

    payload = json.dumps(payload_dict).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.getcode() == 200
    except Exception as exc:
        if logger:
            logger.warning(f"Telegram notification failed: {type(exc).__name__}")
        return False


def format_update_telegram(
    event_title: str,
    machine_id: str,
    old_version: str,
    new_version: str,
    detail: str = "",
) -> str:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"<b>{event_title}</b>",
        f"• <b>MACHINE_ID:</b> <code>{machine_id}</code>",
        f"• <b>Phiên bản cũ:</b> <code>{old_version}</code>",
        f"• <b>Phiên bản mới:</b> <code>{new_version}</code>",
        f"• <b>Thời gian:</b> <code>{now_str}</code>",
    ]
    if detail:
        lines.append(f"• <b>Chi tiết:</b> {detail}")
    return "\n".join(lines)


def update_machine_status(
    base_dir: Path,
    machine_id: str,
    machine_name: str,
    current_version: str,
    status: str,
    target_version: str = "",
    error: str = "",
    config: Optional[dict] = None,
) -> dict:
    status_file = base_dir / "machines_status.json"
    all_status = load_json(status_file, {"machines": {}})
    if "machines" not in all_status or not isinstance(all_status["machines"], dict):
        all_status = {"machines": {}}

    now_iso = datetime.now(timezone.utc).isoformat()
    entry = {
        "machine_id": machine_id,
        "machine_name": machine_name,
        "current_version": current_version,
        "target_version": target_version or current_version,
        "status": status,
        "last_seen": now_iso,
        "last_seen_epoch": int(time.time()),
        "last_error": error,
    }
    if status in ("success", "failed", "rollback"):
        entry["last_update_at"] = now_iso

    all_status["machines"][machine_id] = entry
    save_json(status_file, all_status)

    report_url = (config or {}).get("status_report_url", "").strip()
    if report_url:
        headers = {"Content-Type": "application/json"}
        tok = (config or {}).get("status_report_token", "").strip()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        try:
            req = urllib.request.Request(
                report_url,
                data=json.dumps(entry).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            urllib.request.urlopen(req, timeout=5.0).close()
        except Exception:
            pass

    return all_status


def run_bat_or_cmd(cmd: list[str], cwd: Path, timeout: int = 60) -> tuple[int, str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=creationflags,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, out.strip()


def stop_application(base_dir: Path, logger: Optional[logging.Logger] = None) -> None:
    bat = base_dir / "stop_app.bat"
    if os.name == "nt" and bat.exists():
        rc, out = run_bat_or_cmd(["cmd", "/c", str(bat)], cwd=base_dir, timeout=30)
        if logger:
            logger.info(f"stop_app.bat exited with {rc}")
    else:
        if logger:
            logger.info("stop_app.bat not applicable on this OS or missing.")


def start_application(base_dir: Path, headless: bool = False, logger: Optional[logging.Logger] = None) -> None:
    bat = base_dir / "start_app.bat"
    if os.name == "nt" and bat.exists():
        cmd = ["cmd", "/c", str(bat)]
        if headless:
            cmd.append("--headless")
        rc, _ = run_bat_or_cmd(cmd, cwd=base_dir, timeout=30)
        if logger:
            logger.info(f"start_app.bat exited with {rc}")
    else:
        if logger:
            logger.info("start_app.bat not applicable on this OS or missing.")
