"""
Tao goi cai dat sach & da bien dich (.pyc + integrity.sig) cho may khach lan dau.
Loai bo hoan toan .env, license.key, database, logs, venv, browser profile, va ma nguon .py.
"""
import argparse
import json
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from dotenv import dotenv_values

from integrity import compile_and_sign_dir
from updater_core import BASE_DIR, get_local_version, is_protected_relpath, load_json

DEFAULT_PRIV_KEY = BASE_DIR.parent / "license_keygen" / "private_key.pem"
CLIENT_EXCLUDED_FILES = {
    "release.py",
    "build_client_package.py",
    ".gitignore",
    "pyproject.toml",
    "run_tests.bat",
    "update_config.example.json",
    "UPDATE_GUIDE.md",
    "README.md",
}
CLIENT_EXCLUDED_PREFIXES = (".github/", "tests/")


def build_client_zip(
    base_dir: Path = BASE_DIR,
    owner: str = "",
    repo: str = "",
    branch: str = "main",
    key_path: Path = DEFAULT_PRIV_KEY,
    compile_bytecode: bool = True,
    include_openai_key: bool = False,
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

    cfg["machine_id"] = ""
    cfg["machine_name"] = ""

    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp) / "pancake_ai_sale"
        staging.mkdir(parents=True, exist_ok=True)

        for item in sorted(base_dir.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(base_dir).as_posix()
            if rel != ".env.example" and (
                is_protected_relpath(rel)
                or rel in CLIENT_EXCLUDED_FILES
                or any(rel.startswith(p) for p in CLIENT_EXCLUDED_PREFIXES)
            ):
                continue
            dst = staging / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dst)

        (staging / "update_config.json").write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        if include_openai_key and (base_dir / ".env").exists() and (staging / ".env.example").exists():
            env_vals = dotenv_values(base_dir / ".env")
            tpl_text = (staging / ".env.example").read_text(encoding="utf-8")
            for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"):
                v = str(env_vals.get(k) or "").strip()
                if v:
                    tpl_text = re.sub(
                        rf"^({k}=).*$",
                        lambda m, val=v: m.group(1) + val,
                        tpl_text,
                        count=1,
                        flags=re.MULTILINE,
                    )
            (staging / ".env.example").write_text(tpl_text, encoding="utf-8")

        if compile_bytecode and key_path.exists():
            compile_and_sign_dir(staging, key_path)

        with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(staging.rglob("*")):
                if item.is_file():
                    rel = item.relative_to(staging).as_posix()
                    zf.write(item, arcname=f"pancake_ai_sale/{rel}")

    return out_zip


def main() -> int:
    parser = argparse.ArgumentParser(description="Build protected client installer zip")
    parser.add_argument("--owner", default="", help="GitHub owner/username")
    parser.add_argument("--repo", default="", help="GitHub repository name")
    parser.add_argument("--branch", default="main", help="GitHub branch")
    parser.add_argument("--key-path", default=str(DEFAULT_PRIV_KEY), help="Path to Ed25519 private_key.pem")
    parser.add_argument("--no-compile", action="store_true", help="Skip .pyc compilation and integrity.sig")
    parser.add_argument("--include-openai-key", action="store_true", help="Pre-fill OPENAI_API_KEY/BASE_URL/MODEL into .env.example inside local client zip only")
    args = parser.parse_args()

    out = build_client_zip(
        BASE_DIR,
        owner=args.owner,
        repo=args.repo,
        branch=args.branch,
        key_path=Path(args.key_path),
        compile_bytecode=not args.no_compile,
        include_openai_key=args.include_openai_key,
    )
    print(f"Created protected client package: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
