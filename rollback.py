"""
Rollback Tool - Khoi phuc phien ban truoc do khi cap nhat that bai hoac mat dien giua chung.
Khong bao gio ghi de .env, license.key, database, logs, data, venv.
"""
import argparse
import os
import shutil
import sys
from pathlib import Path
from typing import Optional

from updater_core import (
    BASE_DIR,
    format_update_telegram,
    get_local_version,
    is_protected_relpath,
    load_json,
    load_update_config,
    save_json,
    send_telegram_notification,
    setup_updater_logger,
    start_application,
    stop_application,
    update_machine_status,
)


def find_latest_backup(base_dir: Path = BASE_DIR) -> Optional[Path]:
    backups_dir = base_dir / "backups"
    if not backups_dir.exists():
        return None
    candidates = [p for p in backups_dir.iterdir() if p.is_dir() and p.name.startswith("backup_")]
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def perform_rollback(
    base_dir: Path = BASE_DIR,
    backup_dir: Optional[Path] = None,
    restart_app: bool = True,
    reason: str = "Update failed or interrupted",
    failed_version: str = "",
    logger=None,
) -> tuple[bool, str]:
    log = logger or setup_updater_logger("rollback", base_dir)
    cfg = load_update_config(base_dir)
    machine_id = cfg["machine_id"]
    machine_name = cfg["machine_name"]

    state_file = base_dir / "updater_state.json"
    state = load_json(state_file, {})

    if backup_dir is None:
        state_backup = state.get("backup_dir")
        if state_backup and Path(state_backup).exists():
            backup_dir = Path(state_backup)
        else:
            backup_dir = find_latest_backup(base_dir)

    if backup_dir is None or not backup_dir.exists():
        msg = "Khong tim thay ban sao luu (backup) de rollback."
        log.error(msg)
        return False, msg

    old_version = get_local_version(base_dir)
    restored_ver_data = load_json(backup_dir / "version.json", {})
    target_version = str(restored_ver_data.get("version") or state.get("from_version") or "unknown")
    attempted_version = failed_version or str(state.get("to_version") or old_version)

    log.warning(f"Bat dau rollback tu {attempted_version} ve {target_version} (backup: {backup_dir.name})")

    try:
        stop_application(base_dir, logger=log)

        # Remove files newly introduced by the failed update (if tracked)
        for rel in state.get("added_files", []):
            if is_protected_relpath(rel):
                continue
            target = base_dir / rel
            if target.exists() and target.is_file():
                try:
                    target.unlink()
                except OSError as exc:
                    log.warning(f"Khong the xoa file moi {rel}: {exc}")

        # Restore files from backup (never touching protected paths)
        restored_count = 0
        for src_path in backup_dir.rglob("*"):
            if not src_path.is_file():
                continue
            rel = src_path.relative_to(backup_dir).as_posix()
            if is_protected_relpath(rel):
                continue
            dst_path = base_dir / rel
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dst_path)
            restored_count += 1

        log.info(f"Da khoi phuc {restored_count} file tu {backup_dir.name}")

        if restart_app and cfg.get("auto_restart", True):
            start_application(base_dir, headless=bool(cfg.get("headless_app", False)), logger=log)

        save_json(state_file, {
            "state": "idle",
            "last_rollback_at": state.get("updated_at", ""),
            "restored_version": target_version,
        })

        update_machine_status(
            base_dir=base_dir,
            machine_id=machine_id,
            machine_name=machine_name,
            current_version=target_version,
            status="rollback",
            target_version=attempted_version,
            error=reason,
            config=cfg,
        )

        msg_tg = format_update_telegram(
            event_title="⏪ ROLLBACK PHẦN MỀM",
            machine_id=machine_id,
            old_version=attempted_version,
            new_version=target_version,
            detail=reason,
        )
        send_telegram_notification(msg_tg, base_dir=base_dir, config=cfg, logger=log)

        return True, f"Rollback thanh cong ve phien ban {target_version}"
    except Exception as exc:
        log.error(f"Rollback that bai: {exc}", exc_info=True)
        return False, str(exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Rollback Pancake AI Sale to previous backup")
    parser.add_argument("--backup", default="", help="Specific backup directory path")
    parser.add_argument("--no-restart", action="store_true", help="Do not restart app after rollback")
    parser.add_argument("--reason", default="Manual rollback", help="Reason for rollback")
    args = parser.parse_args()

    bdir = Path(args.backup) if args.backup else None
    ok, msg = perform_rollback(
        base_dir=BASE_DIR,
        backup_dir=bdir,
        restart_app=not args.no_restart,
        reason=args.reason,
    )
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
