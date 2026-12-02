"""
Health Check - Kiem tra trang thai hoat dong cua Pancake AI Sale API.
Tra ve exit code 0 neu he thong khoe manh, 1 neu loi.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def check_health(
    url: str = "http://127.0.0.1:8000/health",
    retries: int = 10,
    interval: float = 2.0,
    timeout: float = 3.0,
    expected_version: str = "",
) -> tuple[bool, dict]:
    """Poll health endpoint until healthy or retries exhausted."""
    last_error = ""
    for attempt in range(1, max(1, retries) + 1):
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status_code = resp.getcode()
                body = resp.read().decode("utf-8", errors="replace")
                data = json.loads(body) if body else {}
                if status_code == 200 and data.get("status") == "ok":
                    if expected_version and data.get("version") and data.get("version") != expected_version:
                        last_error = f"Version mismatch: got {data.get('version')}, expected {expected_version}"
                    else:
                        return True, {"status_code": status_code, "data": data, "attempts": attempt}
                else:
                    last_error = f"HTTP {status_code}: {body[:200]}"
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_error = str(exc)

        if attempt < retries:
            time.sleep(interval)

    return False, {"error": last_error, "attempts": retries}


def main() -> int:
    parser = argparse.ArgumentParser(description="Health check for Pancake AI Sale")
    parser.add_argument("--url", default="http://127.0.0.1:8000/health", help="Health endpoint URL")
    parser.add_argument("--retries", type=int, default=10, help="Number of attempts")
    parser.add_argument("--interval", type=float, default=2.0, help="Seconds between retries")
    parser.add_argument("--timeout", type=float, default=3.0, help="HTTP timeout per attempt")
    parser.add_argument("--expected-version", default="", help="Optional expected version string")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    args = parser.parse_args()

    ok, info = check_health(
        url=args.url,
        retries=args.retries,
        interval=args.interval,
        timeout=args.timeout,
        expected_version=args.expected_version,
    )
    if args.json:
        print(json.dumps({"healthy": ok, **info}, ensure_ascii=False))
    else:
        if ok:
            print(f"[OK] Healthy ({info.get('attempts')} attempt(s)): {info.get('data')}")
        else:
            print(f"[FAIL] Unhealthy after {info.get('attempts')} attempt(s): {info.get('error')}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
