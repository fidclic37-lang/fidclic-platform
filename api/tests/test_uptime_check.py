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

print("Un e-mail par panne, puis un rappel par heure (user, 2026-12-06)")
import tempfile  # noqa: E402

DOWN = {"/api/health": [U.Timeout("timed out")], "/login": [OK_PAGE]}
UP = {"/api/health": [OK_HEALTH], "/login": [OK_PAGE]}


def at(script, state, minute):
    fetch, _ = fake({k: list(v) for k, v in script.items()})
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = U.main(base="https://app.example", fetch=fetch, tries=1, wait=0, state=state, now=lambda: 1_000_000 + minute * 60)
    return code, out.getvalue()


d = tempfile.mkdtemp()
st = os.path.join(d, "state.json")
code, out = at(UP, st, 0)
check("up, nothing known before → exit 0", code == 0, out)
code, out = at(DOWN, st, 5)
check("first check down → red run (the e-mail)", code == 1 and "::error" in out, out)
code, out = at(DOWN, st, 10)
check("still down 5 min later → no second e-mail (green run)", code == 0 and "::error" not in out, out)
check("…but the log says it is still down, since when", "STILL DOWN" in out and "5 min" in out, out)
check("…and the warning is visible in Actions", "::warning" in out, out)
code, out = at(DOWN, st, 60)
check("55 min after the e-mail: still no e-mail", code == 0, out)
code, out = at(DOWN, st, 65)
check("1 h after the e-mail and still down → reminder e-mail (red)", code == 1 and "::error" in out and "60 min" in out, out)
code, out = at(DOWN, st, 70)
check("…and quiet again after the reminder", code == 0, out)
code, out = at(UP, st, 75)
check("back up → green, says how long it was down", code == 0 and "BACK UP" in out and "70 min" in out, out)
code, out = at(DOWN, st, 80)
check("a new outage later → a new e-mail at once", code == 1, out)

for name, content in (("no state file (cache lost)", None), ("broken state file", "{oops"), ("state not a dict", "[1, 2]")):
    p = os.path.join(d, name.replace(" ", "_") + ".json")
    if content is not None:
        open(p, "w").write(content)
    code, out = at(DOWN, p, 0)
    check(f"{name} + down → e-mail (never silent)", code == 1, out)
p = os.path.join(d, "future.json")
open(p, "w").write(json.dumps({"down_since": 1_000_000 + 99_999_999, "last_alert": 1_000_000 + 99_999_999}))
code, out = at(DOWN, p, 0)
check("a state from the future (tampered cache) cannot mute the e-mail", code == 1, out)
open(p, "w").write(json.dumps({"down_since": "x", "last_alert": True}))
code, out = at(DOWN, p, 0)
check("…nor one with wrong types", code == 1, out)
code, out = at(DOWN, os.path.join(d, "no_such_dir", "s.json"), 0)
check("state cannot be written → still the e-mail, no crash", code == 1, out)
code, out, _ = run(DOWN)
check("no state given (run by hand) → red every time", code == 1)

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
check("…remembers the last state (restore, then save even when red)",
      "actions/cache/restore@v4" in wf and "actions/cache/save@v4" in wf and "if: always()" in wf, wf)
check("…passes the state file to the script", "--state" in wf, wf)
check("…a cache hiccup never turns a run red", wf.count("continue-on-error: true") == 2, wf)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
