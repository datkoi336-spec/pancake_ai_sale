"""
End-to-end tests & simulation for Silent Auto Update system:
- Release packaging (1.0.1) + SHA256 + Ed25519 signature
- Client auto-detection via HTTP server & silent install
- Protection of .env, license.key, SQLite DB, data/, logs/, update_config.json
- Rejection of tampered SHA256 / invalid Ed25519 signature
- Automatic rollback on failed health check
- Crash/power-off recovery on updater startup
- Single-instance lock preventing concurrent updates
- Fleet status tracking & Telegram notification formatting
- Live FastAPI /health check verification
"""
import base64
import functools
import http.server
import json
import shutil
import socketserver
import threading
import time
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from release import create_release
from rollback import perform_rollback
from updater import (
    apply_update,
    check_and_update_once,
    recover_interrupted_update,
)
from updater_core import (
    FileLock,
    compute_sha256,
    format_update_telegram,
    get_local_version,
    is_protected_relpath,
    load_json,
    load_update_config,
    save_json,
    verify_release_signature,
)

@pytest.fixture
def test_signing_keypair(tmp_path, monkeypatch):
    """
    Generate an isolated ephemeral Ed25519 keypair per test run.
    Never depends on or uses the production license_keygen/private_key.pem.
    """
    import integrity
    import updater
    import updater_core

    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")

    key_file = tmp_path / "ephemeral_test_private_key.pem"
    key_file.write_bytes(priv_pem)

    monkeypatch.delenv("RELEASE_PRIVATE_KEY_PEM", raising=False)
    monkeypatch.setattr(updater_core, "DEFAULT_PUBLIC_KEY_B64", pub_b64)
    monkeypatch.setattr(updater, "DEFAULT_PUBLIC_KEY_B64", pub_b64)
    monkeypatch.setattr(integrity, "_PINNED_PUBLIC_KEY_B64", pub_b64)
    return key_file, pub_b64


def _make_mock_client_workspace(root: Path, version: str = "1.0.0", public_key_b64: str = "") -> Path:
    """Create a realistic isolated client directory with secrets, DB, data, and app files."""
    app_dir = root / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "main.py").write_text(f'APP_VERSION = "{version}"\n', encoding="utf-8")
    (app_dir / "business.py").write_text("def ai_sale(): return 'ok'\n", encoding="utf-8")

    (root / "version.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    (root / ".env").write_text(
        "PANCAKE_PAGE_ACCESS_TOKEN=SECRET_PANCAKE_123\n"
        "TELEGRAM_BOT_TOKEN=SECRET_TG_456\n"
        "OPENAI_API_KEY=SECRET_OPENAI_789\n",
        encoding="utf-8",
    )
    (root / "license.key").write_text('{"key":"PAIS-TEST","machine_id":"abc"}', encoding="utf-8")
    (root / "pancake_ai_sale.db").write_bytes(b"SQLITE_ORDER_DATA_DO_NOT_DELETE")
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "orders_backup.csv").write_text("order_id,total\n1001,500000\n", encoding="utf-8")
    (root / "logs").mkdir(exist_ok=True)
    (root / "logs" / "pancake_ai_sale.log").write_text("old log line\n", encoding="utf-8")

    cfg = {
        "machine_id": "TEST-PC-001",
        "machine_name": "QUAY-BAN-HANG-01",
        "version_url": "",
        "check_interval_seconds": 300,
        "app_host": "127.0.0.1",
        "app_port": 8000,
        "health_endpoint": "/health",
        "auto_restart": False,
        "require_signature": True,
        "public_key_b64": public_key_b64 or "TEST_EPHEMERAL_KEY",
        "telegram_notify": False,
        "max_backups": 5,
    }
    save_json(root / "update_config.json", cfg)
    return root


def _make_mock_release_source(root: Path, version: str = "1.0.1", extra_file: str = "new_feature.py") -> Path:
    """Create a master source tree to package as v1.0.1."""
    app_dir = root / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "main.py").write_text(f'APP_VERSION = "{version}"\n', encoding="utf-8")
    (app_dir / "business.py").write_text("def ai_sale(): return 'ok'\n", encoding="utf-8")
    (app_dir / extra_file).write_text("FEATURE = 'v1.0.1'\n", encoding="utf-8")
    # Put dummy secrets in master to verify release.py excludes them!
    (root / ".env").write_text("MASTER_SECRET_MUST_NOT_LEAK=1\n", encoding="utf-8")
    (root / "pancake_ai_sale.db").write_bytes(b"MASTER_DB_MUST_NOT_LEAK")
    (root / "version.json").write_text(json.dumps({"version": "1.0.0"}), encoding="utf-8")
    save_json(root / "update_config.json", {"machine_id": "MASTER", "telegram_notify": False})
    return root


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def test_protected_paths_rules():
    assert is_protected_relpath(".env")
    assert is_protected_relpath(".env.production")
    assert is_protected_relpath("license.key")
    assert is_protected_relpath("pancake_ai_sale.db")
    assert is_protected_relpath("pancake_ai_sale.db-wal")
    assert is_protected_relpath("data/products.xlsx")
    assert is_protected_relpath("logs/pancake_ai_sale.log")
    assert is_protected_relpath("venv/Scripts/python.exe")
    assert is_protected_relpath("update_config.json")
    assert not is_protected_relpath("app/main.py")
    assert not is_protected_relpath("requirements.txt")


def test_release_package_and_http_auto_update_simulation(tmp_path, test_signing_keypair):
    """Simulate full v1.0.1 release -> HTTP server -> client auto-detect, verify, install & preserve data."""
    priv_key_path, pub_b64 = test_signing_keypair
    master_dir = _make_mock_release_source(tmp_path / "master", version="1.0.1")
    client_dir = _make_mock_client_workspace(tmp_path / "client", version="1.0.0", public_key_b64=pub_b64)

    # Serve master_dir over local HTTP server to simulate GitHub raw + Release download
    handler = functools.partial(_QuietHandler, directory=str(master_dir))
    with socketserver.TCPServer(("127.0.0.1", 0), handler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            manifest = create_release(
                version="1.0.1",
                changelog="Simulate v1.0.1 release",
                base_dir=master_dir,
                key_path=priv_key_path,
                skip_tests=True,
                publish=False,
                notify=False,
                download_url_override=f"http://127.0.0.1:{port}/dist/pancake_ai_sale-v1.0.1.zip",
            )

            # Verify zip excluded secrets, DB, and raw .py source (compiled to .pyc + integrity.sig)
            zip_path = master_dir / "dist" / "pancake_ai_sale-v1.0.1.zip"
            assert zip_path.exists()
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = set(zf.namelist())
                assert "app/main.pyc" in names
                assert "app/new_feature.pyc" in names
                assert "integrity.sig" in names
                assert "app/main.py" not in names
                assert ".env" not in names
                assert "pancake_ai_sale.db" not in names

            # Verify signature is valid
            assert verify_release_signature(manifest["version"], manifest["sha256"], manifest["signature"])

            # Point client to local HTTP manifest
            cfg = load_update_config(client_dir)
            cfg["version_url"] = f"http://127.0.0.1:{port}/version.json"
            save_json(client_dir / "update_config.json", cfg)

            # Run apply_update (with skip_restart/skip_health_check=True since no uvicorn on port 8000 in unit test)
            ok, msg = apply_update(
                manifest,
                base_dir=client_dir,
                cfg=cfg,
                skip_restart=True,
                skip_health_check=True,
            )
            assert ok, f"Update failed: {msg}"

            # Assert new version & new compiled file installed
            assert get_local_version(client_dir) == "1.0.1"
            assert (client_dir / "app" / "new_feature.pyc").exists()
            assert (client_dir / "integrity.sig").exists()

            # Assert protected data & secrets are 100% intact
            assert "SECRET_PANCAKE_123" in (client_dir / ".env").read_text(encoding="utf-8")
            assert "SECRET_TG_456" in (client_dir / ".env").read_text(encoding="utf-8")
            assert (client_dir / "pancake_ai_sale.db").read_bytes() == b"SQLITE_ORDER_DATA_DO_NOT_DELETE"
            assert (client_dir / "data" / "orders_backup.csv").exists()
            assert "old log line" in (client_dir / "logs" / "pancake_ai_sale.log").read_text(encoding="utf-8")
            assert load_json(client_dir / "update_config.json")["machine_id"] == "TEST-PC-001"

            # Assert fleet status recorded success
            machines = load_json(client_dir / "machines_status.json")["machines"]
            assert machines["TEST-PC-001"]["status"] == "success"
            assert machines["TEST-PC-001"]["current_version"] == "1.0.1"
        finally:
            httpd.shutdown()


def test_reject_tampered_sha256_and_invalid_signature(tmp_path, test_signing_keypair):
    priv_key_path, pub_b64 = test_signing_keypair
    master_dir = _make_mock_release_source(tmp_path / "master", version="1.0.1")
    client_dir = _make_mock_client_workspace(tmp_path / "client", version="1.0.0", public_key_b64=pub_b64)
    manifest = create_release(
        version="1.0.1",
        base_dir=master_dir,
        key_path=priv_key_path,
        skip_tests=True,
        publish=False,
        notify=False,
        download_url_override=str(master_dir / "dist" / "pancake_ai_sale-v1.0.1.zip"),
    )
    cfg = load_update_config(client_dir)

    # 1. Tampered SHA256
    bad_sha_manifest = dict(manifest, sha256="0" * 64)
    ok, err = apply_update(bad_sha_manifest, base_dir=client_dir, cfg=cfg, skip_restart=True, skip_health_check=True)
    assert not ok
    assert "SHA256" in err
    assert get_local_version(client_dir) == "1.0.0"

    # 2. Invalid Ed25519 signature
    bad_sig_manifest = dict(manifest, signature="AAAA_FORGED_SIGNATURE_AAAA")
    ok, err = apply_update(bad_sig_manifest, base_dir=client_dir, cfg=cfg, skip_restart=True, skip_health_check=True)
    assert not ok
    assert "Chu ky so" in err
    assert get_local_version(client_dir) == "1.0.0"


def test_auto_rollback_when_health_check_fails(tmp_path, test_signing_keypair):
    """When health check fails after installing v1.0.1, updater must rollback to v1.0.0 and keep .env/DB."""
    priv_key_path, pub_b64 = test_signing_keypair
    master_dir = _make_mock_release_source(tmp_path / "master", version="1.0.1")
    client_dir = _make_mock_client_workspace(tmp_path / "client", version="1.0.0", public_key_b64=pub_b64)
    manifest = create_release(
        version="1.0.1",
        base_dir=master_dir,
        key_path=priv_key_path,
        skip_tests=True,
        publish=False,
        notify=False,
        download_url_override=str(master_dir / "dist" / "pancake_ai_sale-v1.0.1.zip"),
    )
    cfg = load_update_config(client_dir)
    # Point health check to an unused port so health check fails deterministically
    cfg["app_port"] = 59999
    save_json(client_dir / "update_config.json", cfg)

    # Run with skip_health_check=False (will fail fast on closed port? Let's monkeypatch check_health retries or use fast failure)
    import updater
    orig_check = updater.check_health
    updater.check_health = lambda **kwargs: (False, {"error": "Simulated startup crash"})
    try:
        ok, err = apply_update(manifest, base_dir=client_dir, cfg=cfg, skip_restart=True, skip_health_check=False)
    finally:
        updater.check_health = orig_check

    assert not ok
    assert "Health check" in err
    # Must be rolled back to 1.0.0!
    assert get_local_version(client_dir) == "1.0.0"
    assert 'APP_VERSION = "1.0.0"' in (client_dir / "app" / "main.py").read_text(encoding="utf-8")
    assert not (client_dir / "app" / "new_feature.py").exists()
    assert not (client_dir / "app" / "new_feature.pyc").exists()
    # Secrets & DB intact
    assert "SECRET_PANCAKE_123" in (client_dir / ".env").read_text(encoding="utf-8")
    assert (client_dir / "pancake_ai_sale.db").read_bytes() == b"SQLITE_ORDER_DATA_DO_NOT_DELETE"
    assert load_json(client_dir / "machines_status.json")["machines"]["TEST-PC-001"]["status"] == "rollback"


def test_crash_recovery_on_startup(tmp_path):
    """If power went out during 'extracting', recover_interrupted_update restores backup."""
    client_dir = _make_mock_client_workspace(tmp_path / "client", version="1.0.0")
    backup_dir = client_dir / "backups" / "backup_v1.0.0_20261203"
    backup_dir.mkdir(parents=True)
    (backup_dir / "app").mkdir()
    (backup_dir / "app" / "main.py").write_text('APP_VERSION = "1.0.0"\n', encoding="utf-8")
    (backup_dir / "version.json").write_text(json.dumps({"version": "1.0.0"}), encoding="utf-8")

    # Simulate corrupted partial 1.0.1 state on disk
    (client_dir / "app" / "main.py").write_text("CORRUPTED_HALF_WRITTEN", encoding="utf-8")
    save_json(client_dir / "updater_state.json", {
        "state": "extracting",
        "from_version": "1.0.0",
        "to_version": "1.0.1",
        "backup_dir": str(backup_dir),
        "added_files": [],
    })

    # Disable auto_restart in test
    cfg = load_update_config(client_dir)
    cfg["auto_restart"] = False
    save_json(client_dir / "update_config.json", cfg)

    recover_interrupted_update(client_dir)

    assert load_json(client_dir / "updater_state.json")["state"] == "idle"
    assert 'APP_VERSION = "1.0.0"' in (client_dir / "app" / "main.py").read_text(encoding="utf-8")


def test_single_instance_lock_prevents_concurrent_runs(tmp_path):
    lock_path = tmp_path / "updater.lock"
    lock1 = FileLock(lock_path)
    lock2 = FileLock(lock_path)
    assert lock1.acquire() is True
    assert lock2.acquire() is False
    lock1.release()
    assert lock2.acquire() is True
    lock2.release()


def test_telegram_notification_format():
    msg = format_update_telegram("✅ CẬP NHẬT THÀNH CÔNG", "PC-01", "1.0.0", "1.0.1")
    assert "PC-01" in msg
    assert "1.0.0" in msg
    assert "1.0.1" in msg
    assert "Thời gian" in msg


def test_live_api_health_endpoint():
    from app.main import app
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "version" in data


def test_anti_tamper_integrity_check(tmp_path, test_signing_keypair):
    from integrity import compile_and_sign_dir, verify_integrity_manifest

    priv_key_path, _ = test_signing_keypair
    pkg = _make_mock_release_source(tmp_path / "protected", version="1.0.0")
    compile_and_sign_dir(pkg, priv_key_path)

    # 1. Valid compiled & signed package passes
    ok, msg = verify_integrity_manifest(pkg)
    assert ok, msg
    assert not (pkg / "app" / "main.py").exists()
    assert (pkg / "app" / "main.pyc").exists()

    # 2. Tampering with .pyc fails
    orig_bytes = (pkg / "app" / "main.pyc").read_bytes()
    (pkg / "app" / "main.pyc").write_bytes(orig_bytes + b"TAMPER")
    ok, msg = verify_integrity_manifest(pkg)
    assert not ok
    assert "chinh sua" in msg
    (pkg / "app" / "main.pyc").write_bytes(orig_bytes)

    # 3. Dropping a fake .py override fails
    (pkg / "app" / "main.py").write_text("print('cracked')\n", encoding="utf-8")
    ok, msg = verify_integrity_manifest(pkg)
    assert not ok
    assert ".py" in msg
    (pkg / "app" / "main.py").unlink()

    # 4. Deleting integrity.sig on compiled build fails
    (pkg / "integrity.sig").unlink()
    ok, msg = verify_integrity_manifest(pkg)
    assert not ok
    assert "integrity.sig" in msg
