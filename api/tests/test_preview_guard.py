"""
A preview never touches the live shops (security audit, user 2026-12-21).

Every pushed branch gets a Vercel preview, and the live database URI and the
live signing keys were set for « Production and Preview »: unreviewed branch
code ran on the real merchants' data, and its tokens were valid on the live
app. Vercel's edit form could not take Preview off those keys safely (a
secret's value box is blank), so the code does it:

    · on a preview (VERCEL_ENV=preview) the live database and the live keys
      are dropped before anything reads them: no database, and on Vercel no
      JWT_SECRET means no token at all (503)
    · a preview may have its own: PREVIEW_<NAME> (e.g. PREVIEW_MONGODB_URI
      for a test cluster); blank, or a copy of the live value, is refused
    · production, development and local runs are untouched

Run: cd api && /usr/local/bin/python3 tests/test_preview_guard.py
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
API = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
passed = failed = 0


def check(label, cond, detail=None):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or detail is None else f"  → {str(detail)[:300]}"))


LIVE = {
    "MONGODB_URI": "mongodb+srv://app:live@cluster0.example.net/",
    "JWT_SECRET": "live-jwt",
    "PASS_AUTH_SECRET": "live-pass",
    "CRON_SECRET": "live-cron",
    "WALLET_KEYS_SECRET": "live-wallet-keys",
    "VAPID_PRIVATE_KEY": "live-vapid",
    "APPLE_PASS_KEY_B64": "live-apple-key",
    "ASC_PRIVATE_KEY": "live-asc",
    "SAMSUNG_WALLET_PRIVATE_KEY": "live-samsung",
    "GOOGLE_WALLET_PRIVATE_KEY": "live-gw",
    "ANTHROPIC_API_KEY": "live-ai",
    "BREVO_API_KEY": "live-mail",
    "PUBLIC_APP_URL": "https://app.example.com",
    "APPLE_TEAM_ID": "TEAM123",
}


def unit():
    from services import preview_guard as G

    print("Pas une preview : rien ne bouge")
    for env_name in (None, "production", "development", ""):
        env = dict(LIVE)
        if env_name is not None:
            env["VERCEL_ENV"] = env_name
        removed = G.apply(env)
        check(f"VERCEL_ENV={env_name!r}: every key kept", env == {**LIVE, **({"VERCEL_ENV": env_name} if env_name is not None else {})} and removed == [], env)

    print("Preview : la base et les clés du site réel disparaissent")
    env = {**LIVE, "VERCEL_ENV": "preview", "VERCEL": "1"}
    removed = G.apply(env)
    for name in ("MONGODB_URI", "JWT_SECRET", "PASS_AUTH_SECRET", "CRON_SECRET", "WALLET_KEYS_SECRET",
                 "VAPID_PRIVATE_KEY", "APPLE_PASS_KEY_B64", "ASC_PRIVATE_KEY", "SAMSUNG_WALLET_PRIVATE_KEY",
                 "GOOGLE_WALLET_PRIVATE_KEY", "ANTHROPIC_API_KEY", "BREVO_API_KEY"):
        check(f"{name} gone", name not in env, env.get(name))
    check("plain settings stay (PUBLIC_APP_URL, APPLE_TEAM_ID)",
          env.get("PUBLIC_APP_URL") == LIVE["PUBLIC_APP_URL"] and env.get("APPLE_TEAM_ID") == "TEAM123")
    check("the removed names are reported, never their values",
          "MONGODB_URI" in removed and not any(v in removed for v in LIVE.values()), removed)
    check("every guarded name is a live secret or the database", set(G.LIVE_ONLY) >= {"MONGODB_URI", "JWT_SECRET", "PASS_AUTH_SECRET", "CRON_SECRET"})

    print("Preview : VERCEL_ENV écrit autrement")
    env = {**LIVE, "VERCEL_ENV": " Preview "}
    G.apply(env)
    check("« Preview » with spaces and capitals is a preview", "MONGODB_URI" not in env)

    print("Preview : ses propres valeurs PREVIEW_…")
    env = {**LIVE, "VERCEL_ENV": "preview", "PREVIEW_MONGODB_URI": "mongodb://test-cluster/", "PREVIEW_JWT_SECRET": "preview-jwt"}
    G.apply(env)
    check("PREVIEW_MONGODB_URI becomes the database", env.get("MONGODB_URI") == "mongodb://test-cluster/", env.get("MONGODB_URI"))
    check("PREVIEW_JWT_SECRET becomes the signing key", env.get("JWT_SECRET") == "preview-jwt")
    check("keys with no PREVIEW_ copy still gone", "CRON_SECRET" not in env)

    env = {**LIVE, "VERCEL_ENV": "preview", "PREVIEW_JWT_SECRET": "   ", "PREVIEW_CRON_SECRET": ""}
    G.apply(env)
    check("a blank PREVIEW_ value is ignored (key stays gone)", "JWT_SECRET" not in env and "CRON_SECRET" not in env, env.get("JWT_SECRET"))

    env = {**LIVE, "VERCEL_ENV": "preview", "PREVIEW_MONGODB_URI": LIVE["MONGODB_URI"],
           "PREVIEW_JWT_SECRET": " live-jwt "}
    G.apply(env)
    check("a PREVIEW_ copy of the live database is refused", "MONGODB_URI" not in env, env.get("MONGODB_URI"))
    check("a PREVIEW_ copy of the live key (spaces around) is refused", "JWT_SECRET" not in env, env.get("JWT_SECRET"))

    print("Toute clé secrète lue par le code disparaît en preview")
    import re
    names = set()
    for root, _dirs, files in os.walk(API):
        if "tests" in root.split(os.sep):
            continue
        for f in files:
            if f.endswith(".py"):
                src = open(os.path.join(root, f), encoding="utf-8").read()
                names |= set(re.findall(r"""(?:_env|getenv|environ\.get|environ\[)\(?\s*['"]([A-Z][A-Z0-9_]*)['"]""", src))
    secretish = sorted(n for n in names if re.search(r"(SECRET|TOKEN|PASS|PASSWORD|PRIVATE|_KEY|_B64|MONGODB_URI)", n)
                       and not n.startswith(("VERCEL_", "PREVIEW_")))
    env = {n: "live-" + n for n in secretish}
    env["VERCEL_ENV"] = "preview"
    G.apply(env)
    left = [n for n in secretish if n in env]
    check(f"all {len(secretish)} secret-like names read by the code are dropped", not left, left)
    check("the scan found the known ones", {"MONGODB_URI", "JWT_SECRET", "STRIPE_SECRET_KEY", "TWILIO_AUTH_TOKEN"} <= set(secretish), secretish)
    env = {"VERCEL_ENV": "preview", "SOME_NEW_API_KEY": "k", "NEW_WEBHOOK_SECRET": "s", "X_TOKEN": "t",
           "SMTP_PASS": "p", "VERCEL_OIDC_TOKEN": "oidc", "VERCEL_URL": "u", "TERMS_VERSION": "3", "APPLE_TEAM_ID": "T"}
    G.apply(env)
    check("a key added later (…_KEY, …_SECRET, …_TOKEN, …_PASS) is dropped too",
          not any(n in env for n in ("SOME_NEW_API_KEY", "NEW_WEBHOOK_SECRET", "X_TOKEN", "SMTP_PASS")), env)
    check("Vercel's own variables and plain settings stay",
          env.get("VERCEL_OIDC_TOKEN") == "oidc" and env.get("VERCEL_URL") == "u" and env.get("TERMS_VERSION") == "3" and env.get("APPLE_TEAM_ID") == "T", env)

    print("Cas limites")
    env = {}
    check("empty environment: no crash, nothing removed", G.apply(env) == [] and env == {})
    env = {"VERCEL_ENV": "preview"}
    check("preview with no keys at all: nothing to remove", G.apply(env) == [] and env == {"VERCEL_ENV": "preview"})
    env = {**LIVE, "VERCEL_ENV": "preview"}
    G.apply(env)
    snapshot = dict(env)
    check("applying twice changes nothing more", G.apply(env) == [] and env == snapshot)
    env = {**LIVE, "VERCEL_ENV": "preview", "PREVIEW_MONGODB_URI": "mongodb://test-cluster/"}
    G.apply(env)
    G.apply(env)
    check("applying twice keeps the preview's own database", env.get("MONGODB_URI") == "mongodb://test-cluster/", env.get("MONGODB_URI"))
    check("is_preview reads the given environment only",
          G.is_preview({"VERCEL_ENV": "preview"}) and not G.is_preview({}) and not G.is_preview({"VERCEL_ENV": "production"}))


CHILD = r"""
import asyncio, json, os, sys
sys.path.insert(0, os.getcwd())
import mongomock, pymongo
seen = []
class Rec(mongomock.MongoClient):
    def __init__(self, *a, **k):
        seen.append(a[0] if a else k.get("host"))
        super().__init__()
pymongo.MongoClient = Rec
mod = sys.argv[1]
out = {}
if mod == "server":
    import server, auth, jwt, httpx
    def http(method, url, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, **kw)
        return asyncio.new_event_loop().run_until_complete(run())
    server.db.users.insert_one({"email": "x@example.com", "role": "business_owner", "tenant_id": "t1", "active": True,
                                "hashed_password": auth.hash_password("Good-pass-2026")})
    server.db.tenants.insert_one({"id": "t1", "slug": "t1", "name": "T1", "plan": "vip", "subscription_status": "active", "is_active": True})
    live_tok = jwt.encode({"sub": "x@example.com", "role": "super_admin"}, "live-jwt", algorithm="HS256")
    r = http("POST", "/api/auth/login", json={"email": "x@example.com", "password": "Good-pass-2026"})
    out["login"] = r.status_code
    tok = (r.json() if r.status_code == 200 else {}).get("access_token") or ""
    def signed_with(key):
        try:
            jwt.decode(tok, key, algorithms=["HS256"]); return True
        except Exception:
            return False
    out["token_live"] = signed_with("live-jwt")
    out["token_preview"] = signed_with("preview-jwt")
    out["me_live_token"] = http("GET", "/api/auth/me", headers={"Authorization": "Bearer " + live_tok}).status_code
    out["server_uri"] = server.MONGODB_URI
else:
    import wallet_lane
out["seen"] = [s for s in seen if s]
out["env"] = {k: os.environ.get(k) for k in ("MONGODB_URI", "JWT_SECRET", "CRON_SECRET", "PASS_AUTH_SECRET")}
print("RESULT" + json.dumps(out))
"""


def child(mod, extra):
    env = {k: v for k, v in os.environ.items() if k not in LIVE and not k.startswith(("VERCEL", "PREVIEW_"))}
    env.update(LIVE)
    env.update({"DISABLE_SEED": "1"})
    env.update(extra)
    p = subprocess.run([sys.executable, "-c", CHILD, mod], cwd=API, env=env, capture_output=True, text=True, timeout=240)
    line = [l for l in p.stdout.splitlines() if l.startswith("RESULT")]
    if not line:
        return {"error": (p.stderr or p.stdout)[-600:]}
    return json.loads(line[-1][6:])


def integration():
    print("Intégration : le vrai serveur démarré en preview")
    r = child("server", {"VERCEL": "1", "VERCEL_ENV": "preview"})
    check("server started", "error" not in r, r.get("error"))
    if "error" not in r:
        check("no connection is ever opened to the live database", LIVE["MONGODB_URI"] not in r["seen"], r["seen"])
        check("server.MONGODB_URI is empty", r["server_uri"] == "", r["server_uri"])
        check("live keys are not in the process environment", all(v is None for v in r["env"].values()), r["env"])
        check("login answers 503 (no signing key), never signs with the live key", r["login"] == 503, r["login"])
        check("a token signed with the live key opens nothing", r["me_live_token"] in (401, 403, 503), r["me_live_token"])

    print("Intégration : preview avec sa propre base de test")
    r = child("server", {"VERCEL": "1", "VERCEL_ENV": "preview", "PREVIEW_MONGODB_URI": "mongodb://test-cluster/",
                         "PREVIEW_JWT_SECRET": "preview-jwt"})
    check("server started", "error" not in r, r.get("error"))
    if "error" not in r:
        check("it connects to the test database only", r["seen"] and all(s == "mongodb://test-cluster/" for s in r["seen"]), r["seen"])
        check("login works on its own key", r["login"] == 200, r["login"])
        check("the token is signed with the preview key, never the live one", r["token_preview"] and not r["token_live"], r)
        check("a token signed with the live key is refused", r["me_live_token"] in (401, 403), r["me_live_token"])

    print("Intégration : la voie Wallet (fonction à part) en preview")
    r = child("wallet_lane", {"VERCEL": "1", "VERCEL_ENV": "preview"})
    check("wallet lane started", "error" not in r, r.get("error"))
    if "error" not in r:
        check("wallet lane never opens the live database", LIVE["MONGODB_URI"] not in r["seen"], r["seen"])
        check("wallet lane's environment has no live keys", all(v is None for v in r["env"].values()), r["env"])

    print("Intégration : production inchangée")
    r = child("server", {"VERCEL": "1", "VERCEL_ENV": "production"})
    check("server started", "error" not in r, r.get("error"))
    if "error" not in r:
        check("production still uses MONGODB_URI", r["server_uri"] == LIVE["MONGODB_URI"] and LIVE["MONGODB_URI"] in r["seen"], r)
        check("production login signs with the live key", r["login"] == 200 and r["token_live"], r)
        check("production keeps its keys", r["env"]["JWT_SECRET"] == "live-jwt" and r["env"]["CRON_SECRET"] == "live-cron")
        check("a token signed with the live key is accepted past the signature (not 503)", r["me_live_token"] != 503, r["me_live_token"])


def main():
    unit()
    integration()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
