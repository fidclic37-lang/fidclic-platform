#!/usr/bin/env python3
"""
Is app.fidclic.com up? Run every 5 minutes by .github/workflows/uptime.yml
(user, 2026-12-05: « GitHub se, har 5 min », the mail goes to fidclic37).

Up = the login page answers 200 with a page, AND /api/health answers 200
with {"status": "ok"} (it counts documents, so the database answered).
Each address gets a few tries a little apart: one cold start or one blip
is not an outage. Down after every try → exit 1: the failed run is what
makes GitHub e-mail the account.

Only plain reasons are printed (the run log may be public): never the
server's own error text, which can name the database cluster.

Run: python3 scripts/uptime_check.py [https://app.fidclic.com]
"""
import json
import socket
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE = "https://app.fidclic.com"
Timeout = socket.timeout
UA = "FidClic-uptime-check/1.0"


def join(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/")


def _fetch(url: str, timeout: float):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(200_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, (e.read(20_000) or b"").decode("utf-8", "replace")


def _health(status: int, body: str):
    if status != 200:
        return f"/api/health answered HTTP {status}" + (" (database unreachable)" if status == 503 else "")
    try:
        data = json.loads(body)
    except ValueError:
        return "/api/health did not answer JSON"
    if not isinstance(data, dict) or data.get("status") != "ok":
        return "/api/health says the database did not answer"
    return None


def _page(status: int, body: str):
    if status != 200:
        return f"/login answered HTTP {status}"
    if "<" not in (body or ""):
        return "/login answered an empty page"
    return None


def probe(url: str, judge, fetch, tries: int, wait: float, timeout: float):
    """None when up at one of the tries, else the last reason."""
    reason = "not tried"
    for i in range(tries):
        try:
            reason = judge(*fetch(url, timeout))
        except Timeout:
            reason = f"{url.split('/', 3)[-1] or url} did not answer within {int(timeout)} s"
        except OSError as e:          # refused, DNS, TLS…: the kind only, never the text
            reason = f"{url.split('/', 3)[-1] or url} unreachable ({type(e).__name__})"
        if reason is None:
            return None
        if i < tries - 1:
            time.sleep(wait)
    return reason


def main(base: str = DEFAULT_BASE, fetch=_fetch, tries: int = 3, wait: float = 20, timeout: float = 25) -> int:
    t0 = time.time()
    checks = [("/api/health", _health), ("/login", _page)]
    down = [r for path, judge in checks if (r := probe(join(base, path), judge, fetch, tries, wait, timeout))]
    if down:
        for r in down:
            print(f"DOWN {base}: {r}")
        print(f"::error title=FidClic down::{'; '.join(down)}")
        return 1
    print(f"OK {base}: /login and /api/health answered ({time.time() - t0:.1f} s)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_BASE))
