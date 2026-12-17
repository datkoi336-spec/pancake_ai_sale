"""
Silent Auto Updater - Chay doc lap voi ung dung chinh.
- Kiem tra phien ban moi moi 5 phut (cau hinh trong update_config.json).
- Tu dong phuc hoi neu may bi tat giua chung khi dang cap nhat.
- Xac minh SHA256 va chu ky so Ed25519 truoc khi cai dat.
- Sao luu, cai dat im lang, khoi dong lai, kiem tra suc khoe va tu dong rollback neu loi.
- Khong bao gio ghi de .env, license.key, database, logs, data.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from health_check import check_health
from rollback import perform_rollback
from updater_core import (
    BASE_DIR,
    DEFAULT_PUBLIC_KEY_B64,
    FileLock,
    compute_sha256,
    format_update_telegram,
    get_local_version,
    is_newer_version,
    is_protected_relpath,
    load_json,
    load_update_config,
    save_json,
    send_telegram_notification,
    setup_updater_logger,
    start_application,
    stop_application,
    update_machine_status,
    verify_release_signature,
)


def _get_ipv4_httpx_client(timeout: float):
    """Tạo httpx.Client ép dùng IPv4 (tránh treo 40-120s do IPv6 hoặc lỗi SSL trên Windows Server cũ)."""
    try:
        import httpx
        return httpx.Client(
            transport=httpx.HTTPTransport(local_address="0.0.0.0"),
            timeout=timeout,
            follow_redirects=True,
        )
    except Exception:
        return None


def _get_ssl_context():
    """SSL context ưu tiên certifi cho urllib fallback trên Windows Server cũ."""
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def fetch_remote_manifest(version_url: str, timeout: float = 15.0) -> dict:
    if version_url.startswith("file://"):
        local_path = Path(urllib.request.url2pathname(version_url[7:]))
        with open(local_path, "r", encoding="utf-8") as f:
            return json.load(f)
    if os.path.exists(version_url):
        with open(version_url, "r", encoding="utf-8") as f:
            return json.load(f)

    headers = {"User-Agent": "PancakeAISale-Updater/1.0", "Cache-Control": "no-cache"}
    client = _get_ipv4_httpx_client(timeout)
    if client is not None:
        with client:
            resp = client.get(version_url, headers=headers)
            resp.raise_for_status()
            return resp.json()

    req = urllib.request.Request(version_url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout, context=_get_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_file(url: str, dest_path: Path, timeout: float = 120.0) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if url.startswith("file://"):
        src = Path(urllib.request.url2pathname(url[7:]))
        shutil.copy2(src, dest_path)
        return
    if os.path.exists(url):
        shutil.copy2(Path(url), dest_path)
        return

    headers = {"User-Agent": "PancakeAISale-Updater/1.0"}
    client = _get_ipv4_httpx_client(timeout)
    if client is not None:
        with client:
            with client.stream("GET", url, headers=headers) as resp:
                resp.raise_for_status()
                with open(dest_path, "wb") as out:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if chunk:
                            out.write(chunk)
        return

    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout, context=_get_ssl_context()) as resp, open(dest_path, "wb") as out:
        shutil.copyfileobj(resp, out, length=65536)


def is_app_safe_to_update(base_dir: Path, cfg: dict, wait_seconds: int = 30, logger=None) -> bool:
    """Check if no critical task lock exists and app is not reporting busy."""
    busy_lock = base_dir / "data" / "busy.lock"
    host = cfg.get("app_host", "127.0.0.1")
    port = int(cfg.get("app_port", 8000))
    endpoint = cfg.get("health_endpoint", "/health")
    health_url = f"http://{host}:{port}{endpoint}"

    deadline = time.monotonic() + max(0, wait_seconds)
    while True:
        busy = busy_lock.exists()
        if not busy:
            ok, info = check_health(url=health_url, retries=1, interval=0.5, timeout=2.0)
            if ok and info.get("data", {}).get("busy") is True:
                busy = True
        if not busy:
            return True
        if time.monotonic() >= deadline:
            if logger:
                logger.warning("Ung dung dang ban xu ly tac vu quan trong, hoan cap nhat sang chu ky sau.")
            return False
        time.sleep(2)


def create_backup(base_dir: Path, current_version: str, max_backups: int = 5, logger=None) -> Path:
    backups_dir = base_dir / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = backups_dir / f"backup_v{current_version}_{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=True)

    count = 0
    for item in base_dir.rglob("*"):
        if not item.is_file():
            continue
        rel = item.relative_to(base_dir).as_posix()
        if is_protected_relpath(rel):
            continue
        dst = backup_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, dst)
        count += 1

    # Also copy version.json explicitly
    ver_file = base_dir / "version.json"
    if ver_file.exists():
        shutil.copy2(ver_file, backup_dir / "version.json")

    if logger:
        logger.info(f"Da sao luu {count} file vao {backup_dir.name}")

    # Prune old backups
    all_backups = sorted(
        [p for p in backups_dir.iterdir() if p.is_dir() and p.name.startswith("backup_")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old_b in all_backups[max(1, max_backups):]:
        shutil.rmtree(old_b, ignore_errors=True)

    return backup_dir


def _install_requirements_if_needed(base_dir: Path, old_req_hash: str, logger=None) -> None:
    req_file = base_dir / "requirements.txt"
    if not req_file.exists():
        return
    new_hash = compute_sha256(req_file)
    if new_hash == old_req_hash:
        return
    pip_py = base_dir / "venv" / "Scripts" / "python.exe"
    if not pip_py.exists():
        return
    if logger:
        logger.info("requirements.txt thay doi, dang cap nhat thu vien...")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    subprocess.run(
        [str(pip_py), "-m", "pip", "install", "-r", str(req_file), "--quiet"],
        cwd=str(base_dir),
        capture_output=True,
        timeout=300,
        creationflags=creationflags,
    )


def recover_interrupted_update(base_dir: Path = BASE_DIR, logger=None) -> None:
    """If previous update crashed/powered off mid-flight, automatically rollback."""
    log = logger or setup_updater_logger("updater", base_dir)
    state_file = base_dir / "updater_state.json"
    state = load_json(state_file, {})
    if state.get("state") in ("updating", "extracting", "restarting"):
        log.warning(f"Phat hien cap nhat bi gian doan o trang thai '{state.get('state')}'. Dang tu dong phuc hoi...")
        perform_rollback(
            base_dir=base_dir,
            restart_app=True,
            reason="Phuc hoi tu dong sau khi mat dien/tat may giua luc cap nhat",
            failed_version=str(state.get("to_version") or ""),
            logger=log,
        )


def apply_update(
    manifest: dict,
    base_dir: Path = BASE_DIR,
    cfg: Optional[dict] = None,
    skip_restart: bool = False,
    skip_health_check: bool = False,
    logger=None,
) -> tuple[bool, str]:
    log = logger or setup_updater_logger("updater", base_dir)
    cfg = cfg or load_update_config(base_dir)
    machine_id = cfg["machine_id"]
    machine_name = cfg["machine_name"]

    old_version = get_local_version(base_dir)
    new_version = str(manifest.get("version") or "").strip()
    download_url = str(manifest.get("download_url") or "").strip()
    expected_sha256 = str(manifest.get("sha256") or "").strip().lower()
    signature = str(manifest.get("signature") or "").strip()

    if not new_version or not download_url or not expected_sha256:
        return False, "Manifest thieu version, download_url hoac sha256"

    update_lock_path = base_dir / "updates" / "update_in_progress.lock"
    with FileLock(update_lock_path):
        downloads_dir = base_dir / "updates" / "downloads"
        staging_dir = base_dir / "updates" / "staging"
        zip_path = downloads_dir / f"pancake_ai_sale-v{new_version}.zip"
        state_file = base_dir / "updater_state.json"

        try:
            # 1. Download
            log.info(f"Dang tai phien ban {new_version} tu {download_url}...")
            download_file(download_url, zip_path)

            # 2. Verify SHA256
            actual_sha256 = compute_sha256(zip_path).lower()
            if actual_sha256 != expected_sha256:
                zip_path.unlink(missing_ok=True)
                err = f"SHA256 khong khop! expected={expected_sha256[:12]} actual={actual_sha256[:12]}"
                log.error(err)
                update_machine_status(base_dir, machine_id, machine_name, old_version, "failed", new_version, err, cfg)
                send_telegram_notification(
                    format_update_telegram("❌ CẬP NHẬT THẤT BẠI (SHA256)", machine_id, old_version, new_version, err),
                    base_dir, cfg, log,
                )
                return False, err

            # 3. Verify Ed25519 Signature (pinned public key - cannot be overridden via update_config.json)
            if cfg.get("require_signature", True):
                if not verify_release_signature(new_version, actual_sha256, signature, DEFAULT_PUBLIC_KEY_B64):
                    zip_path.unlink(missing_ok=True)
                    err = "Chu ky so (Ed25519) khong hop le! Tu choi cai dat."
                    log.error(err)
                    update_machine_status(base_dir, machine_id, machine_name, old_version, "failed", new_version, err, cfg)
                    send_telegram_notification(
                        format_update_telegram("❌ CẬP NHẬT BỊ TỪ CHỐI (CHỮ KÝ LỖI)", machine_id, old_version, new_version, err),
                        base_dir, cfg, log,
                    )
                    return False, err

            # 4. Safe state check
            if not is_app_safe_to_update(base_dir, cfg, wait_seconds=20, logger=log):
                return False, "Ung dung dang ban xu ly tac vu quan trong"

            # 5. Notify Telegram: Starting update
            update_machine_status(base_dir, machine_id, machine_name, old_version, "updating", new_version, "", cfg)
            send_telegram_notification(
                format_update_telegram("🔄 BẮT ĐẦU CẬP NHẬT", machine_id, old_version, new_version),
                base_dir, cfg, log,
            )

            # 6. Backup current version
            old_req_hash = compute_sha256(base_dir / "requirements.txt") if (base_dir / "requirements.txt").exists() else ""
            backup_dir = create_backup(base_dir, old_version, max_backups=int(cfg.get("max_backups", 5)), logger=log)

            save_json(state_file, {
                "state": "updating",
                "from_version": old_version,
                "to_version": new_version,
                "backup_dir": str(backup_dir),
                "added_files": [],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            })

            # 7. Stop running app
            stop_application(base_dir, logger=log)

            # 8. Extract to staging
            save_json(state_file, {
                "state": "extracting",
                "from_version": old_version,
                "to_version": new_version,
                "backup_dir": str(backup_dir),
                "added_files": [],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            })
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            staging_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(staging_dir)

            # Handle zip with single top-level folder if present
            entries = list(staging_dir.iterdir())
            src_root = entries[0] if (len(entries) == 1 and entries[0].is_dir() and not (staging_dir / "app").exists()) else staging_dir

            added_files = []
            copied_count = 0
            for src_file in src_root.rglob("*"):
                if not src_file.is_file():
                    continue
                rel = src_file.relative_to(src_root).as_posix()
                if is_protected_relpath(rel):
                    continue
                dst_file = base_dir / rel
                if not dst_file.exists():
                    added_files.append(rel)
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)
                copied_count += 1

            log.info(f"Da giai nen va cai dat {copied_count} file cho v{new_version}")

            # Update state with added_files in case restart fails
            save_json(state_file, {
                "state": "restarting",
                "from_version": old_version,
                "to_version": new_version,
                "backup_dir": str(backup_dir),
                "added_files": added_files,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            })

            # Update dependencies if requirements.txt changed
            _install_requirements_if_needed(base_dir, old_req_hash, logger=log)

            # Write manifest version.json
            save_json(base_dir / "version.json", manifest)

            # 9. Restart app & Health check
            if not skip_restart and cfg.get("auto_restart", True):
                start_application(base_dir, headless=bool(cfg.get("headless_app", False)), logger=log)

            if not skip_health_check:
                host = cfg.get("app_host", "127.0.0.1")
                port = int(cfg.get("app_port", 8000))
                endpoint = cfg.get("health_endpoint", "/health")
                health_url = f"http://{host}:{port}{endpoint}"
                healthy, info = check_health(url=health_url, retries=15, interval=2.0, timeout=3.0)
                if not healthy:
                    err = f"Health check that bai sau cap nhat: {info.get('error', 'unknown')}"
                    log.error(err)
                    send_telegram_notification(
                        format_update_telegram("❌ CẬP NHẬT THẤT BẠI", machine_id, old_version, new_version, err),
                        base_dir, cfg, log,
                    )
                    perform_rollback(
                        base_dir=base_dir,
                        backup_dir=backup_dir,
                        restart_app=not skip_restart,
                        reason=err,
                        failed_version=new_version,
                        logger=log,
                    )
                    return False, err

            # 10. Success!
            save_json(state_file, {
                "state": "idle",
                "current_version": new_version,
                "last_update_at": datetime.now(timezone.utc).isoformat(),
            })
            update_machine_status(base_dir, machine_id, machine_name, new_version, "success", new_version, "", cfg)
            send_telegram_notification(
                format_update_telegram("✅ CẬP NHẬT THÀNH CÔNG", machine_id, old_version, new_version),
                base_dir, cfg, log,
            )
            log.info(f"Cap nhat thanh cong tu v{old_version} -> v{new_version}")
            return True, f"Updated to {new_version}"

        except Exception as exc:
            err = f"Loi trong qua trinh cap nhat: {exc}"
            log.error(err, exc_info=True)
            send_telegram_notification(
                format_update_telegram("❌ CẬP NHẬT THẤT BẠI", machine_id, old_version, new_version, err),
                base_dir, cfg, log,
            )
            state = load_json(state_file, {})
            if state.get("backup_dir") and Path(state["backup_dir"]).exists():
                perform_rollback(
                    base_dir=base_dir,
                    backup_dir=Path(state["backup_dir"]),
                    restart_app=not skip_restart,
                    reason=err,
                    failed_version=new_version,
                    logger=log,
                )
            else:
                update_machine_status(base_dir, machine_id, machine_name, old_version, "failed", new_version, err, cfg)
            return False, err


def check_and_update_once(base_dir: Path = BASE_DIR, logger=None) -> bool:
    log = logger or setup_updater_logger("updater", base_dir)
    cfg = load_update_config(base_dir)
    machine_id = cfg["machine_id"]
    machine_name = cfg["machine_name"]
    local_ver = get_local_version(base_dir)

    version_url = str(cfg.get("version_url") or "").strip()
    if not version_url or "YOUR_GITHUB_USER" in version_url:
        log.debug("version_url chua duoc cau hinh trong update_config.json.")
        update_machine_status(base_dir, machine_id, machine_name, local_ver, "idle", local_ver, "", cfg)
        return False

    try:
        manifest = fetch_remote_manifest(version_url)
    except Exception as exc:
        log.warning(f"Khong the kiem tra phien ban moi: {exc}")
        update_machine_status(base_dir, machine_id, machine_name, local_ver, "online", local_ver, str(exc), cfg)
        return False

    remote_ver = str(manifest.get("version") or "").strip()
    if not remote_ver:
        return False

    if is_newer_version(remote_ver, local_ver):
        log.info(f"Phat hien phien ban moi: v{remote_ver} (hien tai: v{local_ver})")
        ok, _ = apply_update(manifest, base_dir=base_dir, cfg=cfg, logger=log)
        return ok
    else:
        update_machine_status(base_dir, machine_id, machine_name, local_ver, "online", local_ver, "", cfg)
        return False


def print_fleet_status(base_dir: Path = BASE_DIR) -> None:
    cfg = load_update_config(base_dir)
    threshold = int(cfg.get("offline_threshold_seconds", 900))
    data = load_json(base_dir / "machines_status.json", {"machines": {}})
    machines = data.get("machines", {})
    now_epoch = int(time.time())
    print(f"{'MACHINE_ID':<18} {'NAME':<18} {'VERSION':<10} {'STATUS':<12} {'LAST_SEEN'}")
    print("-" * 80)
    for mid, info in machines.items():
        last_epoch = int(info.get("last_seen_epoch") or 0)
        status = info.get("status", "unknown")
        if last_epoch and (now_epoch - last_epoch) > threshold:
            status = "offline"
        print(
            f"{mid:<18} {str(info.get('machine_name', ''))[:17]:<18} "
            f"{str(info.get('current_version', '')):<10} {status:<12} {info.get('last_seen', '')}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Pancake AI Sale Silent Auto Updater")
    parser.add_argument("--once", action="store_true", help="Check once and exit")
    parser.add_argument("--fleet-status", action="store_true", help="Print tracked machines status")
    args = parser.parse_args()

    if args.fleet_status:
        print_fleet_status(BASE_DIR)
        return 0

    log = setup_updater_logger("updater", BASE_DIR)
    from integrity import verify_integrity_manifest
    int_ok, int_msg = verify_integrity_manifest(BASE_DIR)
    if not int_ok:
        log.error(f"Code integrity check failed: {int_msg}")
        return 1

    daemon_lock = FileLock(BASE_DIR / "updates" / "updater.lock")
    if not daemon_lock.acquire():
        log.info("Updater da dang chay o mot tien trinh khac. Thoat de tranh chay trung.")
        return 0

    try:
        log.info(f"Khoi dong Silent Auto Updater (MACHINE_ID={load_update_config(BASE_DIR)['machine_id']})")
        recover_interrupted_update(BASE_DIR, logger=log)

        if args.once:
            check_and_update_once(BASE_DIR, logger=log)
            return 0

        while True:
            cfg = load_update_config(BASE_DIR)
            interval = max(30, int(cfg.get("check_interval_seconds", 300)))
            check_and_update_once(BASE_DIR, logger=log)
            time.sleep(interval)
    except KeyboardInterrupt:
        log.info("Updater dung boi nguoi dung.")
        return 0
    finally:
        daemon_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
