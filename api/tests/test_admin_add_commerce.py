"""
Super admin « Ajouter un commerce » makes the same business as the sign-up
link (user, 2026-11-30: « consistency rhe ekdm dono jagah se business jodne
mein »).

    POST /api/admin/commerces                    the shop + its owner, like sign-up
    GET  /api/admin/commerces/address-search     the sign-up's address search, for the team
    POST /api/admin/commerces/{tid}/invite       a new « Créer mon mot de passe » link
    POST /api/onboarding/accept-terms            the owner's CGU / DPA screen at first login
    GET  /api/auth/me → needs_terms

Same as sign-up: a sector of the list, the address from our signed address
search (pin on the map), the Pro AI trial, the sector's reward on the card,
the e-mail / phone / postal-code rules, the welcome e-mail and the team's
« Nouveau commerce » e-mail. Different on purpose: no password is ever shown —
the owner gets a « Créer mon mot de passe » link by e-mail — and the CGU /
DPA are accepted by the owner on the first login, never by the super admin.

Run: cd api && python3 tests/test_admin_add_commerce.py
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-admin-add")
os.environ.setdefault("DISABLE_SEED", "1")

passed = failed = 0


def check(label, cond):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def unit():
    from services import signup_emails as SE
    print("unit — welcome e-mail")
    t = {"id": "t", "slug": "cafe-milano", "name": "Café Milano", "trial_ends_at": datetime(2026, 12, 30, tzinfo=timezone.utc)}
    u = {"email": "o@milano.fr", "first_name": "Lina"}
    plain = SE.welcome_html(t, u)
    check("sign-up welcome unchanged: « Accéder à mon espace », no password link",
          "Accéder à mon espace" in plain and "Créer mon mot de passe" not in plain)
    link = "https://app.fidclic.com/creer-mot-de-passe?token=abc"
    inv = SE.welcome_html(t, u, set_password_link=link)
    check("admin-made welcome: « Créer mon mot de passe » with the link", "Créer mon mot de passe" in inv and link in inv)
    check("admin-made welcome: no « Accéder à mon espace » button before a password exists", "Accéder à mon espace" not in inv)
    check("admin-made welcome: says how long the link works", "7 jours" in inv)
    check("admin-made welcome: the Pro AI trial line is the same", "30 jours de Pro AI" in inv)
    check("a name with HTML is escaped", "<script>" not in SE.welcome_html(t, {**u, "first_name": "<script>x</script>"}, set_password_link=link))
    adm = SE.admin_html({**t, "created_by_admin": "boss@fidclic.com"}, u, None)
    check("team e-mail says who created it", "Créé par le super admin" in adm and "boss@fidclic.com" in adm)


def http_suite():
    import auth
    import server
    import httpx
    from models import TRIAL_PLAN
    from services import addresses, email_check, mailer, sector_rewards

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
        db.users.update_one({"email": email}, {"$set": {"email": email, "role": role, "tenant_id": tenant, "active": True, **extra}},
                            upsert=True)
        claims = {"sub": email, "role": role, **({"tenant_id": tenant} if tenant else {})}
        return {"Authorization": "Bearer " + auth.create_access_token(claims)}

    BOSS = tok("boss@fidclic.com", "super_admin")
    db.platform_roles.insert_one({"id": "lecteur", "perms": {"commerces": {"view": True, "edit": False}}})
    db.platform_roles.insert_one({"id": "editeur", "perms": {"commerces": {"view": True, "edit": True}}})
    READER = tok("r@fidclic.com", "fidclic_team", platform_role="lecteur")
    EDITOR = tok("e@fidclic.com", "fidclic_team", platform_role="editeur")
    db.tenants.insert_one({"id": "other", "slug": "other", "name": "Other", "is_active": True})
    OTHER_OWNER = tok("o@other.fr", "business_owner", "other")

    def place(**kw):
        p = {"kind": "address", "country": "FR", "street": "12 Rue Nationale", "postcode": "37000", "city": "Tours",
             "lat": 47.3941, "lng": 0.6848}
        p.update(kw)
        return addresses.sign(p)

    def body(**kw):
        b = {"name": "Café Milano", "sector": "cafe", "activity": "Torréfacteur", "country": "FR", "address_token": place(),
             "phone": "02 47 00 00 00", "owner_first_name": "Lina", "owner_last_name": "Rossi",
             "owner_email": "lina@milano.fr", "owner_phone": "06 12 34 56 78"}
        b.update(kw)
        return b

    URL = "/api/admin/commerces"

    print("http — who may create")
    check("no login → 401", http("POST", URL, json=body()).status_code == 401)
    check("a business owner → 403", http("POST", URL, OTHER_OWNER, json=body()).status_code == 403)
    check("team member with Voir only → 403", http("POST", URL, READER, json=body()).status_code == 403)
    check("nothing was created by the refused calls", db.users.find_one({"email": "lina@milano.fr"}) is None)

    print("http — the sign-up's rules")
    def refused(label, b, code=400, needle=None):
        r = http("POST", URL, BOSS, json=b)
        ok = r.status_code == code and (needle is None or needle in (r.json().get("detail") or ""))
        check(f"{label} → {code}" + (f" « {needle} »" if needle else ""), ok)
        if not ok:
            print("      got", r.status_code, r.text[:200])
    refused("no name", body(name="  "))
    refused("one-letter name", body(name="A"))
    refused("no sector", body(sector=""), needle="Secteur")
    refused("a typed sector, not one of the list", body(sector="Cafe"), needle="Secteur")
    refused("no address picked", body(address_token=None), needle="adresse")
    refused("a forged address token", body(address_token=place()[:-3] + "AAA"), needle="adresse")
    refused("the address of another country", body(country="BE"), needle="pays")
    refused("a city only, no street", body(address_token=place(kind="city", street="", postcode="37000"), address=""), needle="rue")
    refused("a city with no postcode and a wrong one typed",
            body(address_token=place(kind="city", street="", postcode=""), address="3 rue de la Paix", postal_code="999"),
            needle="Code postal")
    refused("no owner first name", body(owner_first_name=""), needle="Prénom")
    refused("no owner last name", body(owner_last_name=" "), needle="Prénom")
    refused("an e-mail typo", body(owner_email="lina@gmial.com"), needle="Vouliez-vous dire")
    refused("a throwaway e-mail", body(owner_email="lina@yopmail.com"), needle="jetables")
    refused("a malformed e-mail", body(owner_email="lina@"), needle="invalide")
    refused("no owner phone", body(owner_phone=""), needle="téléphone")
    refused("a phone with letters", body(owner_phone="06 12 AB 56 78"))
    refused("a shop phone with letters", body(phone="02*47"))
    check("nothing was created by the refused calls", db.users.find_one({"email": "lina@milano.fr"}) is None
          and db.tenants.count_documents({"name": "Café Milano"}) == 0)

    print("http — created like a sign-up")
    before = datetime.now(timezone.utc)
    r = http("POST", URL, BOSS, json=body(owner_email="  Lina@Milano.FR "))
    check("created → 200", r.status_code == 200)
    out = r.json()
    tid = out.get("id")
    check("no password in the answer", "password" not in str(out).lower())
    check("the answer says the link was e-mailed", out.get("owner", {}).get("email") == "lina@milano.fr" and out.get("invite", {}).get("sent") is True)
    t = db.tenants.find_one({"id": tid}) or {}
    check("Pro AI trial (the sign-up's trial plan)", t.get("plan") == TRIAL_PLAN == "vip")
    ends = t.get("trial_ends_at")
    ends = ends.replace(tzinfo=timezone.utc) if ends and ends.tzinfo is None else ends
    check("trialing, 30 days from now", t.get("subscription_status") == "trialing" and t.get("trial_duration_days") == 30
          and ends and timedelta(days=29, hours=23) < ends - before < timedelta(days=30, minutes=5))
    check("live at once: onboarding done, active", t.get("onboarding_status") == "done" and t.get("is_active") is True)
    check("sector from the list + activity", t.get("sector") == "cafe" and t.get("activity") == "Torréfacteur")
    check("raison sociale = the name when none is given", t.get("legal_name") == "Café Milano" and t.get("name") == "Café Milano")
    check("verified address, like step 2", t.get("address") == "12 Rue Nationale, 37000 Tours" and t.get("postal_code") == "37000"
          and t.get("city") == "Tours" and t.get("country") == "FR" and t.get("address_verified") == "address")
    check("pin on the map from the address", t.get("lat") == 47.3941 and t.get("lng") == 0.6848 and t.get("pin_source") == "adresse")
    check("shop phone with the phone rule", t.get("phone") == "0247000000")
    check("slug from the name", t.get("slug") == "cafe-milano")
    check("the Tenant model's defaults are there (same shape as a sign-up)", t.get("geo_cooldown_days") == 1 and "geo_enabled" in t)
    check("who created it is kept", t.get("created_by_admin") == "boss@fidclic.com")
    tpl = db.card_templates.find_one({"tenant_id": tid}) or {}
    check("the card starts with the sector's reward", tpl.get("reward_description") == sector_rewards.default_reward("cafe"))
    u = db.users.find_one({"email": "lina@milano.fr"}) or {}
    check("owner account: business_owner of this shop", u.get("role") == "business_owner" and u.get("tenant_id") == tid)
    check("owner names + phone with the rule", u.get("first_name") == "Lina" and u.get("last_name") == "Rossi" and u.get("phone") == "0612345678")
    check("CGU not accepted for them: they will be asked", u.get("must_accept_terms") is True and not u.get("terms_accepted_at"))
    lr = http("POST", "/api/auth/login", json={"email": "lina@milano.fr", "password": "Password123!"})
    check("no usable password before the link is used", lr.status_code in (400, 401))
    audit = db.audit_logs.find_one({"action": "admin.commerce_create", "target": tid}) or db.audit_log.find_one({"action": "admin.commerce_create"})
    check("audit row", audit is not None)

    print("http — the e-mails")
    welcome = [m for m in sent if m.get("to") == "lina@milano.fr"]
    team = [m for m in sent if m.get("to") != "lina@milano.fr"]
    check("one welcome e-mail to the owner", len(welcome) == 1)
    html = welcome[0]["html"] if welcome else ""
    check("it carries « Créer mon mot de passe »", "Créer mon mot de passe" in html)
    link = next((p for p in html.split('"') if "/creer-mot-de-passe?token=" in p), "")
    token = parse_qs(urlsplit(link).query).get("token", [""])[0]
    check("with a link to /creer-mot-de-passe and a token", bool(token))
    check("the team gets « Nouveau commerce » with who created it", any("Nouveau commerce" in m.get("subject", "") and "Créé par le super admin" in m.get("html", "") for m in team))
    row = db.password_resets.find_one({"email": "lina@milano.fr", "used": False}) or {}
    check("only the token's hash is stored", row.get("token_hash") and token not in str(row))
    exp = datetime.fromisoformat(row.get("expires_at"))
    check("the link works 7 days", timedelta(days=6, hours=23) < exp - datetime.now(timezone.utc) <= timedelta(days=7))
    check("kind = invite", row.get("kind") == "invite")

    print("http — address search for the team")
    addresses.search = lambda q, c, k="address", limit=6: [{"label": f"{q} ({c}/{k})", "address_token": "x"}]
    s = http("GET", f"{URL}/address-search?q=12 rue nationale&country=FR", BOSS)
    check("super admin → suggestions", s.status_code == 200 and s.json()["results"][0]["label"].startswith("12 rue nationale (FR/address)"))
    check("team member with Commerces Modifier → ok", http("GET", f"{URL}/address-search?q=12 rue&country=FR", EDITOR).status_code == 200)
    check("business owner → 403", http("GET", f"{URL}/address-search?q=12 rue&country=FR", OTHER_OWNER).status_code == 403)
    check("no login → 401", http("GET", f"{URL}/address-search?q=12 rue&country=FR").status_code == 401)
    def boom(*a, **k):
        raise RuntimeError("geocoder down")
    addresses.search = boom
    check("geocoder down → 503 with a message", http("GET", f"{URL}/address-search?q=12 rue&country=FR", BOSS).status_code == 503)

    print("http — the same e-mail twice")
    r2 = http("POST", URL, BOSS, json=body(name="Café Bis"))
    check("an account with this e-mail exists → 409", r2.status_code == 409)
    check("no second shop", db.tenants.count_documents({"name": "Café Bis"}) == 0)
    r3 = http("POST", URL, BOSS, json=body(owner_email="paul@milano.fr", owner_phone="0611111111"))
    t3 = db.tenants.find_one({"id": r3.json().get("id")}) or {}
    check("same shop name again → its own slug", r3.status_code == 200 and t3.get("slug") == "cafe-milano-2")
    check("a team member with Commerces Modifier can create too",
          http("POST", URL, EDITOR, json=body(name="Chez Eve", owner_email="eve@chez.fr", owner_phone="0622222222")).status_code == 200)

    print("http — first login: the password link, then the CGU screen")
    weak = http("POST", "/api/auth/reset-password", json={"token": token, "new_password": "abc"})
    check("the password policy applies", weak.status_code in (400, 422))
    ok = http("POST", "/api/auth/reset-password", json={"token": token, "new_password": "Milano-2026!x"})
    check("the owner chooses a password with the link", ok.status_code == 200)
    again = http("POST", "/api/auth/reset-password", json={"token": token, "new_password": "Milano-2026!y"})
    check("the link works once", again.status_code == 410)
    lr = http("POST", "/api/auth/login", json={"email": "lina@milano.fr", "password": "Milano-2026!x"})
    check("login with the chosen password", lr.status_code == 200)
    OWNER = {"Authorization": "Bearer " + lr.json().get("access_token", "")}
    me = http("GET", "/api/auth/me", OWNER).json()
    check("/me says the CGU screen comes first", me.get("needs_terms") is True)
    st = http("GET", "/api/onboarding/status", OWNER).json()
    check("onboarding status agrees", st.get("terms_accepted") is False)
    check("unchecked box → 400", http("POST", "/api/onboarding/accept-terms", OWNER, json={"accepted": False}).status_code == 400)
    check("no body → 400", http("POST", "/api/onboarding/accept-terms", OWNER, json={}).status_code == 400)
    base = {"sub": "lina@milano.fr", "role": "business_owner", "tenant_id": tid, "view_by": "boss@fidclic.com"}
    for label, extra in (("read-only « view as »", {"view_only": True}), ("full « view as » (100 % edits)", {"act_by": "boss@fidclic.com"})):
        VIEW = {"Authorization": "Bearer " + auth.create_access_token({**base, **extra})}
        check(f"the super admin's {label} cannot accept for the owner",
              http("POST", "/api/onboarding/accept-terms", VIEW, json={"accepted": True}).status_code == 403)
        check(f"… and its /me never shows the CGU screen", http("GET", "/api/auth/me", VIEW).json().get("needs_terms") is False)
    check("still not accepted", not (db.users.find_one({"email": "lina@milano.fr"}) or {}).get("terms_accepted_at"))
    acc = http("POST", "/api/onboarding/accept-terms", OWNER, json={"accepted": True})
    check("the owner accepts → 200", acc.status_code == 200)
    u = db.users.find_one({"email": "lina@milano.fr"}) or {}
    check("proof kept: date + version, flag gone", u.get("terms_accepted_at") and u.get("terms_version") == server.TERMS_VERSION
          and not u.get("must_accept_terms"))
    check("/me: no CGU screen any more", http("GET", "/api/auth/me", OWNER).json().get("needs_terms") is False)
    first = u.get("terms_accepted_at")
    http("POST", "/api/onboarding/accept-terms", OWNER, json={"accepted": True})
    check("accepting again keeps the first date", (db.users.find_one({"email": "lina@milano.fr"}) or {}).get("terms_accepted_at") == first)
    check("an audit row for the consent", db.audit_logs.find_one({"action": "onboarding.terms_accepted"}) is not None
          or db.audit_log.find_one({"action": "onboarding.terms_accepted"}) is not None)
    STAFF = tok("s@milano.fr", "staff", tid)
    check("a staff account cannot accept the business's CGU", http("POST", "/api/onboarding/accept-terms", STAFF, json={"accepted": True}).status_code == 403)
    SIGNUP = tok("old@shop.fr", "business_owner", "other")
    check("an owner from the sign-up link (no flag) never gets the screen", http("GET", "/api/auth/me", SIGNUP).json().get("needs_terms") is False)

    print("http — a new link when the first one is lost")
    INV = f"{URL}/{tid}/invite"
    check("the owner who chose a password gets no « Créez votre mot de passe » → 409", http("POST", INV, BOSS).status_code == 409)
    rl = http("POST", URL, BOSS, json=body(name="Relance Shop", owner_email="lina@relance.fr", owner_phone="0644444444"))
    tid = rl.json()["id"]
    INV = f"{URL}/{tid}/invite"
    sent.clear()
    check("business owner → 403", http("POST", INV, OWNER).status_code == 403)
    check("Voir only → 403", http("POST", INV, READER).status_code == 403)
    check("unknown shop → 404", http("POST", f"{URL}/nope/invite", BOSS).status_code == 404)
    old = 0
    ri = http("POST", INV, BOSS)
    check("super admin → 200, e-mailed", ri.status_code == 200 and ri.json().get("sent") is True and ri.json().get("email") == "lina@relance.fr")
    check("no token in the answer", "token" not in str(ri.json()).lower())
    check("one e-mail with the new link", len(sent) == 1 and "Créer mon mot de passe" in sent[0]["html"] and sent[0]["to"] == "lina@relance.fr")
    check("only the newest link is alive", db.password_resets.count_documents({"email": "lina@relance.fr", "used": False}) == 1 and old == 0)
    for _ in range(4):
        http("POST", INV, BOSS)
    check("6th link in the hour → 429", http("POST", INV, BOSS).status_code == 429)
    db.tenants.insert_one({"id": "noowner", "slug": "no", "name": "No owner", "is_active": True})
    check("a shop without owner account → 404 with a message", http("POST", f"{URL}/noowner/invite", BOSS).status_code == 404)

    print("http — the mailer is down")
    mailer.send = lambda **kw: {"sent": False, "reason": "mailer_disabled"}
    r4 = http("POST", URL, BOSS, json=body(name="Sans mail", owner_email="nomail@shop.fr", owner_phone="0633333333"))
    check("the shop is still created", r4.status_code == 200 and db.tenants.find_one({"id": r4.json().get("id")}))
    check("the answer says the e-mail did not leave (the page offers « Renvoyer le lien »)", r4.json().get("invite", {}).get("sent") is False)
    check("still no password in the answer", "password" not in str(r4.json()).lower())


if __name__ == "__main__":
    unit()
    http_suite()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
