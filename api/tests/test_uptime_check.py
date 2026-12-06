"""
Uptime check (user, 2026-12-05: « GitHub se, har 5 min », mail to fidclic37).
scripts/uptime_check.py is run by .github/workflows/uptime.yml every 5 minutes:
the app's page and /api/health must answer, and health must say the database
answers. A failed run is what makes GitHub send the e-mail.

- up: the page 200 and health {"status": "ok"} → exit 0;
- one bad answer then a good one (a cold start, a blip) → still up, no mail;
- down after every try: health 503 / {"status": "error"} / HTML / timeout /
  the page 5xx → exit 1, and the reason is printed in plain words, without
  the server's own error text (it can name the cluster).

Run: cd api && python3 tests/test_uptime_check.py
"""
import io
import json
import os
import sys
import contextlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "scripts"))
import uptime_check as U  # noqa: E402

passed = failed = 0


def check(label, cond, show=None):
    global passed, failed
    cond = bool(cond)
    if not cond and show is not None:
        print("    →", str(show)[:400])
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def fake(script):
    """script: url-part → list of answers, one per try: (status, body) or an exception."""
    calls = []

    def fetch(url, timeout):
        calls.append(url)
        for part, answers in script.items():
            if part in url:
                a = answers.pop(0) if len(answers) > 1 else answers[0]
                if isinstance(a, Exception):
                    raise a
                return a
        raise AssertionError(url)
    return fetch, calls


def run(script, tries=3):
    fetch, calls = fake(script)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = U.main(base="https://app.example", fetch=fetch, tries=tries, wait=0)
    return code, out.getvalue(), calls


OK_HEALTH = (200, json.dumps({"status": "ok", "counts": {"users": 3}}))
OK_PAGE = (200, "<!doctype html><div id=root></div>")

print("En ligne")
code, out, calls = run({"/api/health": [OK_HEALTH], "/login": [OK_PAGE]})
check("page 200 + health ok → exit 0", code == 0, out)
check("…both addresses asked", any("/api/health" in c for c in calls) and any("/login" in c for c in calls), calls)
check("…one line that says so", "OK" in out, out)

print("Un raté puis bon (démarrage à froid) : pas d'alerte")
code, out, _ = run({"/api/health": [U.Timeout("timed out"), OK_HEALTH], "/login": [OK_PAGE]})
check("timeout then ok → exit 0", code == 0, out)
code, out, _ = run({"/api/health": [(504, "<h1>FUNCTION_INVOCATION_TIMEOUT</h1>"), OK_HEALTH], "/login": [OK_PAGE]})
check("504 then ok → exit 0", code == 0, out)

print("En panne à chaque essai : exit 1 et la raison en clair")
secret = 'No replica set members match selector "Primary()", cluster0.abcd.mongodb.net'
cases = {
    "database down (503 db_unavailable)": {"/api/health": [(503, json.dumps({"detail": "Service momentanément indisponible", "code": "db_unavailable"}))], "/login": [OK_PAGE]},
    "health says error": {"/api/health": [(200, json.dumps({"status": "error", "detail": secret}))], "/login": [OK_PAGE]},
    "health not JSON (HTML page)": {"/api/health": [(200, "<html>oops</html>")], "/login": [OK_PAGE]},
    "health timeout every time": {"/api/health": [U.Timeout("timed out")], "/login": [OK_PAGE]},
    "network refused": {"/api/health": [OSError("connection refused")], "/login": [OK_PAGE]},
    "the page 500": {"/api/health": [OK_HEALTH], "/login": [(500, "Internal error")]},
    "the page empty": {"/api/health": [OK_HEALTH], "/login": [(200, "")]},
}
for name, script in cases.items():
    code, out, calls = run(script)
    check(f"{name} → exit 1", code == 1, out)
    check(f"…{name}: a reason is printed", "DOWN" in out and len(out.strip()) > 10, out)
    check(f"…{name}: no server error text in the log", "replica" not in out.lower() and "mongodb.net" not in out, out)
code, out, calls = run({"/api/health": [U.Timeout("timed out")], "/login": [OK_PAGE]}, tries=3)
check("3 tries before saying down", sum("/api/health" in c for c in calls) == 3, calls)

print("Adresse")
check("default address: app.fidclic.com", U.DEFAULT_BASE == "https://app.fidclic.com")
check("a trailing slash is fine", U.join("https://app.example/", "/api/health") == "https://app.example/api/health")

print("Le workflow GitHub")
WF = os.path.join(os.path.dirname(__file__), "..", "..", ".github", "workflows", "uptime.yml")
wf = open(WF).read() if os.path.exists(WF) else ""
check("the workflow exists", bool(wf))
check("…every 5 minutes", "cron: '*/5 * * * *'" in wf, wf[:300])
check("…can be run by hand", "workflow_dispatch" in wf)
check("…runs this script", "scripts/uptime_check.py" in wf)
check("…uses no secret and writes nothing", "secrets." not in wf and "permissions:\n  contents: read" in wf)
check("…never two runs at once", "concurrency:" in wf)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
