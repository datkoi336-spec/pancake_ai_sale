"""
Tao goi cai dat sach cho may khach lan dau (dist/pancake_ai_sale-client-v<version>.zip).
Loai bo hoan toan .env, license.key, database, logs, venv, browser profile cua may chu.
"""
import argparse
import json
import zipfile
from pathlib import Path

from updater_core import BASE_DIR, get_local_version, is_protected_relpath, load_json


def build_client_zip(
    base_dir: Path = BASE_DIR,
    owner: str = "",
    repo: str = "",
    branch: str = "main",
) -> Path:
    version = get_local_version(base_dir)
    dist_dir = base_dir / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    out_zip = dist_dir / f"pancake_ai_sale-client-v{version}.zip"
    if out_zip.exists():
        out_zip.unlink()

    cfg = load_json(base_dir / "update_config.example.json", {})
    if not cfg:
        cfg = load_json(base_dir / "update_config.json", {})
    if owner:
        cfg["github_owner"] = owner
    if repo:
        cfg["github_repo"] = repo
    if branch:
        cfg["github_branch"] = branch
    if owner or repo:
        o = cfg.get("github_owner", "YOUR_GITHUB_USER")
        r = cfg.get("github_repo", "pancake_ai_sale")
        b = cfg.get("github_branch", "main")
        cfg["version_url"] = f"https://raw.githubusercontent.com/{o}/{r}/{b}/version.json"

    # Reset machine-specific fields so each client auto-generates its own MACHINE_ID
    cfg["machine_id"] = ""
    cfg["machine_name"] = ""

    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(base_dir.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(base_dir).as_posix()
            if is_protected_relpath(rel):
                continue
            if rel.startswith("tests/"):
                continue
            zf.write(item, arcname=f"pancake_ai_sale/{rel}")

        # Include clean update_config.json for the client
        zf.writestr(
            "pancake_ai_sale/update_config.json",
            json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
        )

    # Sync copy to parent directory (e.g. C:\Users\admin\Downloads\AI tool auto update\)
    import shutil
    parent_copy = base_dir.parent / out_zip.name
    shutil.copy2(out_zip, parent_copy)

    return out_zip


def main() -> int:
    parser = argparse.ArgumentParser(description="Build clean client installer zip")
    parser.add_argument("--owner", default="", help="GitHub owner/username")
    parser.add_argument("--repo", default="", help="GitHub repository name")
    parser.add_argument("--branch", default="main", help="GitHub branch")
    args = parser.parse_args()

    out = build_client_zip(BASE_DIR, owner=args.owner, repo=args.repo, branch=args.branch)
    print(f"Created client package: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
