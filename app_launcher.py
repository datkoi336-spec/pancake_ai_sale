"""
Desktop App Launcher - Khởi động server ngầm (không hiện CMD) và mở cửa sổ App giao diện.
Khi đóng cửa sổ App, server sẽ tự động tắt sạch sẽ.
"""
import os
import shutil
import subprocess
import sys
import time
import webbrowser

import httpx

APP_URL = "http://127.0.0.1:8000/dashboard"
HEALTH_URL = "http://127.0.0.1:8000/health"


def _find_app_browser() -> list[str] | None:
    profile_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "app_browser_profile")
    os.makedirs(profile_dir, exist_ok=True)
    candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return [
                path,
                f"--app={APP_URL}",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--window-size=1280,820",
            ]
    return None


def main():
    from integrity import verify_integrity_manifest
    int_ok, int_msg = verify_integrity_manifest()
    if not int_ok:
        raise RuntimeError(f"Code integrity check failed: {int_msg}")

    # Nếu server đã chạy sẵn trên cổng 8000 thì không khởi động trùng
    try:
        r = httpx.get(HEALTH_URL, timeout=1.0)
        if r.status_code == 200:
            return 0
    except Exception:
        pass

    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=no_window,
    )

    try:
        ready = False
        for _ in range(40):
            if server.poll() is not None:
                return server.returncode or 1
            try:
                r = httpx.get(HEALTH_URL, timeout=1.5)
                if r.status_code == 200:
                    ready = True
                    break
            except Exception:
                time.sleep(0.5)

        if not ready:
            server.terminate()
            return 1

        cmd = _find_app_browser()
        if cmd:
            t0 = time.monotonic()
            app_proc = subprocess.Popen(cmd)
            app_proc.wait()
            # Nếu Edge/Chrome đã mở sẵn profile, tiến trình mới sẽ bàn giao tab rồi thoát ngay (< 3s)
            # Khi đó KHÔNG được tắt server (nếu tắt sẽ làm cửa sổ 127.0.0.1 bị trắng trơn).
            if (time.monotonic() - t0) < 3.0:
                return server.wait()
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
            return 0
        else:
            webbrowser.open(APP_URL)
            return server.wait()
    except KeyboardInterrupt:
        server.terminate()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
