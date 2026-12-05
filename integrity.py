"""
Code Integrity & Anti-Tamper Verification (Ed25519).
Dam bao chi may chu so huu private_key.pem moi co the chinh sua va dong goi code.
"""
import base64
import hashlib
import json
from pathlib import Path
from typing import Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

BASE_DIR = Path(__file__).resolve().parent
_PINNED_PUBLIC_KEY_B64 = "PEtySk9WG22QeFbQ7qzKVwPwICy7SANdi/BkOG5OUX4="

_CODE_ROOT_PREFIXES = ("app/",)
_CODE_ROOT_FILES = {
    "app_launcher.py",
    "app_launcher.pyc",
    "updater.py",
    "updater.pyc",
    "updater_core.py",
    "updater_core.pyc",
    "rollback.py",
    "rollback.pyc",
    "health_check.py",
    "health_check.pyc",
    "integrity.py",
    "integrity.pyc",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _b64_urlsafe_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _collect_code_files(root_dir: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for item in sorted(root_dir.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(root_dir).as_posix()
        if "__pycache__" in rel.split("/"):
            continue
        if rel in _CODE_ROOT_FILES or any(rel.startswith(p) for p in _CODE_ROOT_PREFIXES):
            if item.suffix in (".py", ".pyc"):
                hashes[rel] = _sha256_file(item)
    return hashes


def generate_integrity_manifest(root_dir: Path, priv_key_path: Path) -> Path:
    """Sign all code files in root_dir and write integrity.sig."""
    import os
    pem_env = os.environ.get("RELEASE_PRIVATE_KEY_PEM", "").strip()
    if pem_env:
        priv = serialization.load_pem_private_key(pem_env.encode("utf-8"), password=None)
    elif priv_key_path.exists():
        with open(priv_key_path, "rb") as f:
            priv = serialization.load_pem_private_key(f.read(), password=None)
    else:
        raise FileNotFoundError(
            f"Khong tim thay private key tai {priv_key_path} va khong co bien moi truong RELEASE_PRIVATE_KEY_PEM"
        )

    files = _collect_code_files(root_dir)
    payload_bytes = json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig = priv.sign(payload_bytes)
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")

    out_path = root_dir / "integrity.sig"
    out_path.write_text(
        json.dumps({"files": files, "signature": sig_b64}, indent=2),
        encoding="utf-8",
    )
    return out_path


def verify_integrity_manifest(root_dir: Path = BASE_DIR) -> Tuple[bool, str]:
    """
    Verify integrity.sig against pinned Ed25519 public key.
    In compiled client builds (where app/main.pyc exists without app/main.py),
    missing or invalid integrity.sig is strictly rejected.
    """
    sig_file = root_dir / "integrity.sig"
    is_compiled_build = (root_dir / "app" / "main.pyc").exists() and not (root_dir / "app" / "main.py").exists()

    if not sig_file.exists():
        if is_compiled_build:
            return False, "Thieu file xac thuc toan ven (integrity.sig)."
        # Dev mode on master machine with raw .py source
        return True, "Dev mode"

    try:
        data = json.loads(sig_file.read_text(encoding="utf-8"))
        files = data.get("files")
        sig_b64 = str(data.get("signature") or "").strip()
        if not isinstance(files, dict) or not sig_b64:
            return False, "File integrity.sig khong hop le."

        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(_PINNED_PUBLIC_KEY_B64))
        payload_bytes = json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
        pub.verify(_b64_urlsafe_decode(sig_b64), payload_bytes)
    except (InvalidSignature, Exception):
        return False, "Chu ky toan ven ma nguon (Ed25519) khong hop le!"

    # Verify every signed file matches its SHA256 and no .py override was injected
    for rel, expected_hash in files.items():
        target = root_dir / rel
        if not target.exists():
            return False, f"Thieu file he thong: {rel}"
        if _sha256_file(target) != expected_hash:
            return False, f"File da bi chinh sua trai phep: {rel}"
        if rel.endswith(".pyc"):
            py_override = target.with_suffix(".py")
            if py_override.exists() and rel[:-1] not in files:
                return False, f"Phat hien file .py chen trai phep: {py_override.name}"

    return True, "OK"


def compile_and_sign_dir(staging_dir: Path, priv_key_path: Path) -> Path:
    """
    Compile all .py files in staging_dir to .pyc (legacy layout, no .py source),
    remove .py sources that have .pyc equivalents, and generate integrity.sig.
    """
    import compileall

    compileall.compile_dir(str(staging_dir), legacy=True, optimize=0, quiet=1)
    for py_file in list(staging_dir.rglob("*.py")):
        pyc_file = py_file.with_suffix(".pyc")
        if pyc_file.exists():
            py_file.unlink()
    return generate_integrity_manifest(staging_dir, priv_key_path)
