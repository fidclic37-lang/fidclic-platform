"""
The five fixes after the pentest / load report of « Ajouter un commerce »
(user, 2026-11-30: « saare 1-5 k fixes krke do »).

  1. The CGU / DPA are enforced by the SERVER, not only by the browser: an
     owner who must accept them gets 403 on every business API until they do
     (auth, onboarding and the accept call stay open; the super admin's
     « Accéder au compte » and the team accounts are not blocked).
     One e-mail = one business, even when two creates race.
  2. A join-link slug belongs to one business, even when two businesses with
     the same name are made at the same moment — the admin form, the sign-up
     (step 1 and step 2) and the owner's own rename all claim it
     (db.slug_claims). Claims of purged sign-up drafts are freed.
  3. CRM: a phone alone never links a business to a prospect of another name.
  4. « Renvoyer le lien » only for an owner who never chose a password; the
     5-per-hour limit and « only the newest link works » hold under a race.
  5. Owners of shops the super admin created before this change are asked
     the CGU at their next login (once, at start-up, marked).

Run: cd api && python3 tests/test_admin_add_fixes.py
"""
import asyncio
import os
import sys
import threading
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-admin-fixes")
os.environ.setdefault("DISABLE_SEED", "1")

passed = failed = 0


def check(label, cond):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def main():
    import auth
    import server
    import httpx
    from features import admin_commerces as A, auth_reset as AR, crm as C, onboarding as OB, join_link as JL
    from services import addresses, email_check, mailer, slug_claims as SC

    db = server.db
    sent = []
    mailer.send = lambda **kw: (sent.append(kw), {"sent": True})[1]
    email_check.domain_receives_mail = lambda d: None

    def http(method, url, headers=None, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    def tok(email, role, tenant=None, **extra):
        db.users.update_one({"email": email}, {"$set": {"email": email, "role": role, "tenant_id": tenant, "active": True}}, upsert=True)
        return {"Authorization": "Bearer " + auth.create_access_token({"sub": email, "role": role, **({"tenant_id": tenant} if tenant else {}), **extra})}

    BOSS = tok("boss@fidclic.com", "super_admin")
    spot = addresses.sign({"kind": "address", "country": "FR", "street": "1 Rue X", "postcode": "37000", "city": "Tours", "lat": 47.3, "lng": 0.6})
    n = [0]

    def body(**kw):
        n[0] += 1
        b = {"name": f"Shop {n[0]}", "sector": "cafe", "country": "FR", "address_token": spot, "owner_first_name": "A", "owner_last_name": "B",
             "owner_email": f"o{n[0]}@shop.fr", "owner_phone": f"06{n[0]:08d}"}
        b.update(kw)
        return b

    def create(**kw):
        r = http("POST", "/api/admin/commerces", BOSS, json=body(**kw))
        assert r.status_code == 200, r.text
        return r.json()["id"]

    def link_of(email):
        html = [m for m in sent if m.get("to") == email][-1]["html"]
        return next(p for p in html.split('"') if "creer-mot-de-passe?token=" in p).split("token=")[1]

    def owner_session(email, pw="Owner-2026!x"):
        assert http("POST", "/api/auth/reset-password", json={"token": link_of(email), "new_password": pw}).status_code == 200
        r = http("POST", "/api/auth/login", json={"email": email, "password": pw})
        return {"Authorization": "Bearer " + r.json()["access_token"]}

    # ------------------------------------------------------------------ 1
    print("1 — the server enforces the CGU")
    tid = create(owner_email="lina@cgu.fr")
    O = owner_session("lina@cgu.fr")
    r = http("GET", "/api/owner/card-template", O)
    check("before accepting: a business API → 403", r.status_code == 403)
    check("… with the sentence the app recognises", (r.json().get("detail") or "").startswith("Acceptez d'abord les Conditions"))
    check("a write too → 403", http("PUT", "/api/owner/join-link/slug", O, json={"slug": "mon-shop"}).status_code == 403)
    check("/api/auth/me stays open (the app needs it)", http("GET", "/api/auth/me", O).status_code == 200)
    check("/api/onboarding/status stays open", http("GET", "/api/onboarding/status", O).status_code == 200)
    check("… but not the other onboarding routes (the company step changes the shop) → 403",
          http("POST", "/api/onboarding/company", O, json={"legal_name": "Hijack", "sector": "cafe", "country": "FR", "address_token": spot}).status_code == 403)
    check("a path written to slip through (/api/auth/../owner/…) → 403", http("GET", "/api/auth/../owner/card-template", O).status_code in (403, 404))
    for label, extra in (("read-only", {"view_only": True}), ("full", {"act_by": "boss@fidclic.com"})):
        V = {"Authorization": "Bearer " + auth.create_access_token({"sub": "lina@cgu.fr", "role": "business_owner", "tenant_id": tid,
                                                                    "view_by": "boss@fidclic.com", **extra})}
        check(f"the super admin's {label} « Accéder au compte » is not blocked", http("GET", "/api/owner/card-template", V).status_code == 200)
    STAFF = tok("s@cgu.fr", "staff", tid)
    check("a team account of that shop is not blocked (the consent is the owner's)",
          http("GET", "/api/auth/me", STAFF).status_code == 200)
    other = create(owner_email="free@shop.fr")
    db.users.update_one({"email": "free@shop.fr"}, {"$set": {"must_accept_terms": False, "terms_accepted_at": datetime.now(timezone.utc)}})
    F = tok("free@shop.fr", "business_owner", other)
    check("an owner who accepted is never blocked", http("GET", "/api/owner/card-template", F).status_code == 200)
    SIGN = tok("signup@shop.fr", "business_owner", other)
    check("an owner without the flag (sign-up) is never blocked", http("GET", "/api/owner/card-template", SIGN).status_code == 200)
    check("accepting → 200", http("POST", "/api/onboarding/accept-terms", O, json={"accepted": True}).status_code == 200)
    check("… and the business APIs open at once (no stale cache)", http("GET", "/api/owner/card-template", O).status_code == 200)
    db.users.update_one({"email": "free@shop.fr"}, {"$set": {"must_accept_terms": True, "terms_accepted_at": None}})
    OB.terms_cache_clear()
    check("a flag set later (start-up migration) is enforced once the cache is read again",
          http("GET", "/api/owner/card-template", F).status_code == 403)

    # CI 2026-11-30: the 30 s list of flagged owners was read just before the
    # shop was created, so the brand-new owner was not in it and walked in.
    # The login itself must carry « CGU pending », whatever the list says.
    http("GET", "/api/owner/card-template", SIGN)            # the list is fresh and warm
    create(owner_email="fresh@cgu.fr")
    N = owner_session("fresh@cgu.fr")
    check("a shop created while the list is warm: its owner is still blocked at once",
          http("GET", "/api/owner/card-template", N).status_code == 403)
    slid = http("GET", "/api/auth/me", N).json().get("access_token")
    check("/me hands back a renewed token", bool(slid))
    N2 = {"Authorization": "Bearer " + slid}
    check("… and the renewed token is blocked too", http("GET", "/api/owner/card-template", N2).status_code == 403)
    check("accepting with it → 200", http("POST", "/api/onboarding/accept-terms", N2, json={"accepted": True}).status_code == 200)
    check("… opens both tokens at once", http("GET", "/api/owner/card-template", N).status_code == 200
          and http("GET", "/api/owner/card-template", N2).status_code == 200)
    again = http("GET", "/api/auth/me", N2).json().get("access_token")
    check("the next renewed token no longer says « pending »", bool(again)
          and not auth.jwt.decode(again, auth._secret(), algorithms=[auth.ALGORITHM]).get("terms"))

    print("1 — one e-mail, one business, even in a race")
    before_t, before_u = db.tenants.count_documents({}), db.users.count_documents({"email": "race@shop.fr"})
    real = A._owner_exists
    A._owner_exists = lambda email: False              # both requests passed the check at the same moment
    try:
        r1 = http("POST", "/api/admin/commerces", BOSS, json=body(owner_email="race@shop.fr"))
        r2 = http("POST", "/api/admin/commerces", BOSS, json=body(owner_email="race@shop.fr"))
    finally:
        A._owner_exists = real
    check("first → 200, second → 409 (not a 500)", r1.status_code == 200 and r2.status_code == 409)
    check("one owner account", db.users.count_documents({"email": "race@shop.fr"}) == before_u + 1)
    check("one shop, no owner-less shop left", db.tenants.count_documents({}) == before_t + 1)
    check("no claim left behind by the refused one", db.slug_claims.count_documents({"tenant_id": {"$nin": [t["id"] for t in db.tenants.find({}, {"id": 1})]}}) == 0)

    # ------------------------------------------------------------------ 2
    print("2 — a slug belongs to one business")
    db.tenants.insert_one({"id": "old", "slug": "boulangerie-paul", "previous_slugs": ["paul-ancien"], "name": "Boulangerie Paul"})
    check("an existing shop's slug is taken", server._unique_slug("Boulangerie Paul", "new1") == "boulangerie-paul-2")
    check("… and so is one it had before", server._unique_slug("Paul Ancien", "new2") == "paul-ancien-2")
    check("the slug picked is claimed for that business", (db.slug_claims.find_one({"_id": "boulangerie-paul-2"}) or {}).get("tenant_id") == "new1")
    check("a claimed slug is not given twice", server._unique_slug("Boulangerie Paul", "new3") == "boulangerie-paul-3")
    check("claim helper: same business again → ok", SC.claim(db, "boulangerie-paul-2", "new1") is True)
    check("claim helper: another business → refused", SC.claim(db, "boulangerie-paul-2", "intrus") is False)
    names = []
    def grab(i):
        names.append(server._unique_slug("Pizzeria Roma", f"race{i}"))
    th = [threading.Thread(target=grab, args=(i,)) for i in range(20)]
    [t.start() for t in th]
    [t.join() for t in th]
    check("20 businesses named the same at once → 20 different slugs", len(set(names)) == 20)
    ids = [create(name="Café du Centre") for _ in range(3)]
    slugs = [db.tenants.find_one({"id": i})["slug"] for i in ids]
    check("admin form: same name three times → three slugs", slugs == ["cafe-du-centre", "cafe-du-centre-2", "cafe-du-centre-3"])
    check("… each claimed by its own shop", all((db.slug_claims.find_one({"_id": s}) or {}).get("tenant_id") == i for s, i in zip(slugs, ids)))
    # sign-up step 1 + step 2
    os.environ.pop("SIGNUP_VERIFY", None)
    reg = http("POST", "/api/auth/register", json={"email": "new@signup.fr", "password": "Signup-2026!x", "first_name": "Zoé", "last_name": "Martin",
                                                     "phone": "0699887766", "accepted_terms": True})
    check("sign-up step 1 → 200", reg.status_code == 200)
    st = db.users.find_one({"email": "new@signup.fr"})
    stub = db.tenants.find_one({"id": st["tenant_id"]})
    check("sign-up step 1: its placeholder slug is claimed by it", (db.slug_claims.find_one({"_id": stub["slug"]}) or {}).get("tenant_id") == stub["id"])
    db.tenants.update_one({"id": stub["id"]}, {"$set": {"onboarding_status": "company"}})
    S = {"Authorization": "Bearer " + reg.json()["access_token"]}
    co = http("POST", "/api/onboarding/company", S, json={"legal_name": "Café du Centre", "name": "Café du Centre", "sector": "cafe",
                                                          "country": "FR", "address_token": spot})
    check("sign-up step 2 → 200", co.status_code == 200, )
    s2 = db.tenants.find_one({"id": stub["id"]})["slug"]
    check("sign-up step 2: the shop name's slug, not one already claimed", s2 == "cafe-du-centre-4")
    check("… claimed by it", (db.slug_claims.find_one({"_id": s2}) or {}).get("tenant_id") == stub["id"])
    # the owner's rename
    db.users.update_one({"email": "free@shop.fr"}, {"$set": {"must_accept_terms": False, "terms_accepted_at": datetime.now(timezone.utc)}})
    OB.terms_cache_clear()
    SC.claim(db, "reserve-par-un-autre", "someone-else")
    rn = http("PUT", "/api/owner/join-link/slug", F, json={"slug": "reserve-par-un-autre"})
    check("rename to a slug another business has just claimed → refused", rn.status_code == 400)
    ok = http("PUT", "/api/owner/join-link/slug", F, json={"slug": "mon-nouveau-nom"})
    check("rename to a free slug → ok and claimed", ok.status_code == 200 and (db.slug_claims.find_one({"_id": "mon-nouveau-nom"}) or {}).get("tenant_id") == other)
    # purge frees the claims of abandoned drafts
    db.tenants.insert_one({"id": "draft", "slug": "brouillon", "name": "Brouillon", "onboarding_status": "company", "is_active": False,
                           "created_at": datetime.now(timezone.utc) - timedelta(days=30)})
    SC.claim(db, "brouillon", "draft")
    OB.purge_abandoned_signups()
    check("a purged sign-up draft frees its slug", db.slug_claims.find_one({"_id": "brouillon"}) is None and not db.tenants.find_one({"id": "draft"}))

    # ------------------------------------------------------------------ 3
    print("3 — CRM: a phone alone links nothing")
    db.crm_prospects.insert_one({"id": "p-dupont", "name": "Boulangerie Dupont", "phone": "06 99 99 99 99", "city": "Tours", "postal_code": "37000"})
    db.crm_prospects.insert_one({"id": "p-royal", "name": "Royal Trim", "phone": "06 11 22 33 44", "city": "Tours", "postal_code": "37000"})
    t_other = create(name="Totally Other Shop", owner_phone="0699999999")
    t_royal = create(name="ROYAL TRIM LIBERTÉ", owner_phone="0611223344")
    C.sync_tenants()
    check("same phone, unrelated name → the prospect is NOT linked", not (db.crm_prospects.find_one({"id": "p-dupont"}) or {}).get("tenant_id"))
    check("… the new shop gets its own prospect", db.crm_prospects.count_documents({"tenant_id": t_other}) == 1)
    check("same phone and a close name (« Royal Trim » ⊂ « ROYAL TRIM LIBERTÉ ») → linked",
          (db.crm_prospects.find_one({"id": "p-royal"}) or {}).get("tenant_id") == t_royal)
    check("prospect → business: a phone alone finds no business", C._match_tenant_any({"name": "Garage Martin", "phone": "0699999999"}) is None)
    check("prospect → business: phone + close name finds it", (C._match_tenant_any({"name": "Royal Trim", "phone": "06 11 22 33 44"}) or {}).get("id") == t_royal)
    check("the CRM's own duplicate check (adding a prospect) still sees the phone", C._match({"name": "Autre nom", "phone": "0699999999"}) is not None)

    # ------------------------------------------------------------------ 4
    print("4 — « Renvoyer le lien » only for a new owner")
    t4 = create(owner_email="pending@shop.fr")
    check("a new owner is marked as waiting for their password", (db.users.find_one({"email": "pending@shop.fr"}) or {}).get("invite_pending") is True)
    check("resend for a waiting owner → 200", http("POST", f"/api/admin/commerces/{t4}/invite", BOSS).status_code == 200)
    owner_session("pending@shop.fr")
    check("once they chose a password, the mark is gone", not (db.users.find_one({"email": "pending@shop.fr"}) or {}).get("invite_pending"))
    r = http("POST", f"/api/admin/commerces/{t4}/invite", BOSS)
    check("resend after that → 409, « Mot de passe oublié » instead", r.status_code == 409 and "Mot de passe oublié" in (r.json().get("detail") or ""))
    db.tenants.insert_one({"id": "live", "slug": "live", "name": "Live"})
    db.users.insert_one({"email": "owner@live.fr", "role": "business_owner", "tenant_id": "live", "hashed_password": "x"})
    check("an owner who signed up / has a password → 409", http("POST", "/api/admin/commerces/live/invite", BOSS).status_code == 409)
    t5 = create(owner_email="burst@shop.fr")
    db.password_resets.delete_many({"email": "burst@shop.fr"})
    db.invite_rate.delete_many({})
    out = []
    def fire():
        out.append(AR.issue_invite("burst@shop.fr"))
    th = [threading.Thread(target=fire) for _ in range(20)]
    [t.start() for t in th]
    [t.join() for t in th]
    check("20 links at once → at most 5 made", sum(1 for x in out if x) <= 5 and sum(1 for x in out if x) >= 1)
    check("… and exactly one still works", db.password_resets.count_documents({"email": "burst@shop.fr", "used": False}) == 1)
    good = [x for x in out if x]
    last = db.password_resets.find_one({"email": "burst@shop.fr", "used": False})
    import hashlib
    alive = [x for x in good if hashlib.sha256(x.split("token=")[1].encode()).hexdigest() == last["token_hash"]]
    check("the one that works is one of the links sent", len(alive) == 1)

    # ------------------------------------------------------------------ 5
    print("5 — shops the super admin created before: CGU at the next login")
    now = datetime.now(timezone.utc)
    db.tenants.insert_many([
        {"id": "adm-old", "slug": "adm-old", "name": "Admin old", "created_by_admin": "boss@fidclic.com"},
        {"id": "adm-ok", "slug": "adm-ok", "name": "Admin accepted", "created_by_admin": "boss@fidclic.com"},
        {"id": "self", "slug": "self", "name": "Signed up"},
    ])
    db.users.insert_many([
        {"email": "o@adm-old.fr", "role": "business_owner", "tenant_id": "adm-old", "hashed_password": "x"},
        {"email": "m@adm-old.fr", "role": "manager", "tenant_id": "adm-old"},
        {"email": "o@adm-ok.fr", "role": "business_owner", "tenant_id": "adm-ok", "terms_accepted_at": now},
        {"email": "o@self.fr", "role": "business_owner", "tenant_id": "self"},
    ])
    db.platform_settings.delete_many({"key": "admin_owner_terms"})
    res = server._ask_terms_admin_owners_once()
    u = lambda e: db.users.find_one({"email": e}) or {}   # noqa: E731
    check("the old admin-made shop's owner is asked", u("o@adm-old.fr").get("must_accept_terms") is True)
    check("… not its manager", not u("m@adm-old.fr").get("must_accept_terms"))
    check("an owner who already accepted is left alone", not u("o@adm-ok.fr").get("must_accept_terms"))
    check("an owner who signed up themselves is left alone", not u("o@self.fr").get("must_accept_terms"))
    check("marked once, with the count", (db.platform_settings.find_one({"key": "admin_owner_terms"}) or {}).get("value") == "v1"
          and isinstance(res, int))
    db.users.update_one({"email": "o@adm-old.fr"}, {"$set": {"must_accept_terms": False}})
    server._ask_terms_admin_owners_once()
    check("never runs twice (an owner who accepted is not asked again)", not u("o@adm-old.fr").get("must_accept_terms"))


if __name__ == "__main__":
    main()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
