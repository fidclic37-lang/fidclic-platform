"""
The « serious » holes of the 2026-12-21 audit, closed:
  1. an account whose role is lowered (administrateur → employé) loses the old
     role at once: its open sessions end, and a token carrying a role the
     account no longer has is refused everywhere (it never slides on /me);
  2. a custom role (« membre ») with page rights does not reach what only the
     owner and an administrateur may do on the security page (the till code,
     « cet appareil est la caisse »), even though those paths are « common »;
  3. « Se déconnecter » ends the session on the server, not only the cookie;
  4. choosing a new password from the e-mailed link ends every open session;
  5. a shop's login: 5 wrong passwords or 2FA codes → blocked one hour
     (user, 2026-12-22), unknown e-mails alike so nothing tells which exist;
  6. the public signup: 100 new cards per hour per internet address and shop
     (user, 2026-12-22).

Run: cd api && /usr/local/bin/python3 tests/test_security_serious.py
"""
import asyncio
import hashlib
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-security-serious")
os.environ.setdefault("DISABLE_SEED", "1")
for _k in ("VERCEL", "VERCEL_ENV", "MONGODB_URI"):
    os.environ.pop(_k, None)
passed = failed = 0


def check(label, cond):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def main():
    import server
    import auth
    import httpx
    from models import UserInDB

    db = server.db
    server.mock_seed_data()
    T1 = "tenant-1"
    T2 = next(t["id"] for t in db.tenants.find({}, {"id": 1}) if t["id"] != T1)
    slug1 = db.tenants.find_one({"id": T1})["slug"]
    slug2 = db.tenants.find_one({"id": T2})["slug"]
    PW = "Serious-" + secrets.token_hex(4) + "!A1"
    H = {"X-FidClic-Store": "branch-lumiere-main"}

    def http(method, url, token=None, **kw):
        h = dict(kw.pop("headers", None) or {})
        if token:
            h["Authorization"] = "Bearer " + token

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=h, **kw)
        return asyncio.new_event_loop().run_until_complete(run())

    def login(email, password=PW, ip=None):
        return http("POST", "/api/auth/login", json={"email": email, "password": password},
                    headers={"x-forwarded-for": ip} if ip else None)

    def tok(email):
        r = login(email)
        return (r.json() if r.status_code == 200 else {}).get("access_token")

    def make(email, role, tid):
        db.users.delete_many({"email": email})
        db.users.insert_one(UserInDB(email=email, role=role, tenant_id=tid,
                                     hashed_password=auth.hash_password(PW)).model_dump())

    db.tenants.update_one({"id": T1}, {"$set": {"plan": "vip"}})        # room for the test's team accounts
    from features import team_access as TA
    sids = [s["id"] for s in TA.stores(T1)]
    make("owner1@serious.test", "business_owner", T1)
    o1 = tok("owner1@serious.test")
    check("setup: the owner signs in", bool(o1))

    # ------------------------------------------------------------------
    print("\n1. A lowered role is gone at once")
    r = http("POST", "/api/owner/team-access/users", o1, headers=H, json={
        "email": "adm1@serious.test", "role": "administrateur", "password": PW,
        "first_name": "Ad", "last_name": "Min", "branch_ids": sids})
    check("setup: an administrateur is created", r.status_code in (200, 201))
    adm = tok("adm1@serious.test")
    uid = db.users.find_one({"email": "adm1@serious.test"})["id"]
    check("the administrateur reads the clients", http("GET", "/api/owner/customers", adm, headers=H).status_code == 200)
    r = http("PUT", f"/api/owner/team-access/users/{uid}", o1, headers=H, json={"role": "staff", "branch_ids": sids[:1]})
    check("the owner lowers it to employé", r.status_code == 200 and db.users.find_one({"id": uid})["role"] == "staff")
    check("its open sessions are ended", db.user_sessions.count_documents(
        {"email": "adm1@serious.test", "revoked_at": None}) == 0)
    check("the old token no longer reads the clients",
          http("GET", "/api/owner/customers", adm, headers=H).status_code == 401)
    check("the old token no longer opens the security page",
          http("GET", "/api/security/overview", adm, headers=H).status_code == 401)
    me = http("GET", "/api/auth/me", adm)
    check("/me refuses the old token (no fresh token with the old role)",
          me.status_code == 401 and "access_token" not in (me.json() if me.headers.get("content-type", "").startswith("application/json") else {}))
    staff = tok("adm1@serious.test")
    check("a fresh login works", bool(staff))
    check("…as employé: the clients stay closed",
          http("GET", "/api/owner/customers", staff, headers=H).status_code == 403)
    check("…and the scan stays open", http("GET", "/api/auth/me", staff).json().get("role") == "staff")

    # a role changed straight in the database (any other route that changes it)
    make("mgr1@serious.test", "manager", T1)
    mgr = tok("mgr1@serious.test")
    check("setup: a manager signs in", http("GET", "/api/security/overview", mgr, headers=H).status_code == 200)
    db.users.update_one({"email": "mgr1@serious.test"}, {"$set": {"role": "staff"}})
    check("a token whose role the account lost is refused on a team route",
          http("GET", "/api/security/overview", mgr, headers=H).status_code == 401)
    db.users.update_one({"email": "mgr1@serious.test"}, {"$set": {"role": "manager", "tenant_id": T2}})
    check("…and one whose shop changed", http("GET", "/api/security/overview", mgr, headers=H).status_code == 401)
    db.users.update_one({"email": "mgr1@serious.test"}, {"$set": {"tenant_id": T1}})
    check("same role, same shop: still works", http("GET", "/api/security/overview", mgr, headers=H).status_code == 200)

    # a change of name only keeps the person signed in
    r = http("POST", "/api/owner/team-access/users", o1, headers=H, json={
        "email": "adm2@serious.test", "role": "administrateur", "password": PW,
        "first_name": "Bo", "last_name": "B", "branch_ids": sids})
    check("setup: a second administrateur is created", r.status_code in (200, 201))
    adm2 = tok("adm2@serious.test")
    uid2 = db.users.find_one({"email": "adm2@serious.test"})["id"]
    r = http("PUT", f"/api/owner/team-access/users/{uid2}", o1, headers=H,
             json={"role": "administrateur", "first_name": "Bob", "last_name": "B", "branch_ids": sids})
    check("renaming keeps the role", r.status_code == 200)
    check("renaming does not sign the person out",
          http("GET", "/api/owner/customers", adm2, headers=H).status_code == 200)

    # switched off by the owner: every session ends, /me included
    make("stf9@serious.test", "staff", T1)
    db.users.update_one({"email": "stf9@serious.test"}, {"$set": {"branch_ids": sids[:1], "id": "u-stf9"}})
    stf = tok("stf9@serious.test")
    check("setup: the employé is signed in", http("GET", "/api/auth/me", stf).status_code == 200)
    r = http("POST", "/api/owner/team-access/users/u-stf9/status", o1, headers=H, json={"active": False})
    check("the owner switches the employé off", r.status_code == 200)
    check("its sessions are ended", db.user_sessions.count_documents({"email": "stf9@serious.test", "revoked_at": None}) == 0)
    check("/me refuses the switched-off employé's token", http("GET", "/api/auth/me", stf).status_code == 401)
    db.users.update_one({"email": "stf9@serious.test"}, {"$set": {"active": False}})
    db.user_sessions.update_many({"email": "stf9@serious.test"}, {"$set": {"revoked_at": None}})
    check("/me refuses a switched-off account even with an open session",
          http("GET", "/api/auth/me", stf).status_code == 401)

    import auth as A
    check("unit: team status carries the role and the shop",
          (TA.status_of("adm2@serious.test") or {}).get("role") == "administrateur"
          and (TA.status_of("adm2@serious.test") or {}).get("tenant_id") == T1)
    check("unit: unknown account → no status", TA.status_of("nobody@serious.test") is None)

    # ------------------------------------------------------------------
    print("\n2. A custom role does not reach the owner-only security actions")
    r = http("POST", "/api/owner/team-access/roles", o1, headers=H,
             json={"label": "Caissier Test", "perms": {"scan": "edit", "customers": "view", "settings": "edit"}})
    key = r.json().get("role") if r.status_code == 200 else None
    check("setup: a custom role is made", bool(key))
    r = http("POST", "/api/owner/team-access/users", o1, headers=H, json={
        "email": "mem1@serious.test", "role": key, "password": PW, "first_name": "Me", "last_name": "M",
        "branch_ids": sids})
    mem = tok("mem1@serious.test")
    check("setup: the member signs in", bool(mem))
    r = http("PUT", "/api/security/caisse/code", mem, headers=H, json={"on": True, "code": "4321"})
    check("the member cannot set the till code", r.status_code == 403)
    t1 = db.tenants.find_one({"id": T1}) or {}
    check("…and the shop's till code is untouched", not (t1.get("caisse_pin") or {}).get("on"))
    r = http("POST", "/api/security/caisse", mem, headers=H, json={"store_id": sids[0]})
    check("the member cannot make its device the till", r.status_code == 403)
    check("the member still sees its own security page",
          http("GET", "/api/security/overview", mem, headers=H).status_code == 200)
    r = http("POST", "/api/security/password", mem, headers=H,
             json={"current": PW, "new": PW + "Zz9"})
    check("the member still changes its own password", r.status_code == 200)
    r = http("PUT", "/api/security/caisse/code", adm2, headers=H, json={"on": True, "code": "4321"})
    check("an administrateur still sets the till code", r.status_code == 200)
    r = http("PUT", "/api/security/caisse/code", o1, headers=H, json={"on": False})
    check("the owner still sets the till code", r.status_code == 200)

    # the security page of a custom role: its own activity and itself only;
    # the owner and an administrateur still see the whole team (user, 2026-12-22)
    tok("adm2@serious.test")                                  # a login of someone else in the journal
    act = http("GET", "/api/security/activity", mem, headers=H)
    by = {a.get("by") for a in (act.json().get("activity") or [])} if act.status_code == 200 else {"?"}
    mem_name = "Me M"
    check("the member's activity list shows only its own actions", act.status_code == 200 and by <= {mem_name})
    ov = http("GET", "/api/security/overview", mem, headers=H).json()
    team_emails = {m.get("email") for m in (ov.get("team") or [])}
    check("the member's security page lists only itself in the team", team_emails <= {"mem1@serious.test"})
    act_o = http("GET", "/api/security/activity", o1, headers=H).json().get("activity") or []
    check("the owner still sees the others' activity", any(a.get("by") != mem_name for a in act_o) and len({a.get("by") for a in act_o}) > 1)
    act_a = http("GET", "/api/security/activity", adm2, headers=H)
    check("an administrateur still sees the others' activity",
          act_a.status_code == 200 and len({a.get("by") for a in act_a.json().get("activity") or []}) > 1)
    ov_a = http("GET", "/api/security/overview", adm2, headers=H).json()
    check("an administrateur still lists the team", len(ov_a.get("team") or []) > 1)

    # a custom role WITH the « Équipe » page: still only itself on the security page
    r = http("POST", "/api/owner/team-access/roles", o1, headers=H,
             json={"label": "Chef Test", "perms": {"scan": "edit", "team": "edit", "customers": "view"}})
    key2 = r.json().get("role") if r.status_code == 200 else None
    http("POST", "/api/owner/team-access/users", o1, headers=H, json={
        "email": "mem2@serious.test", "role": key2, "password": PW, "first_name": "Chef", "last_name": "C",
        "branch_ids": sids})
    chef = tok("mem2@serious.test")
    http("POST", "/api/owner/team-access/users", o1, headers=H, json={
        "email": "stf3@serious.test", "role": "staff", "password": PW, "first_name": "Emp", "last_name": "E",
        "branch_ids": sids[:1]})
    tok("stf3@serious.test")                                   # the employé signs in: a line in the journal
    act = http("GET", "/api/security/activity", chef, headers=H)
    by2 = {a.get("by") for a in (act.json().get("activity") or [])} if act.status_code == 200 else {"?"}
    check("a custom role with « Équipe » still sees only its own activity",
          act.status_code == 200 and by2 <= {"Chef C"})
    ov = http("GET", "/api/security/overview", chef, headers=H).json()
    check("…and only itself in the security page's team list",
          {m.get("email") for m in (ov.get("team") or [])} <= {"mem2@serious.test"})
    act_o = http("GET", "/api/security/activity", o1, headers=H).json().get("activity") or []
    check("…while the owner sees the employé's sign-in", any(a.get("by") == "Emp E" for a in act_o))
    act_a = http("GET", "/api/security/activity", adm2, headers=H).json().get("activity") or []
    check("…and so does the administrateur", any(a.get("by") == "Emp E" for a in act_a))

    from features import role_perms as RP

    class _Req:
        def __init__(self, path, method):
            self.method = method
            self.url = type("U", (), {"path": path})()
            self.headers = H
            self.state = type("S", (), {})()
    mem_token = A.TokenData(email="mem1@serious.test", role="membre", tenant_id=T1)
    check("unit: common path, owner-only endpoint → no say from page rights",
          RP.check(mem_token, _Req("/api/security/caisse/code", "PUT"), ["business_owner", "administrateur"]) is None)
    check("unit: common path open to the team → allowed",
          RP.check(mem_token, _Req("/api/security/overview", "GET"), ["business_owner", "administrateur", "manager"]) is True)

    # ------------------------------------------------------------------
    print("\n3. « Se déconnecter » ends the session on the server")
    make("owner3@serious.test", "business_owner", T2)
    phone = tok("owner3@serious.test")
    laptop = tok("owner3@serious.test")
    check("setup: two devices signed in", http("GET", "/api/auth/me", phone).status_code == 200)
    r = http("POST", "/api/auth/logout", phone)
    check("logout answers 200", r.status_code == 200)
    check("the logged-out token is refused", http("GET", "/api/auth/me", phone).status_code == 401)
    check("the other device stays signed in", http("GET", "/api/auth/me", laptop).status_code == 200)
    check("one session revoked, one open",
          db.user_sessions.count_documents({"email": "owner3@serious.test", "revoked_at": None}) == 1)
    lt = tok("owner3@serious.test")
    r = http("POST", "/api/auth/logout", headers={"Cookie": f"access_token={lt}"})
    check("logout by cookie ends that session too", http("GET", "/api/auth/me", lt).status_code == 401)
    check("logout with no token answers 200", http("POST", "/api/auth/logout").status_code == 200)
    check("logout with a broken token answers 200", http("POST", "/api/auth/logout", "not.a.token").status_code == 200)
    forged = auth.jwt.encode({"sub": "owner3@serious.test", "sid": "x" * 32,
                              "exp": datetime.now(timezone.utc) + timedelta(minutes=5)}, "wrong-key", algorithm="HS256")
    http("POST", "/api/auth/logout", forged)
    check("a token signed with another key ends nothing", http("GET", "/api/auth/me", laptop).status_code == 200)

    # ------------------------------------------------------------------
    print("\n4. A new password from the e-mailed link ends every session")
    make("owner4@serious.test", "business_owner", T2)
    a, b = tok("owner4@serious.test"), tok("owner4@serious.test")
    raw = secrets.token_urlsafe(32)
    db.password_resets.insert_one({"id": "r1", "email": "owner4@serious.test",
                                   "token_hash": hashlib.sha256(raw.encode()).hexdigest(), "used": False,
                                   "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
                                   "created_at": datetime.now(timezone.utc).isoformat()})
    NEW = "Brand-New-" + secrets.token_hex(4) + "!9"
    r = http("POST", "/api/auth/reset-password", json={"token": raw, "new_password": NEW})
    check("the reset answers 200", r.status_code == 200)
    check("device A is signed out", http("GET", "/api/auth/me", a).status_code == 401)
    check("device B is signed out", http("GET", "/api/auth/me", b).status_code == 401)
    check("the new password signs in", login("owner4@serious.test", NEW).status_code == 200)

    # ------------------------------------------------------------------
    print("\n5. 5 wrong passwords → blocked one hour")
    make("owner5@serious.test", "business_owner", T2)
    codes = [login("owner5@serious.test", f"wrong-{i}").status_code for i in range(4)]
    check("4 wrong passwords: refused, not blocked", codes == [400] * 4)
    r = login("owner5@serious.test", "wrong-5")
    check("the 5th wrong password blocks (429)", r.status_code == 429)
    check("…with a French message saying how long", "bloqué" in r.text and "60 min" in r.text)
    r = login("owner5@serious.test")
    check("the right password is refused while blocked", r.status_code == 429)
    check("…also typed in capitals", login("OWNER5@serious.test").status_code == 429)
    check("another account is not blocked", login("owner4@serious.test", NEW).status_code == 200)
    g = db.login_guard.find_one({"email": "owner5@serious.test"}) or {}
    lock = g.get("locked_until")
    if lock is not None and lock.tzinfo is None:
        lock = lock.replace(tzinfo=timezone.utc)
    left = (lock - datetime.now(timezone.utc)).total_seconds() / 60 if lock else 0
    check("the block lasts one hour", 58 <= left <= 61)
    db.login_guard.update_one({"email": "owner5@serious.test"},
                              {"$set": {"locked_until": datetime.now(timezone.utc) - timedelta(seconds=1),
                                        "first_at": datetime.now(timezone.utc) - timedelta(hours=2)}})
    check("after the hour the right password works", login("owner5@serious.test").status_code == 200)
    codes = [login("owner5@serious.test", f"again-{i}").status_code for i in range(4)]
    check("a success starts the count again (4 more wrong: not blocked)", 429 not in codes)
    check("…and the right password still works", login("owner5@serious.test").status_code == 200)

    codes = [login("ghost@serious.test", f"x{i}").status_code for i in range(6)]
    check("an unknown e-mail is blocked the same way (nothing tells it is unknown)",
          codes[:4] == [400] * 4 and codes[4] == 429 and codes[5] == 429)

    # wrong passwords spread over more than an hour do not add up
    make("owner6@serious.test", "business_owner", T2)
    for i in range(4):
        login("owner6@serious.test", f"w{i}")
    db.login_guard.update_one({"email": "owner6@serious.test"},
                              {"$set": {"first_at": datetime.now(timezone.utc) - timedelta(minutes=61)}})
    check("4 old wrong + 1 new wrong (an hour later): not blocked",
          login("owner6@serious.test", "w5").status_code == 400)

    # 2FA codes count like passwords
    from features import security_page as SEC
    make("owner7@serious.test", "business_owner", T2)
    db.users.update_one({"email": "owner7@serious.test"},
                        {"$set": {"totp_enabled": True, "totp_secret": "JBSWY3DPEHPK3PXP", "totp_backup": []}})
    r = login("owner7@serious.test")
    challenge = (r.json() if r.status_code == 200 else {}).get("challenge")
    check("setup: the password asks for the 2FA code", bool(challenge))
    codes = [http("POST", "/api/auth/login/2fa", json={"challenge": challenge, "code": "000000"}).status_code
             for _ in range(6)]
    check("5 wrong 2FA codes block the account", codes[:4] == [400] * 4 and codes[4] == 429 and codes[5] == 429)
    check("…and the password step is blocked too", login("owner7@serious.test").status_code == 429)

    # the reset link frees a blocked owner
    for i in range(5):
        login("owner4@serious.test", f"bad{i}")
    check("setup: owner4 blocked", login("owner4@serious.test", NEW).status_code == 429)
    raw2 = secrets.token_urlsafe(32)
    db.password_resets.insert_one({"id": "r2", "email": "owner4@serious.test",
                                   "token_hash": hashlib.sha256(raw2.encode()).hexdigest(), "used": False,
                                   "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
                                   "created_at": datetime.now(timezone.utc).isoformat()})
    NEW2 = NEW + "b"
    http("POST", "/api/auth/reset-password", json={"token": raw2, "new_password": NEW2})
    check("a new password from the link lifts the block", login("owner4@serious.test", NEW2).status_code == 200)

    from features import login_guard as LG
    check("unit: the limits are 5 tries and 60 minutes", LG.MAX_FAILED == 5 and LG.LOCK_MINUTES == 60)
    check("unit: an e-mail is read trimmed and in small letters", LG.key(" A@B.Test ") == "a@b.test")
    check("unit: an empty e-mail blocks nothing", LG.locked_minutes("") == 0)

    # ------------------------------------------------------------------
    print("\n6. 100 new cards per hour per internet address and shop")
    store1 = sids[0]
    store2 = (TA.stores(T2) or [{}])[0].get("id")

    def join(slug, i, ip, store):
        body = {"name": f"Client Test{i}", "email": f"c{i}.{ip.replace('.', '')}@serious.test",
                "phone": f"06{(30000000 + i) % 100000000:08d}"[:10], "postal_code": "37000",
                "birthday": "1990-01-01", "consent": True, "accept_terms": True,
                **({"store": store} if store else {})}
        return http("POST", f"/api/join/{slug}", json=body, headers={"x-forwarded-for": ip})

    codes = [join(slug1, i, "203.0.113.7", store1).status_code for i in range(100)]
    check("100 signups from one address are accepted", sum(c == 200 for c in codes) == 100)
    r = join(slug1, 100, "203.0.113.7", store1)
    check("the 101st from that address is refused (429)", r.status_code == 429)
    check("…with a French message", "inscription" in r.text.lower())
    check("…and no card is made", not db.customers.find_one({"tenant_id": T1, "email": "c100.20301137@serious.test"}))
    check("another address signs up", join(slug1, 101, "198.51.100.4", store1).status_code == 200)
    check("the same address signs up at another shop", join(slug2, 102, "203.0.113.7", store2).status_code == 200)
    db.signup_guard.update_many({}, {"$set": {"hour": 0}})
    check("the next hour the address signs up again", join(slug1, 103, "203.0.113.7", store1).status_code == 200)
    check("unit: SIGNUPS_PER_HOUR is 100", LG.SIGNUPS_PER_HOUR == 100)
    check("unit: a signup with no address is not limited", LG.signup_allowed(T1, "") is True)

    # The local e2e server signs up hundreds of test cards from 127.0.0.1 in
    # one run: it may raise the limit, a Vercel deploy never can.
    import os as _os
    _saved = {k: _os.environ.get(k) for k in ("SIGNUP_LIMIT_PER_HOUR", "VERCEL")}
    try:
        _os.environ.pop("VERCEL", None)
        _os.environ["SIGNUP_LIMIT_PER_HOUR"] = "100000"
        db.signup_guard.update_one({"tenant_id": T1, "ip": "203.0.113.7", "hour": LG._hour()}, {"$set": {"n": 100}}, upsert=True)
        check("unit: a local test server may raise the limit", LG.signup_cap() == 100000)
        check("…and the 101st address-signup then passes",
              join(slug1, 104, "203.0.113.7", store1).status_code == 200)
        _os.environ["VERCEL"] = "1"
        check("unit: on Vercel the switch is ignored (100)", LG.signup_cap() == 100)
        check("…so the next one is refused there", join(slug1, 105, "203.0.113.7", store1).status_code == 429)
        _os.environ.pop("VERCEL", None)
        for bad in ("", "abc", "0", "-5"):
            _os.environ["SIGNUP_LIMIT_PER_HOUR"] = bad
            check(f"unit: a wrong value {bad!r} keeps 100", LG.signup_cap() == 100)
    finally:
        for k, v in _saved.items():
            if v is None:
                _os.environ.pop(k, None)
            else:
                _os.environ[k] = v

    print(f"\n{passed} passed, {failed} failed")
    return failed == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
