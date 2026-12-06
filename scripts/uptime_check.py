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

One e-mail per outage (user, 2026-12-06): with --state FILE the last result
is remembered (the workflow keeps it in the Actions cache). The first check
that finds FidClic down is red (the e-mail); while it stays down the runs are
green with a « STILL DOWN » warning, and one red reminder goes out every hour.
Back up → green, the log says how long it was down. No state, an unreadable
one, or one that cannot be saved → red, as before: never silent by mistake.

Run: python3 scripts/uptime_check.py [https://app.fidclic.com] [--state FILE]
"""
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE = "https://app.fidclic.com"
Timeout = socket.timeout
UA = "FidClic-uptime-check/1.0"
REMIND_EVERY = 3600   # seconds between two e-mails while it stays down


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


def _load(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path, data) -> bool:
    try:
        with open(path, "w") as f:
            json.dump(data, f)
        return True
    except OSError:
        return False


def _ts(v, t):
    """A remembered time, or None: a number, not a bool, never in the future
    (a tampered or broken cache must not mute the e-mail)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v > t + 60:
        return None
    return float(v)


def _mins(seconds: float) -> str:
    return f"{int(round(seconds / 60))} min"


def main(base: str = DEFAULT_BASE, fetch=_fetch, tries: int = 3, wait: float = 20, timeout: float = 25,
         state: str = None, now=time.time) -> int:
    t0 = time.time()
    checks = [("/api/health", _health), ("/login", _page)]
    down = [r for path, judge in checks if (r := probe(join(base, path), judge, fetch, tries, wait, timeout))]
    t = now()
    last = _load(state) if state else {}
    since, alerted = _ts(last.get("down_since"), t), _ts(last.get("last_alert"), t)
    if not down:
        if state:
            _save(state, {"up": t})
        if since is not None:
            print(f"BACK UP {base}: down for {_mins(t - since)}")
        print(f"OK {base}: /login and /api/health answered ({time.time() - t0:.1f} s)")
        return 0
    for r in down:
        print(f"DOWN {base}: {r}")
    if since is not None and alerted is not None and t - alerted < REMIND_EVERY:
        if state and _save(state, {"down_since": since, "last_alert": alerted}):
            print(f"::warning title=FidClic still down::STILL DOWN since {_mins(t - since)}; "
                  f"next e-mail in {_mins(REMIND_EVERY - (t - alerted))}")
            print(f"STILL DOWN {base} since {_mins(t - since)} (e-mail already sent)")
            return 0
    first = since is None or alerted is None
    if state:
        _save(state, {"down_since": since if not first else t, "last_alert": t})
    what = "down" if first else f"STILL DOWN since {_mins(t - since)} (reminder)"
    print(f"::error title=FidClic down::{what}: {'; '.join(down)}")
    return 1


def _args(argv):
    base, state = DEFAULT_BASE, None
    it = iter(argv)
    for a in it:
        if a == "--state":
            state = next(it, None)
        else:
            base = a
    return base, state


if __name__ == "__main__":
    _base, _state = _args(sys.argv[1:])
    if _state:
        os.makedirs(os.path.dirname(os.path.abspath(_state)), exist_ok=True)
    sys.exit(main(_base, state=_state))
