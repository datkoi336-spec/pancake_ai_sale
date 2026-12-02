"""
One-Command Release Tool - Chay tren may chu chinh de dong goi, ky so va phat hanh phien ban moi.
Vi du:
    python release.py --version 1.0.1 --changelog "Sua loi va toi uu AI" --publish
    python release.py --bump patch --changelog "Ban va loi nho"
"""
import argparse
import base64
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization

from integrity import compile_and_sign_dir

from updater_core import (
    BASE_DIR,
    compute_sha256,
    format_update_telegram,
    get_local_version,
    is_protected_relpath,
    load_json,
    load_update_config,
    parse_version,
    save_json,
    send_telegram_notification,
    setup_updater_logger,
)

DEFAULT_PRIV_KEY = BASE_DIR.parent / "license_keygen" / "private_key.pem"


def bump_version(current: str, part: str = "patch") -> str:
    major, minor, patch = parse_version(current)[:3]
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def sign_release(version: str, sha256_hex: str, key_path: Path) -> str:
    pem_env = os.environ.get("RELEASE_PRIVATE_KEY_PEM", "").strip()
    if pem_env:
        priv = serialization.load_pem_private_key(pem_env.encode("utf-8"), password=None)
    elif key_path.exists():
        with open(key_path, "rb") as f:
            priv = serialization.load_pem_private_key(f.read(), password=None)
    else:
        raise FileNotFoundError(
            f"Khong tim thay private key tai {key_path} va khong co bien moi truong RELEASE_PRIVATE_KEY_PEM"
        )
    message = f"{version.strip()}|{sha256_hex.strip().lower()}".encode("utf-8")
    sig = priv.sign(message)
    return base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")


def update_app_version_files(base_dir: Path, new_version: str) -> None:
    config_py = base_dir / "app" / "config.py"
    if config_py.exists():
        text = config_py.read_text(encoding="utf-8")
        new_text = re.sub(
            r'(APP_VERSION:\s*str\s*=\s*")[^"]*(")',
            rf'\g<1>{new_version}\g<2>',
            text,
            count=1,
        )
        if new_text != text:
            config_py.write_text(new_text, encoding="utf-8")

    env_example = base_dir / ".env.example"
    if env_example.exists():
        text = env_example.read_text(encoding="utf-8")
        new_text = re.sub(
            r'^(APP_VERSION=).*$',
            rf'\g<1>{new_version}',
            text,
            count=1,
            flags=re.MULTILINE,
        )
        if new_text != text:
            env_example.write_text(new_text, encoding="utf-8")


def build_release_zip(
    base_dir: Path,
    version: str,
    key_path: Path = DEFAULT_PRIV_KEY,
    compile_bytecode: bool = True,
) -> Path:
    dist_dir = base_dir / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    zip_path = dist_dir / f"pancake_ai_sale-v{version}.zip"
    if zip_path.exists():
        zip_path.unlink()

    master_only = {"release.py", "build_client_package.py"}
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp) / "pkg"
        staging.mkdir(parents=True, exist_ok=True)
        for item in sorted(base_dir.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(base_dir).as_posix()
            if is_protected_relpath(rel) or rel == "version.json" or rel.startswith("tests/") or rel in master_only:
                continue
            dst = staging / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dst)

        if compile_bytecode and key_path.exists():
            compile_and_sign_dir(staging, key_path)

        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(staging.rglob("*")):
                if item.is_file():
                    rel = item.relative_to(staging).as_posix()
                    zf.write(item, arcname=rel)
    return zip_path


def run_tests(base_dir: Path) -> bool:
    py = base_dir / "venv" / "Scripts" / "python.exe"
    if not py.exists():
        py = Path(sys.executable)
    proc = subprocess.run([str(py), "-m", "pytest", "tests/", "-q"], cwd=str(base_dir))
    return proc.returncode == 0


def publish_to_github(base_dir: Path, version: str, zip_path: Path, changelog: str, logger) -> None:
    tag = f"v{version}"
    subprocess.run(["git", "add", "version.json", "app/config.py", ".env.example"], cwd=str(base_dir), check=False)
    subprocess.run(["git", "commit", "-m", f"release: {tag} - {changelog}"], cwd=str(base_dir), check=False)
    subprocess.run(["git", "tag", "-f", tag], cwd=str(base_dir), check=True)
    subprocess.run(["git", "push", "origin", "HEAD", "--tags"], cwd=str(base_dir), check=True)

    if shutil.which("gh"):
        subprocess.run(
            [
                "gh", "release", "create", tag, str(zip_path),
                "--title", f"Pancake AI Sale {tag}",
                "--notes", changelog or f"Release {tag}",
            ],
            cwd=str(base_dir),
            check=True,
        )
        logger.info(f"Da tao GitHub Release {tag} va upload {zip_path.name}")
    else:
        logger.warning("Khong tim thay GitHub CLI (gh). Da push git tag; GitHub Actions se tu dong tao Release.")


def create_release(
    version: str,
    changelog: str = "",
    base_dir: Path = BASE_DIR,
    key_path: Path = DEFAULT_PRIV_KEY,
    repo_owner: str = "",
    repo_name: str = "",
    skip_tests: bool = False,
    publish: bool = False,
    notify: bool = True,
    download_url_override: str = "",
    compile_bytecode: bool = True,
) -> dict:
    log = setup_updater_logger("release", base_dir)
    cfg = load_update_config(base_dir)
    old_version = get_local_version(base_dir)

    if not skip_tests:
        log.info("Dang chay kiem thu truoc khi phat hanh...")
        if not run_tests(base_dir):
            raise RuntimeError("Tests that bai! Dung phat hanh.")

    owner = repo_owner or cfg.get("github_owner", "YOUR_GITHUB_USER")
    repo = repo_name or cfg.get("github_repo", "pancake_ai_sale")

    update_app_version_files(base_dir, version)
    zip_path = build_release_zip(base_dir, version, key_path=key_path, compile_bytecode=compile_bytecode)
    sha256_hex = compute_sha256(zip_path)
    signature = sign_release(version, sha256_hex, key_path)

    download_url = download_url_override or (
        f"https://github.com/{owner}/{repo}/releases/download/v{version}/pancake_ai_sale-v{version}.zip"
    )

    manifest = {
        "version": version,
        "released_at": datetime.now(timezone.utc).isoformat(),
        "download_url": download_url,
        "sha256": sha256_hex,
        "signature": signature,
        "changelog": changelog or f"Release v{version}",
        "min_updater_version": "1.0.0",
    }
    save_json(base_dir / "version.json", manifest)

    log.info(f"Da dong goi phien ban v{version}: {zip_path}")
    log.info(f"SHA256: {sha256_hex}")

    # Sync clean client installer zip in dist/ and parent folder
    try:
        from build_client_package import build_client_zip
        client_zip = build_client_zip(base_dir=base_dir, owner=owner, repo=repo)
        log.info(f"Da dong bo goi cai dat khach: {client_zip}")
    except Exception as exc:
        log.warning(f"Khong the dong bo goi cai dat khach: {exc}")

    if publish:
        publish_to_github(base_dir, version, zip_path, changelog, log)

    if notify:
        msg = format_update_telegram(
            event_title="🚀 PHÁT HÀNH PHIÊN BẢN MỚI",
            machine_id=cfg.get("machine_id", "MASTER"),
            old_version=old_version,
            new_version=version,
            detail=changelog or "Cập nhật hệ thống",
        )
        send_telegram_notification(msg, base_dir=base_dir, config=cfg, logger=log)

    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Release Pancake AI Sale")
    parser.add_argument("--version", default="", help="Target version (e.g. 1.0.1)")
    parser.add_argument("--bump", choices=["patch", "minor", "major"], default="patch", help="Auto-bump version")
    parser.add_argument("--changelog", default="", help="Release notes")
    parser.add_argument("--owner", default="", help="GitHub owner")
    parser.add_argument("--repo", default="", help="GitHub repo name")
    parser.add_argument("--key-path", default=str(DEFAULT_PRIV_KEY), help="Path to Ed25519 private_key.pem")
    parser.add_argument("--skip-tests", action="store_true", help="Skip pytest before packaging")
    parser.add_argument("--publish", action="store_true", help="Git commit, tag, push and create GitHub Release")
    parser.add_argument("--no-notify", action="store_true", help="Skip Telegram notification")
    parser.add_argument("--no-compile", action="store_true", help="Skip .pyc compilation and integrity.sig")
    args = parser.parse_args()

    current_ver = get_local_version(BASE_DIR)
    target_ver = args.version.strip() or bump_version(current_ver, args.bump)

    manifest = create_release(
        version=target_ver,
        changelog=args.changelog,
        base_dir=BASE_DIR,
        key_path=Path(args.key_path),
        repo_owner=args.owner,
        repo_name=args.repo,
        skip_tests=args.skip_tests,
        publish=args.publish,
        notify=not args.no_notify,
        compile_bytecode=not args.no_compile,
    )
    print(f"Release v{manifest['version']} ready! SHA256={manifest['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
