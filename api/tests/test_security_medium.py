"""
The « medium » holes of the 2026-12-21 audit, closed (user's choices of
2026-12-23):
  1. reviews: the unused /api/customer/reviews writer and its public list are
     gone; /api/public/reviews only takes a review from the card's own phone,
     whether it names the card by number or by customer id;
  2. campaign clicks: every click of a real recipient counts, a click with no
     client or from someone the campaign was not sent to counts nothing, and
     each client's own count per campaign is kept and shown;
  3. the digital receipt e-mail never carries the owner's text as HTML;
  4. cron: on Vercel, no CRON_SECRET = the job does not run (503);
  5. a Wallet picture link never makes the server open an inside address;
  6. the welcome points are credited once, even when two requests race;
  7. a store-limited account does not read the whole shop's campaign report;
  8. a store-limited administrateur cannot pull a main-store client;
  9. the Stripe webhook refuses everything while its secret is empty;
 10. CORS answers only FidClic's own sites;
 11. security headers: nosniff, frame, HSTS and an enforcing CSP — on the
     pages (vercel.json) and on the API — and a CSP that names every inline
     script of index.html by its hash.

Run: cd api && /usr/local/bin/python3 tests/test_security_medium.py
"""
import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import socket
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-security-medium")
os.environ.setdefault("DISABLE_SEED", "1")
for _k in ("VERCEL", "VERCEL_ENV", "MONGODB_URI", "CRON_SECRET"):
    os.environ.pop(_k, None)
ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
passed = failed = 0


def check(label, cond):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


class _Env:
    """Set environment variables for a block, then put them back."""
    def __init__(self, **kw):
        self.kw, self.saved = kw, {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.saved[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def __exit__(self, *a):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def main():
    import server
    import auth
    import httpx
    from models import UserInDB
    from services import card_owner as CO

    db = server.db
    server.mock_seed_data()
    T1 = "tenant-1"
    T2 = next(t["id"] for t in db.tenants.find({}, {"id": 1}) if t["id"] != T1)
    slug1 = db.tenants.find_one({"id": T1})["slug"]
    PW = "Medium-" + secrets.token_hex(4) + "!A1"

    def http(method, url, token=None, **kw):
        h = dict(kw.pop("headers", None) or {})
        if token:
            h["Authorization"] = "Bearer " + token

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=h, **kw)
        return asyncio.new_event_loop().run_until_complete(run())

    def make(email, role, tid, **extra):
        db.users.delete_many({"email": email})
        db.users.insert_one({**UserInDB(email=email, role=role, tenant_id=tid,
                                        hashed_password=auth.hash_password(PW)).model_dump(), **extra})

    def tok(email):
        r = http("POST", "/api/auth/login", json={"email": email, "password": PW})
        return (r.json() if r.status_code == 200 else {}).get("access_token")

    db.tenants.update_one({"id": T1}, {"$set": {"plan": "vip", "subscription_status": "active"}})
    from features import team_access as TA
    sids = [s["id"] for s in TA.stores(T1)]
    check(f"setup: the test shop has several stores ({len(sids)})", len(sids) >= 2)
    make("owner@medium.test", "business_owner", T1)
    owner = tok("owner@medium.test")
    check("setup: the owner signs in", bool(owner))

    # ------------------------------------------------------------------
    print("\n1. Reviews")
    cust = db.customers.find_one({"tenant_id": T1, "deleted_at": None, "barcode_id": {"$exists": True}})
    other = db.customers.find_one({"tenant_id": T1, "deleted_at": None, "id": {"$ne": cust["id"]},
                                   "barcode_id": {"$exists": True}})
    BC, OWN = cust["barcode_id"], {"X-Card-Key": CO.key_for(cust["barcode_id"])}
    r = http("POST", "/api/customer/reviews", json={"tenant_slug": slug1, "barcode_id": BC, "rating": 1, "text": "faux"})
    check(f"the old writer is gone ({r.status_code})", r.status_code in (404, 405))
    r = http("GET", f"/api/customer/reviews/{slug1}")
    check(f"the old public list is gone ({r.status_code})", r.status_code in (404, 405))
    from features import reviews as RV
    check("…and its code too", not hasattr(RV, "public_reviews") and not hasattr(RV, "submit_review"))
    n0 = db.reviews.count_documents({"customer_id": cust["id"]})
    r = http("POST", "/api/public/reviews", json={"customer_id": cust["id"], "barcode_id": BC, "rating": 2, "text": "faux"})
    check(f"the card page's writer refuses a stranger who names the client by id ({r.status_code})",
          r.status_code in (401, 403) and db.reviews.count_documents({"customer_id": cust["id"]}) == n0)
    r = http("POST", "/api/public/reviews", json={"customer_id": cust["id"], "rating": 2, "text": "faux"})
    check(f"…or by id only ({r.status_code})", r.status_code in (401, 403))
    r = http("POST", "/api/public/reviews", headers=OWN,
             json={"customer_id": other["id"], "barcode_id": BC, "rating": 2, "text": "faux"})
    check(f"one's own card key does not speak for another client ({r.status_code})",
          r.status_code in (400, 403) and not db.reviews.find_one({"customer_id": other["id"], "text": "faux"}))
    r = http("POST", "/api/public/reviews", headers=OWN,
             json={"customer_id": cust["id"], "barcode_id": BC, "rating": 9, "text": "Très bien"})
    check(f"the card's own phone still leaves its review ({r.status_code})", r.status_code == 200)
    r = http("POST", "/api/public/reviews", headers=OWN, json={"barcode_id": BC, "rating": 8, "text": "Bien"})
    check(f"…by card number too ({r.status_code})", r.status_code == 200)

    # ------------------------------------------------------------------
    print("\n2. Campaign clicks")
    c_ids = [c["id"] for c in db.customers.find({"tenant_id": T1, "deleted_at": None}, {"id": 1}).limit(3)]
    rec1, rec2, outsider = c_ids
    camp_id = "camp-medium-1"
    db.campaigns.insert_one({"id": camp_id, "tenant_id": T1, "name": "Test clics", "content": "Bonjour",
                             "status": "sent", "sent_at": datetime.now(timezone.utc),
                             "recipient_ids": [rec1, rec2], "offer_clicks": 0, "offer_clicks_unique": 0})
    camp = lambda: db.campaigns.find_one({"id": camp_id})
    http("POST", f"/api/campaigns/{camp_id}/track-click")
    check("a click naming no client counts nothing", camp().get("offer_clicks", 0) == 0)
    http("POST", f"/api/campaigns/{camp_id}/track-click", params={"customer_id": outsider})
    check("a click from someone it was not sent to counts nothing",
          camp().get("offer_clicks", 0) == 0 and outsider not in (camp().get("click_customer_ids") or []))
    http("POST", f"/api/campaigns/{camp_id}/track-click", params={"customer_id": "made-up-id"})
    check("…nor a made-up client", camp().get("offer_clicks", 0) == 0)
    for _ in range(3):
        http("POST", f"/api/campaigns/{camp_id}/track-click", params={"customer_id": rec1})
    http("POST", f"/api/campaigns/{camp_id}/track-click", params={"customer_id": rec2})
    check("every click of a real recipient counts (3 + 1)", camp().get("offer_clicks") == 4)
    check("…and the clients who clicked are counted once each", camp().get("offer_clicks_unique") == 2)
    row = db.campaign_clicks.find_one({"campaign_id": camp_id, "customer_id": rec1}) or {}
    check("each client's own clicks on the campaign are kept (3)", row.get("clicks") == 3 and row.get("tenant_id") == T1)
    check("…with when they first and last clicked", bool(row.get("first_at")) and bool(row.get("last_at")))
    d = http("GET", f"/api/owner/campaigns/{camp_id}/detail", owner).json()
    by = (d.get("stats") or {}).get("clicks_by_client") or []
    check(f"the campaign shows who clicked and how often, most first ({by[:2]})",
          [(p.get("id"), p.get("clicks")) for p in by] == [(rec1, 3), (rec2, 1)] and all(p.get("name") for p in by))
    r = http("POST", "/api/campaigns/nope/track-click", params={"customer_id": rec1})
    check("an unknown campaign is still 404", r.status_code == 404)

    # ------------------------------------------------------------------
    print("\n3. The receipt e-mail")
    from services import mailer
    sent = []
    _orig_send = mailer.send
    mailer.send = lambda **kw: sent.append(kw) or {"sent": True}
    try:
        db.tenants.update_one({"id": T1}, {"$set": {"name": "Café <b>Lumière</b>"}})
        r = http("POST", "/api/owner/receipts", owner, json={
            "amount_ttc": 12.5, "email": "client@exemple.fr",
            "label": '<a href="https://phish.example">Cliquez ici</a><img src=x onerror=alert(1)>'})
        html = (sent[-1] if sent else {}).get("html") or ""
        check(f"the receipt is still sent ({r.status_code})", r.status_code == 200 and sent)
        check("the owner's label is text, not HTML", "&lt;a href=" in html and "<a href" not in html and "<img" not in html)
        check("…the shop's name too", "Café &lt;b&gt;Lumière&lt;/b&gt;" in html and "<b>Lumière</b>" not in html)
        check("…and the e-mail's subject keeps the plain name", "Lumière" in (sent[-1].get("subject") or ""))
        db.tenants.update_one({"id": T1}, {"$set": {"name": "L'Atelier \"Chez Nous\""}})
        http("POST", "/api/owner/receipts", owner, json={"amount_ttc": 3, "email": "client@exemple.fr", "label": "Pain d'épices"})
        html = (sent[-1] if sent else {}).get("html") or ""
        check("an apostrophe or quote reads as is (« L'Atelier », « Pain d'épices »)",
              "L'Atelier \"Chez Nous\"" in html and "Pain d'épices" in html)
    finally:
        mailer.send = _orig_send
        db.tenants.update_one({"id": T1}, {"$set": {"name": "Café Lumière"}})

    # ------------------------------------------------------------------
    print("\n4. Cron without its secret")
    cron_paths = ["/api/cron/tick", "/api/cron/campaigns-due", "/api/cron/daily-triggers", "/api/cron/monthly-report"]
    with _Env(VERCEL="1", CRON_SECRET=None):
        server.CRON_SECRET = ""
        codes = [http("GET", p).status_code for p in cron_paths]
        check(f"on Vercel with no secret, no job runs (503) {codes}", codes == [503] * 4)
    with _Env(VERCEL="1", CRON_SECRET="s3cret-cron"):
        server.CRON_SECRET = "s3cret-cron"
        codes = [http("GET", p, headers={"authorization": "Bearer nope"}).status_code for p in cron_paths]
        check(f"a wrong secret is refused (401) {codes}", codes == [401] * 4)
    server.CRON_SECRET = ""

    class _Req:
        def __init__(self, h=None, q=None):
            self.headers, self.query_params = h or {}, q or {}
    with _Env(VERCEL=None, CRON_SECRET=None):
        try:
            server._cron_ok(_Req())
            ok_local = True
        except Exception:
            ok_local = False
        check("on a local server with no secret the job may run (tests, dev)", ok_local)
    with _Env(VERCEL="1", CRON_SECRET="s3cret-cron"):
        try:
            server._cron_ok(_Req({"authorization": "Bearer s3cret-cron"}))
            ok_right = True
        except Exception:
            ok_right = False
        check("the right secret is let in", ok_right)

    # ------------------------------------------------------------------
    print("\n5. A Wallet picture never opens an inside address")
    from services import safe_fetch as SF
    from features import wallet_passes as WP
    opened = []
    _orig_open = SF._open
    SF._open = lambda url, timeout, max_bytes: opened.append(url) or b"PNGDATA"
    real_gai = socket.getaddrinfo

    def fake_gai(host, *a, **kw):
        ips = {"photos.example.com": "93.184.216.34", "inside.example.com": "10.0.0.7",
               "meta.example.com": "169.254.169.254", "v6.example.com": "::1"}
        ip = ips.get(host)
        if ip is None:
            return real_gai(host, *a, **kw)
        fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(fam, socket.SOCK_STREAM, 6, "", (ip, 443))]
    socket.getaddrinfo = fake_gai
    try:
        bad = ["http://127.0.0.1:8765/api/admin", "http://localhost/x.png", "http://[::1]/x.png",
               "http://10.1.2.3/x.png", "http://192.168.1.1/x.png", "http://169.254.169.254/latest/meta-data/",
               "https://inside.example.com/x.png", "https://meta.example.com/x.png", "https://v6.example.com/x.png",
               "http://0.0.0.0/x.png", "file:///etc/passwd", "ftp://photos.example.com/x.png", "http://2130706433/x.png"]
        for u in bad:
            WP._FETCHED.pop(u, None)
            WP._MISSED.pop(u, None)
        got = [WP._fetch_image(u) for u in bad]
        check("no inside address, no other scheme, is opened", all(g is None for g in got) and not opened)
        check("unit: each one is refused by the checker", not any(SF.public_url(u) for u in bad))
        WP._FETCHED.pop("https://photos.example.com/logo.png", None)
        check("a picture on a public site still comes", WP._fetch_image("https://photos.example.com/logo.png") == b"PNGDATA"
              and opened == ["https://photos.example.com/logo.png"])
        check("unit: http on a public site is allowed", SF.public_url("http://photos.example.com/a.png"))
    finally:
        SF._open = _orig_open
        socket.getaddrinfo = real_gai
    # a redirect to an inside address is refused too
    import urllib.request as _ur
    h = SF._NoInsideRedirect()
    try:
        h.redirect_request(_ur.Request("https://photos.example.com/a"), None, 302, "Found", {},
                           "http://127.0.0.1/secret")
        redirected = True
    except Exception:
        redirected = False
    check("a redirect to an inside address is refused", not redirected)
    check("unit: a picture over the size limit is not read", SF.MAX_BYTES <= 10 * 1024 * 1024)

    # ------------------------------------------------------------------
    print("\n6. The welcome points, once — even when two requests race")
    from features import auto_messages as AM
    from features import welcome_bonus as WB

    class _StaleColl:
        def __init__(self, real):
            self.real = real

        def find_one(self, *a, **kw):            # both requests read « not claimed yet »
            return None

        def __getattr__(self, n):
            return getattr(self.real, n)

    class _StaleDB:
        def __init__(self, real):
            self.real = real

        def __getattr__(self, n):
            c = getattr(self.real, n)
            return _StaleColl(c) if n == "welcome_bonus_claims" else c

        def __getitem__(self, n):
            return getattr(self, n)

    db.earn_rules.update_one({"tenant_id": T1}, {"$set": {"tenant_id": T1, "enabled": True,
                                                          "welcome_bonus_points": 15}}, upsert=True)
    import features.welcome_bonus as _wbm
    _orig_state = _wbm.welcome_state
    _wbm.welcome_state = lambda tid: {"active": True, "points": 15, "message": "", "enabled": True,
                                      "only_first_visit": False}
    try:
        newc = {"id": "c-race-1", "tenant_id": T1, "barcode_id": "FT-RACE0001", "name": "Course Test",
                "points": 0, "visits": 0, "deleted_at": None}
        db.customers.insert_one(dict(newc))
        _orig_am, AM._db = AM._db, _StaleDB(db)
        try:
            a = AM.credit_welcome_points(T1, newc)
            b = AM.credit_welcome_points(T1, newc)
        finally:
            AM._db = _orig_am
        pts = db.customers.find_one({"id": "c-race-1"})["points"]
        check(f"two racing credits give the points once ({a}, {b} → {pts})", pts == 15 and sorted([a, b]) == [0, 15])
        check("…and one claim is written", db.welcome_bonus_claims.count_documents({"customer_id": "c-race-1"}) == 1)
        newc2 = {**newc, "id": "c-race-2", "barcode_id": "FT-RACE0002"}
        db.customers.insert_one(dict(newc2))
        AM._db = _StaleDB(db)
        try:
            AM.welcome(T1, newc2)
            AM.welcome(T1, newc2)
        finally:
            AM._db = _orig_am
        check("the welcome message's points, once too", db.customers.find_one({"id": "c-race-2"})["points"] == 15)
        newc3 = {**newc, "id": "c-race-3", "barcode_id": "FT-RACE0003"}
        db.customers.insert_one(dict(newc3))
        _orig_wb, WB._db = WB._db, _StaleDB(db)
        try:
            for _ in range(2):
                WB.claim_welcome_bonus(WB.WelcomeBonusClaim(tenant_slug=slug1, barcode_id="FT-RACE0003"))
        finally:
            WB._db = _orig_wb
        check("the card page's claim, once too", db.customers.find_one({"id": "c-race-3"})["points"] == 15)
    finally:
        _wbm.welcome_state = _orig_state

    # ------------------------------------------------------------------
    # since 2026-12-25 it reads its own store's instead (test_store_campaign_reports)
    print("\n7. The whole shop's campaign report is not a one-store account's")
    month = "2026-11"
    db.campaign_reports.delete_many({"tenant_id": T1})
    data = {"label": "Novembre 2026", "shop": "SECRET-SIEGE", "totals": {"campaigns": 1, "revenue": 98765.0}, "campaigns": []}
    db.campaign_reports.insert_one({"tenant_id": T1, "month": month, "data": data, "generated_at": datetime.now(timezone.utc)})
    make("mgr@medium.test", "manager", T1, branch_ids=[sids[1]])
    make("admfull@medium.test", "administrateur", T1, branch_ids=list(sids))
    mgr, admfull = tok("mgr@medium.test"), tok("admfull@medium.test")
    check("setup: a one-store manager and an all-stores administrateur sign in", bool(mgr) and bool(admfull))
    for path in ("/api/owner/campaign-reports", f"/api/owner/campaign-reports/{month}",
                 f"/api/owner/campaign-reports/{month}/pdf"):
        for q in ("", "?view=company"):
            r = http("GET", path + q, mgr)
            check(f"the one-store manager never sees the shop's {(path.split('reports')[1] or '/') + q} ({r.status_code})",
                  r.status_code == (403 if q else 200) and b"SECRET-SIEGE" not in r.content and b"98765" not in r.content)
    whole = f"/api/owner/campaign-reports/{month}?view=company"
    check("the owner reads it", http("GET", whole, owner).json()["data"]["shop"] == "SECRET-SIEGE")
    check("an all-stores administrateur does not (the owner's alone)", http("GET", whole, admfull).status_code == 403)

    # ------------------------------------------------------------------
    print("\n8. A main-store client is not a one-store administrateur's")
    make("adm1store@medium.test", "administrateur", T1, branch_ids=[sids[1]])
    adm1 = tok("adm1store@medium.test")
    db.customers.insert_one({"id": "c-main-1", "tenant_id": T1, "barcode_id": "FT-MAIN0001", "name": "Main Client",
                             "deleted_at": None, "visits": 2})          # signed up before the stores: no branch_id
    r = http("PUT", "/api/owner/customers/c-main-1/home-store", adm1, json={"branch_id": sids[1]})
    check(f"it cannot pull a client with no store written (the main one) ({r.status_code})",
          r.status_code == 403 and not db.customers.find_one({"id": "c-main-1"}).get("branch_id"))
    r = http("PUT", "/api/owner/customers/c-main-1/home-store", owner, json={"branch_id": sids[1]})
    check(f"the owner still moves them ({r.status_code})", r.status_code == 200)

    # ------------------------------------------------------------------
    print("\n9. The Stripe webhook with an empty secret")
    from features import billing as B
    _cfg, _sec, _stripe = B.is_configured, B.STRIPE_WEBHOOK_SECRET, B.stripe
    called = []

    class _FakeStripe:
        class Webhook:
            @staticmethod
            def construct_event(**kw):
                called.append(kw)
                return {"type": "checkout.session.completed", "data": {"object": {}}}
    B.is_configured, B.STRIPE_WEBHOOK_SECRET, B.stripe = (lambda: True), "", _FakeStripe
    try:
        r = http("POST", "/api/billing/webhook", content=b"{}", headers={"stripe-signature": "t=1,v1=x"})
        check(f"nothing is read while the secret is empty ({r.status_code})", r.status_code == 503 and not called)
    finally:
        B.is_configured, B.STRIPE_WEBHOOK_SECRET, B.stripe = _cfg, _sec, _stripe

    # ------------------------------------------------------------------
    print("\n10. CORS")
    r = http("GET", "/api/health", headers={"Origin": "https://evil.example", "Cookie": "access_token=x"})
    check(f"another site gets no CORS answer ({r.headers.get('access-control-allow-origin')})",
          r.headers.get("access-control-allow-origin") is None)
    r = http("OPTIONS", "/api/owner/customers", headers={"Origin": "https://evil.example",
                                                        "Access-Control-Request-Method": "GET"})
    check("…not even to its preflight", r.headers.get("access-control-allow-origin") is None)
    for good in ("https://app.fidclic.com", "https://fidclic.com", "https://www.fidclic.com"):
        r = http("GET", "/api/health", headers={"Origin": good})
        check(f"{good} is answered", r.headers.get("access-control-allow-origin") == good)

    # ------------------------------------------------------------------
    print("\n11. Security headers")
    from services import security_headers as SH
    r = http("GET", "/api/health")
    hd = {k.lower(): v for k, v in r.headers.items()}
    check("API: nosniff", hd.get("x-content-type-options") == "nosniff")
    check("API: no other site may frame it", hd.get("x-frame-options") == "SAMEORIGIN")
    check("API: HTTPS only (HSTS)", "max-age=" in (hd.get("strict-transport-security") or ""))
    check("API: a CSP that runs nothing", "default-src 'none'" in (hd.get("content-security-policy") or "")
          and "frame-ancestors 'self'" in hd.get("content-security-policy", ""))
    kept = SH.apply({"Content-Security-Policy": "sandbox"})
    check("unit: a response's own CSP (a stored picture) is kept", kept["Content-Security-Policy"] == "sandbox"
          and kept["X-Content-Type-Options"] == "nosniff")
    vj = json.load(open(os.path.join(ROOT, "vercel.json")))
    page = next((h for h in vj.get("headers", []) if h.get("source") == SH.PAGE_SOURCE), None)
    got = {x["key"]: x["value"] for x in (page or {}).get("headers", [])}
    check("vercel.json sends the page headers", bool(page))
    check("…the same CSP as the code", got.get("Content-Security-Policy") == SH.page_csp())
    check("…and the same safe headers", all(got.get(k) == v for k, v in SH.SAFE.items()))
    csp = SH.page_csp()
    for part in ("default-src 'self'", "object-src 'none'", "base-uri 'self'", "frame-ancestors 'self'",
                 "https://accounts.google.com", "https://appleid.cdn-apple.com", "https://fonts.gstatic.com",
                 "https://translate.googleapis.com", "https://unpkg.com", "https://cdn.jsdelivr.net"):
        check(f"CSP names {part}", part in csp)
    connect = csp.split("connect-src", 1)[1].split(";", 1)[0]
    check("the card editor can read back the photo the owner just picked (fetch of data:/blob:, « Ajuster »)",
          " data:" in connect and " blob:" in connect)
    check("CSP never allows inline scripts or eval", "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
          and "unsafe-eval" not in csp)
    index = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
    inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", index, re.S)
    hashes = ["'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'" for s in inline]
    check(f"every inline script of index.html is named by its hash ({len(hashes)})",
          hashes and all(h in csp for h in hashes))
    built = os.path.join(ROOT, "dist", "index.html")
    if os.path.isfile(built):
        b_inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", open(built, encoding="utf-8").read(), re.S)
        b_hashes = ["'sha256-" + base64.b64encode(hashlib.sha256(x.encode()).digest()).decode() + "'" for x in b_inline]
        check("…and the built index.html's too (what Vercel serves)", all(h in csp for h in b_hashes))
    if not (hashes and all(h in csp for h in hashes)):
        print("    expected INLINE_SCRIPT_HASHES:", hashes)
    check("index.html has no inline event handler (onclick=…)", not re.search(r"""\son[a-z]+\s*=\s*["\\']""", index))
    src_hits = []
    for base, _dirs, files in os.walk(os.path.join(ROOT, "src")):
        for f in files:
            if f.endswith((".jsx", ".js")) and ".test." not in f:
                t = open(os.path.join(base, f), encoding="utf-8").read()
                if re.search(r"<script>|<script\s[^>]*>[^<]|<\\/script>", t):
                    src_hits.append(f)
    check(f"no page writes an inline script into a new window {src_hits}", not src_hits)
    r = http("POST", "/api/csp-report", content=json.dumps({"csp-report": {"violated-directive": "script-src",
                                                                             "blocked-uri": "https://x.example"}}),
             headers={"content-type": "application/csp-report"})
    check(f"the browser's CSP reports are taken ({r.status_code})", r.status_code == 204)
    r = http("POST", "/api/csp-report", content=b"x" * 200_000, headers={"content-type": "application/csp-report"})
    check(f"…a huge one is refused, nothing kept ({r.status_code})", r.status_code in (204, 413))

    print(f"\n{passed} passed, {failed} failed")
    return failed == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
