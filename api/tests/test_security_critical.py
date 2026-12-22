"""
The four « very serious » holes of the 2026-12-21 audit, closed:
  1. no free plan: /api/owner/upgrade-plan switches the plan only off Vercel
     (local testing); on Vercel the plan changes through payment only;
  2. PUT /api/owner/tenant saves the shop's contact details only — never its
     plan, link name, stores, status or anything else — and wipes nothing;
     so a shop cannot take another shop's old QR link;
  3. a stored picture is served with headers that stop any script inside it
     (an SVG « logo » carrying code), on /api/media and /api/catalogue-image;
  4. the public signup info (/api/join/{slug}) gives what the signup page
     shows, never the shop's payment, PIN, SIRET or team fields.

Run: cd api && /usr/local/bin/python3 tests/test_security_critical.py
"""
import asyncio
import base64
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-security-critical")
os.environ.setdefault("DISABLE_SEED", "1")
os.environ.pop("VERCEL", None)
passed = failed = 0


def check(label, cond):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


SECRET_FIELDS = ("stripe_customer_id", "stripe_subscription_id", "payment_method_cache", "caisse_pin", "siret",
                 "siren", "suspended_by", "deletion_requested_by", "resiliated_by", "limits_pin", "ai_budget_eur",
                 "services_off", "previous_slugs", "branches", "plan", "subscription_status")


def main():
    import server
    import auth
    import httpx
    from models import UserInDB
    from services import media as M

    db = server.db

    def http(method, url, token=None, **kw):
        h = kw.pop("headers", None) or {}
        if token:
            h["Authorization"] = "Bearer " + token

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=h, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    db.tenants.insert_many([
        {"id": "ta", "slug": "shop-a", "name": "Shop A", "plan": "gold", "subscription_status": "trialing",
         "is_active": True, "address": "1 rue A", "phone": "0247000000", "website": "https://a.example",
         "geo_enabled": True, "geo_radius_meters": 150,
         "stripe_customer_id": "cus_A", "stripe_subscription_id": "sub_A",
         "payment_method_cache": {"brand": "visa", "last4": "4242", "exp": "12/29"},
         "caisse_pin": {"hash": "PINHASH", "on": True}, "siret": "12345678900011", "siren": "123456789",
         "suspended_by": "team@fidclic.test", "limits_pin": {"plan": "silver", "features": {}}, "ai_budget_eur": 10,
         "services_off": {"sms": True}, "facturation_enabled": False, "onboarding_status": "done"},
        {"id": "tb", "slug": "shop-b", "name": "Shop B", "plan": "silver", "subscription_status": "active",
         "is_active": True, "previous_slugs": ["shop-b-old"]},
    ])
    PW = "Secu-Test-2026!x"
    db.users.insert_many([
        UserInDB(email="owner.a@example.test", role="business_owner", tenant_id="ta",
                 hashed_password=auth.hash_password(PW)).model_dump(),
        UserInDB(email="owner.b@example.test", role="business_owner", tenant_id="tb",
                 hashed_password=auth.hash_password(PW)).model_dump(),
    ])

    def login(email):
        r = http("POST", "/api/auth/login", json={"email": email, "password": PW})
        return r.json().get("access_token") if r.status_code == 200 else None

    a, b = login("owner.a@example.test"), login("owner.b@example.test")
    check("both test owners log in", a and b)

    def tenant(tid):
        return db.tenants.find_one({"id": tid}, {"_id": 0})

    # ── 1. no free plan ──────────────────────────────────────────────────
    print("1. plan switch")
    check("unit: the free switch is allowed off Vercel", server._free_plan_switch_ok({}) is True)
    check("unit: … refused on Vercel", server._free_plan_switch_ok({"VERCEL": "1"}) is False)
    check("unit: … refused on a Vercel preview too", server._free_plan_switch_ok({"VERCEL": "1", "VERCEL_ENV": "preview"}) is False)
    check("unit: an empty VERCEL value counts as off Vercel", server._free_plan_switch_ok({"VERCEL": ""}) is True)

    os.environ["VERCEL"] = "1"
    try:
        r = http("POST", "/api/owner/upgrade-plan", a, json={"plan": "vip"})
    finally:
        os.environ.pop("VERCEL", None)
    t = tenant("ta")
    check("on Vercel: the free switch answers 403", r.status_code == 403)
    check("on Vercel: the refusal sends the owner to payment, in French", "paiement" in str(r.json().get("detail", "")))
    check("on Vercel: the plan stays gold", t["plan"] == "gold")
    check("on Vercel: the status stays trialing (not « active »)", t["subscription_status"] == "trialing")
    check("on Vercel: nothing was logged as an activated plan",
          not db.audit_logs.find_one({"action": "billing.plan_activated", "tenant_id": "ta"}))

    r = http("POST", "/api/owner/upgrade-plan", b, json={"plan": "nope"})
    check("locally: an unknown plan name falls back to silver, never higher",
          r.status_code == 200 and tenant("tb")["plan"] == "silver")
    r = http("POST", "/api/owner/upgrade-plan", json={"plan": "vip"})
    check("without a login: refused", r.status_code in (401, 403))
    r = http("POST", "/api/owner/upgrade-plan", b, json={"plan": "vip"})
    check("locally (tests, e2e): the switch still works for the owner's own shop",
          r.status_code == 200 and tenant("tb")["plan"] == "vip" and tenant("ta")["plan"] == "gold")
    db.tenants.update_one({"id": "tb"}, {"$set": {"plan": "silver"}})

    # ── 2. PUT /api/owner/tenant: contact details only ──────────────────
    print("2. shop settings save")
    r = http("PUT", "/api/owner/tenant", a, json={"name": "Shop A Tours", "address": "2 rue A", "phone": "0247111111",
                                                 "website": "https://a2.example"})
    t = tenant("ta")
    check("what the Settings page sends (no id) is saved (200)", r.status_code == 200)
    check("… name, address, phone, website saved",
          (t["name"], t["address"], t["phone"], t["website"]) == ("Shop A Tours", "2 rue A", "0247111111", "https://a2.example"))
    check("… nothing else wiped (geo, Stripe, trial, PIN kept)",
          t["geo_enabled"] is True and t["geo_radius_meters"] == 150 and t["stripe_customer_id"] == "cus_A"
          and t["subscription_status"] == "trialing" and t["caisse_pin"]["hash"] == "PINHASH")
    check("… the answer carries no secret field", not any(k in r.json() for k in ("stripe_customer_id", "caisse_pin", "payment_method_cache")))

    before = tenant("ta")
    attack = {"id": "ta", "name": "Shop A Tours", "slug": "shop-b-old", "plan": "franchise", "subscription_status": "active",
              "is_active": True, "branches": [{"id": "x", "name": "Fake"}], "facturation_enabled": True,
              "dgfip_activated": True, "onboarding_status": "company", "parent_tenant_id": "tb",
              "previous_slugs": ["shop-b"], "trial_ends_at": "2099-01-01", "stripe_customer_id": "cus_EVIL"}
    r = http("PUT", "/api/owner/tenant", a, json=attack)
    t = tenant("ta")
    check("a body full of plan/slug/status fields is not an error (they are ignored)", r.status_code == 200)
    for k in ("slug", "plan", "subscription_status", "branches", "facturation_enabled", "onboarding_status",
              "previous_slugs", "stripe_customer_id"):
        check(f"… {k} unchanged", t.get(k) == before.get(k))
    for k in ("dgfip_activated", "parent_tenant_id", "trial_ends_at"):
        check(f"… {k} not added", k not in t)
    j = http("GET", "/api/join/shop-b-old")
    check("shop B's old QR link still opens shop B", j.status_code == 200 and j.json().get("slug") == "shop-b")
    check("shop B's current link still opens shop B", http("GET", "/api/join/shop-b").json().get("slug") == "shop-b")

    r = http("PUT", "/api/owner/tenant", a, json={"id": "tb", "name": "Taken"})
    check("another shop's id in the body: 403", r.status_code == 403)
    check("… shop B untouched", tenant("tb")["name"] == "Shop B")
    r = http("PUT", "/api/owner/tenant", a, json={"name": "   "})
    check("a blank name: 400, name kept", r.status_code == 400 and tenant("ta")["name"] == "Shop A Tours")
    r = http("PUT", "/api/owner/tenant", a, json={"name": "x" * 121})
    check("a name over 120 characters: 400", r.status_code == 400)
    r = http("PUT", "/api/owner/tenant", a, json={"name": ["Shop"]})
    check("a name that is not text: 400", r.status_code == 400)
    r = http("PUT", "/api/owner/tenant", a, json={"website": "", "phone": ""})
    t = tenant("ta")
    check("website and phone can be emptied, the name stays", r.status_code == 200 and t["website"] == "" and t["phone"] == ""
          and t["name"] == "Shop A Tours")
    r = http("PUT", "/api/owner/tenant", a, json={"address": "  3 rue A  "})
    check("spaces around a value are trimmed", tenant("ta")["address"] == "3 rue A")
    r = http("PUT", "/api/owner/tenant", a, json={"address": "y" * 301})
    check("an address over 300 characters: 400", r.status_code == 400)
    r = http("PUT", "/api/owner/tenant", a, json={})
    check("an empty body changes nothing (200)", r.status_code == 200 and tenant("ta")["address"] == "3 rue A")
    r = http("PUT", "/api/owner/tenant", json={"name": "Anon"})
    check("without a login: refused", r.status_code in (401, 403) and tenant("ta")["name"] == "Shop A Tours")

    # ── 3. pictures cannot run code ─────────────────────────────────────
    print("3. stored pictures")
    svg = ("<svg xmlns='http://www.w3.org/2000/svg' onload=\"alert(1)\"><!--" + "p" * 1200 + "--></svg>").encode()
    link = M.put("data:image/svg+xml;base64," + base64.b64encode(svg).decode())
    check("an SVG upload is stored as a link", link.startswith("/api/media/"))
    r = http("GET", link + "?raw=1")
    csp = r.headers.get("content-security-policy", "")
    check("the SVG is served with nosniff", r.headers.get("x-content-type-options") == "nosniff")
    check("… and a policy that forbids scripts (sandbox + default-src 'none')", "sandbox" in csp and "default-src 'none'" in csp)
    png = M.put("data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + os.urandom(2000)).decode())
    r = http("GET", png + "?raw=1")
    check("a normal picture still comes back (200) with the same safety headers",
          r.status_code == 200 and r.headers.get("x-content-type-options") == "nosniff"
          and "sandbox" in r.headers.get("content-security-policy", ""))
    check("… and keeps its year-long cache", "max-age=31536000" in r.headers.get("cache-control", ""))
    check("an unknown picture: 404", http("GET", "/api/media/" + "0" * 32 + "?raw=1").status_code == 404)
    db.catalogue_images.insert_one({"id": "img1", "mime": "image/svg+xml", "data": svg})
    r = http("GET", "/api/catalogue-image/img1")
    check("a catalogue picture has the same safety headers",
          r.status_code == 200 and r.headers.get("x-content-type-options") == "nosniff"
          and "sandbox" in r.headers.get("content-security-policy", ""))

    # ── 4. the public signup info ───────────────────────────────────────
    print("4. public signup info")
    r = http("GET", "/api/join/shop-a")
    d = r.json()
    check("the signup info answers (200)", r.status_code == 200)
    check("it has what the signup page reads: name, slug, signups_closed, privacy_public",
          d.get("name") == "Shop A Tours" and d.get("slug") == "shop-a" and d.get("signups_closed") is False
          and isinstance(d.get("privacy_public"), dict))
    leaked = [k for k in SECRET_FIELDS if k in d]
    check(f"no private field is in it (found: {leaked})", not leaked)
    check("not even inside the text of the answer", not any(s in r.text for s in ("cus_A", "4242", "PINHASH", "12345678900011", "team@fidclic.test")))
    check("only a short list of fields is public", set(d) <= {"id", "slug", "name", "signups_closed", "privacy_public"})
    check("an unknown link: 404", http("GET", "/api/join/nobody-here").status_code == 404)
    check("the direct call used by older code keeps the slug", server.get_join_info("shop-b-old")["slug"] == "shop-b")

    print(f"\n{passed} passed, {failed} failed")
    return failed == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
