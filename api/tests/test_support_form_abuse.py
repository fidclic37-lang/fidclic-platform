"""
The old public contact form, POST /api/support/contact (user, 2026-12-26):
  • 5 messages per hour per internet address, then 429;
  • no sign-in → no shop: an e-mail or a slug typed in the form never puts the
    message in that shop's « Mes demandes »; the team sees « non vérifié »;
  • signed in → the shop and the e-mail are the account's, whatever is typed.
« Mes demandes » itself (signed in) is not limited by this.

Run: cd api && /usr/local/bin/python3 tests/test_support_form_abuse.py
"""
import asyncio
import datetime as dt
import os
import sys

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_SEED"] = "1"

with mongomock.patch(servers=(("localhost", 27017),)):
    import server
    import auth
    import httpx
    from features import login_guard as LG
    from features import support_center as SC
    from services import mailer

    db = server.db
    passed = failed = 0

    def check(label, cond, info=""):
        global passed, failed
        passed += bool(cond); failed += (not cond)
        print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond else f"  → {info}"))

    def http(method, url, token=None, ip="203.0.113.1", **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                h = {"X-Forwarded-For": ip, **({"Authorization": "Bearer " + token} if token else {})}
                return await ac.request(method, url, headers=h, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    tok = lambda email, role, tid=None: auth.create_access_token({"sub": email, "role": role, **({"tenant_id": tid} if tid else {})})   # noqa: E731
    inbox = []
    for ch in ("_support_send_smtp", "_support_send_resend", "_support_send_formsubmit"):      # no real email from a test
        setattr(server, ch, lambda subject, message, ticket: (inbox.append((subject, ticket)), (True, None))[1])
    mailer.send = lambda *a, **k: {"sent": True}
    now = dt.datetime.now(dt.timezone.utc)
    db.tenants.insert_many([{"id": x, "slug": x, "name": n, "plan": "vip", "subscription_status": "active", "created_at": now}
                            for x, n in (("cb", "Le Comptoir"), ("ac", "L'Atelier"))])
    db.users.insert_many([
        {"email": "boss@fidclic.com", "role": "super_admin", "first_name": "Meriem"},
        {"email": "owner@cb.fr", "role": "business_owner", "tenant_id": "cb", "first_name": "Karim"},
        {"email": "owner@ac.fr", "role": "business_owner", "tenant_id": "ac"},
        {"email": "off@cb.fr", "role": "manager", "tenant_id": "cb", "active": False},
        {"email": "staff@cb.fr", "role": "staff", "tenant_id": "cb"},
    ])
    BOSS, CB, OFF, STAFF = (tok("boss@fidclic.com", "super_admin"), tok("owner@cb.fr", "business_owner", "cb"),
                            tok("off@cb.fr", "manager", "cb"), tok("staff@cb.fr", "staff", "cb"))
    URL = "/api/support/contact"
    form = lambda **k: {"subject": "Question", "message": "Bonjour", **k}      # noqa: E731
    ticket = lambda r: db.support_tickets.find_one({"id": r.json()["ticket_id"]})   # noqa: E731
    mine = lambda t: http("GET", "/api/owner/support/tickets", t).json()["rows"]    # noqa: E731

    print("\nLe compteur (unité)")
    check("the limit is 5", LG.CONTACTS_PER_HOUR == 5)
    got = []
    for _ in range(7):
        try:
            LG.claim_contact("198.51.100.1"); got.append(1)
        except Exception as e:                       # noqa: BLE001
            got.append(e.status_code)
    check("5 pass, then 429", got == [1] * 5 + [429] * 2, got)
    LG.claim_contact("198.51.100.2")
    check("another address is not touched", True)
    db.contact_guard.update_one({"ip": "198.51.100.1"}, {"$set": {"until": now - dt.timedelta(seconds=1)}})
    try:
        LG.claim_contact("198.51.100.1"); ok = True
    except Exception:                                # noqa: BLE001
        ok = False
    check("an hour later the count starts again at 1", ok and db.contact_guard.find_one({"ip": "198.51.100.1"})["n"] == 1)
    check("one row per address", db.contact_guard.count_documents({"ip": "198.51.100.1"}) == 1)
    check("IPv6: one home (/64) is one address, whatever its last half",
          LG.net_key("2001:db8:1:2::1") == LG.net_key("2001:db8:1:2:ffff:1:2:3") != LG.net_key("2001:db8:1:3::1"))
    check("IPv4 kept as it is, an IPv4 written as IPv6 is the same one, no address is a bucket of its own",
          LG.net_key("1.2.3.4") == LG.net_key("::ffff:1.2.3.4") == "1.2.3.4" and LG.net_key("") == LG.net_key(None) != "")
    check("a made-up address is cut short", len(LG.net_key("x" * 5000)) <= 64)

    print("\nSans connexion : jamais au nom d'un commerce")
    inbox.clear()
    r = http("POST", URL, json=form(from_email="owner@cb.fr", from_name="Le Comptoir", tenant_slug="cb"))
    t = ticket(r)
    check("the message is kept", r.status_code == 200 and t["subject"] == "Question", r.text)
    check("…with no shop, though the e-mail and the slug are a shop's", t["tenant_id"] is None and not t.get("tenant_name"), t)
    check("…and is marked not verified", t.get("verified") is False)
    check("the shop does not find it in « Mes demandes »", mine(CB) == [])
    check("…nor by its id", http("GET", f"/api/owner/support/tickets/{t['id']}", CB).status_code == 404)
    row = next(x for x in http("GET", "/api/admin/support/tickets", BOSS).json()["rows"] if x["id"] == t["id"])
    check("the team's list says not verified, and links no shop", row["unverified"] is True and not row["commerce"]["id"], row)
    one = http("GET", f"/api/admin/support/tickets/{t['id']}", BOSS).json()
    check("…the open ticket too", one["ticket"]["unverified"] is True)
    al = db.support_alerts.find_one({"ticket_id": t["id"]})
    check("the team's bell says « non vérifié »", "non vérifié" in al["text"], al)
    import time
    for _ in range(40):
        if inbox: break
        time.sleep(.05)
    check("the support mailbox too, in the subject", inbox and "non vérifié" in inbox[0][0], inbox[:1])
    check("not a priority ticket (Pro AI shops' right)", t["priority"] == "normale")

    print("\nConnecté : le commerce du compte, pas celui du formulaire")
    r = http("POST", URL, CB, ip="203.0.113.2", json=form(from_email="owner@ac.fr", tenant_slug="ac", from_name="Autre"))
    t = ticket(r)
    check("the account's shop and e-mail", t["tenant_id"] == "cb" and t["from_email"] == "owner@cb.fr" and t.get("verified") is not False, t)
    check("found in « Mes demandes »", [x["id"] for x in mine(CB)] == [t["id"]])
    check("never in the other shop's", mine(tok("owner@ac.fr", "business_owner", "ac")) == [])
    row = next(x for x in http("GET", "/api/admin/support/tickets", BOSS).json()["rows"] if x["id"] == t["id"])
    check("no « non vérifié » on it", row["unverified"] is False)
    for who, tk in (("a switched-off account", OFF), ("an employee (no « Mes demandes »)", STAFF), ("a broken token", "abc.def.ghi"),
                    ("the super admin (no shop)", BOSS)):
        r = http("POST", URL, tk, ip="203.0.113.3", json=form(tenant_slug="cb"))
        check(f"{who} → kept, without a shop", r.status_code == 200 and ticket(r)["tenant_id"] is None, r.text)

    print("\nLa limite, par le vrai formulaire")
    ip = "203.0.113.9"
    bad = [http("POST", URL, ip=ip, json=b).status_code for b in (
        {"subject": " ", "message": "x"}, {"subject": "x", "message": ""}, form(subject="x" * 201), form(message="x" * 5001),
        form(from_email="pas-un-email"), form(from_email="a@b.fr\r\nBcc: x@y.fr"), form(from_email="a" * 300 + "@b.fr"), form(from_name="x" * 121))]
    check("a refused message is 400", bad == [400] * 8, bad)
    n0 = db.support_tickets.count_documents({})
    codes = [http("POST", URL, ip=ip, json=form()).status_code for _ in range(8)]
    check("…and does not use up the 5", codes == [200] * 5 + [429] * 3, codes)
    check("nothing is stored nor sent past the limit", db.support_tickets.count_documents({}) == n0 + 5)
    r = http("POST", URL, ip=ip, json=form())
    check("the refusal is a French sentence", "heure" in r.json()["detail"], r.text)
    check("another address still writes", http("POST", URL, ip="203.0.113.10", json=form()).status_code == 200)
    r = [http("POST", "/api/owner/support/tickets", CB, ip=ip, json={"subject": f"S{i}", "body": "Bonjour"}).status_code for i in range(7)]
    check("« Mes demandes » is not limited by it", r == [200] * 7, r)
    r = http("POST", URL, ip="203.0.113.11", json=form(subject="Bonjour\r\nBcc: victime@x.fr", from_name="A\nB"))
    t = ticket(r)
    check("no line break in the subject or the name (e-mail headers)", "\n" not in t["subject"] + t["from_name"] and "\r" not in t["subject"], t)
    check("the form works with no e-mail at all", ticket(http("POST", URL, ip="203.0.113.12", json=form()))["from_email"] is None)

    print("\nVieux tickets")
    db.support_tickets.insert_one({"id": "old", "v": 2, "tenant_id": "cb", "tenant_name": "Le Comptoir", "subject": "Vieux", "status": "nouveau",
                                   "priority": "normale", "source": "formulaire", "from_email": "owner@cb.fr", "created_at": now, "last_message_at": now})
    row = next(x for x in http("GET", "/api/admin/support/tickets", BOSS).json()["rows"] if x["id"] == "old")
    check("an older ticket reads as before", row["unverified"] is False and row["commerce"]["id"] == "cb")

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
