"""
Caisse connector — Zelty through the real HTTP endpoints and the database
(mongomock): connecting with a restaurant key (who may, a brand key, a wrong
key, one restaurant → one business, the key sealed), the webhook subscribed
with the connection's own secret, order.ended signed or not (a sale with a
scanned card → a visit at the caisse's exact amount, its products found in
the catalogue, an unscanned sale, the same event twice, another shop's card,
another restaurant's secret), the cancellation, the catch-up that finds what
Zelty never sent, the cards pushed (card code + name only), the status page
(never a key) and disconnecting (webhook removed, customers anonymised).
Zelty's answers are played by a fake; nothing leaves the laptop.

Run: cd api && /usr/local/bin/python3 tests/test_pos_zelty_flow.py
"""
import asyncio
import datetime as dt
import hashlib
import hmac
import json
import os
import sys

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_SEED"] = "1"
os.environ["ZELTY_WEBHOOK_URL"] = "https://app.fidclic.com/api/pos/zelty/webhook"
os.environ.pop("ZELTY_WEBHOOK_SECRET", None)

import services.email_check as EC  # noqa: E402
EC.domain_receives_mail = lambda d: None

with mongomock.patch(servers=(("localhost", 27017),)):
    import server
    import auth
    import httpx
    from features import pos_connectors as P
    from features import merchant_api as M
    from services.pos import zelty as Z
    from services import pos as POS

    db = server.db
    passed = failed = 0

    def check(label, cond):
        global passed, failed
        passed += bool(cond)
        failed += (not cond)
        print(("  ✓ " if cond else "  ✗ ") + label)

    def http(method, url, bearer=None, **kw):
        headers = kw.pop("headers", {})
        if bearer:
            headers["Authorization"] = "Bearer " + bearer

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers, follow_redirects=False, **kw)
        out = asyncio.get_event_loop().run_until_complete(run())
        M.drain_webhooks(10)
        return out

    # ---- Zelty, played by a fake -----------------------------------------
    # a real Zelty key is base64-like: « = » padding, maybe « + » and « / » (sandbox key, 2026-12-05)
    B64KEY = "Zk9+aB/cD3eF4gH5iJ6kL7mN8oP9q=="
    keys = {"ZK-BURGER": 119, "ZK-OTHER": 120, "ZK-BRAND": None, "ZK-MARKET": 121, B64KEY: 122}
    zelty = {"calls": [], "subs": {}, "secrets": {}, "orders": [], "customers": {}, "updated": [], "next": 5000}

    def fake_http(method, path, token=None, json=None, params=None):
        zelty["calls"].append({"method": method, "path": path, "token": token, "json": json, "params": params})
        if token not in keys:
            return 401, {"errno": 4, "errmsg": "Unauthorized"}
        rid = keys[token]
        if path == "/info":
            return 200, {"errno": 0, "version": "2.12", "brand_id": 34, "restaurant_id": rid}
        if path == "/restaurants":
            return 200, {"restaurants": [{"id": 119, "name": "Burger Zelty"}, {"id": 120, "name": "Autre resto"}]}
        if path == "/webhooks" and method == "POST":
            if token == "ZK-MARKET" and "secret_key" in (json or {}):     # a Marketplace key: Zelty's secret signs
                return 400, {"errno": 71, "errors": {"secret_key": "linked to a Marketplace integration"}}
            for k, v in ((json or {}).get("webhooks") or {}).items():
                zelty["subs"].setdefault(token, {})[k] = v
            if (json or {}).get("secret_key"):
                zelty["secrets"][token] = json["secret_key"]
            return 200, {"errno": 0}
        if path == "/customers" and method == "POST":
            ref = (json or {}).get("remote_id")
            hit = next((cid for cid, c in zelty["customers"].items() if c["remote_id"] == ref), None)
            if not hit:
                hit = str(zelty["next"]); zelty["next"] += 1
            zelty["customers"][hit] = {**(json or {}), "id": hit}
            return 200, {"customer": {"id": int(hit), "remote_id": ref}}
        if path.startswith("/customers/") and method == "POST":
            cid = path.rsplit("/", 1)[1]
            zelty["updated"].append((cid, json))
            if cid in zelty["customers"]:
                zelty["customers"][cid].update(json or {})
            return 200, {"customer": {"id": int(cid)}}
        if path.startswith("/customers/") and method == "GET":
            c = zelty["customers"].get(path.rsplit("/", 1)[1])
            return (200, {"customer": c}) if c else (404, {"status": 404})
        if path == "/orders":
            return 200, {"orders": [o for o in zelty["orders"] if o["id_restaurant"] == rid], "errno": 0}
        return 404, {}

    Z.ZeltyAdapter.http = staticmethod(fake_http)
    Z.ZeltyAdapter.pace = 0

    def sign(body: bytes, secret: str) -> str:
        return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    def cust(cid, ref):
        return {"id": cid, "remote_id": ref, "fname": "X", "name": "Y", "phone": "+33 6", "mail": "x@y.fr"}

    def order(oid, status=255, price=1250, customer=None, rid=119, contents=None):
        return {"id": oid, "uuid": f"o{oid}", "id_restaurant": rid, "status": status, "price": price, "created_at": "2026-12-02T12:00:00+01:00",
                "contents": contents if contents is not None else [{"name": "Burger Lumière", "price": {"amount_inc_tax": price}}],
                "transactions": [], "customer": customer}

    def ring(data, secret, event_id=None, rid=119, sig=None):
        body = json.dumps({"event_id": event_id or f"ev-{data['id']}-{data['status']}", "event_name": "order.ended",
                           "created_at": "2026-12-02T12:31:03.482913+01:00", "version": "v2", "brand_id": 34,
                           "restaurant_id": rid, "data": data}).encode()
        return http("POST", "/api/pos/zelty/webhook", content=body,
                    headers={"X-Zelty-Hmac-Sha256": sig if sig is not None else sign(body, secret), "content-type": "application/json"})

    # ---- businesses --------------------------------------------------------
    now = dt.datetime.now(dt.timezone.utc)
    db.tenants.insert_many([
        {"id": "t1", "slug": "burger", "name": "Burger Lumière", "plan": "vip", "subscription_status": "active", "created_at": now},
        {"id": "t2", "slug": "boul", "name": "Boulangerie", "plan": "silver", "subscription_status": "active", "created_at": now},
        {"id": "t3", "slug": "cafe", "name": "Café", "plan": "vip", "subscription_status": "active", "created_at": now},
        {"id": "t4", "slug": "pizz", "name": "Pizzeria", "plan": "vip", "subscription_status": "active", "created_at": now},
    ])
    db.card_templates.insert_one({"tenant_id": "t1", "reward_threshold_stamps": 5, "visits_per_stamp": 1})
    db.tenant_catalog.insert_one({"tenant_id": "t1", "items": [{"id": "it-burger", "name": "Burger lumière", "price": 9.0},
                                                               {"id": "it-frites", "name": "Frites", "price": 3.0}]})
    db.users.insert_many([{"email": "o@burger.fr", "role": "business_owner", "tenant_id": "t1"},
                          {"email": "m@burger.fr", "role": "manager", "tenant_id": "t1"},
                          {"email": "o@boul.fr", "role": "business_owner", "tenant_id": "t2"},
                          {"email": "o@cafe.fr", "role": "business_owner", "tenant_id": "t3"},
                          {"email": "o@pizz.fr", "role": "business_owner", "tenant_id": "t4"}])
    OWN = auth.create_access_token({"sub": "o@burger.fr", "role": "business_owner", "tenant_id": "t1"})
    MAN = auth.create_access_token({"sub": "m@burger.fr", "role": "manager", "tenant_id": "t1"})
    OWN2 = auth.create_access_token({"sub": "o@boul.fr", "role": "business_owner", "tenant_id": "t2"})
    OWN3 = auth.create_access_token({"sub": "o@cafe.fr", "role": "business_owner", "tenant_id": "t3"})
    OWN4 = auth.create_access_token({"sub": "o@pizz.fr", "role": "business_owner", "tenant_id": "t4"})
    db.customers.insert_many([
        {"id": "c1", "tenant_id": "t1", "barcode_id": "FT-AAA111", "name": "Inès Fontaine", "phone": "0612345678", "email": "ines@ex.fr",
         "visits": 0, "points": 0, "total_amount_paid": 0, "created_at": now},
        {"id": "c2", "tenant_id": "t1", "barcode_id": "FT-BBB222", "name": "Malik", "visits": 0, "points": 0, "total_amount_paid": 0, "created_at": now},
        {"id": "cx", "tenant_id": "t3", "barcode_id": "FT-XXX999", "name": "Autre", "visits": 0, "points": 0, "created_at": now},
    ])

    print("\nThe page offers Zelty with a key")
    st = http("GET", "/api/owner/pos", bearer=OWN).json()
    pz = next((p for p in st["providers"] if p["name"] == "zelty"), None)
    check(f"Zelty listed, key only, with where to find the key ({pz})",
          pz and pz["key_connect"] is True and pz["oauth"] is False and "Marketplace" in (pz.get("key_hint") or ""))
    check("…Square still offers its link", next(p for p in st["providers"] if p["name"] == "square")["oauth"] is True)
    r = http("POST", "/api/owner/pos/zelty/connect", bearer=OWN)
    check(f"no « Connecter » link for Zelty ({r.status_code})", r.status_code in (400, 409))

    print("\nWho may connect")
    r = http("POST", "/api/owner/pos/zelty/connect-key", bearer=MAN, json={"api_key": "ZK-BURGER"})
    check(f"a manager cannot ({r.status_code})", r.status_code == 403)
    r = http("POST", "/api/owner/pos/zelty/connect-key", bearer=OWN2, json={"api_key": "ZK-BURGER"})
    check(f"a plan without « API & Intégrations » cannot ({r.status_code})", r.status_code == 403)
    r = http("POST", "/api/owner/pos/zelty/connect-key", bearer=OWN, json={"api_key": "ZK-WRONG-KEY"})
    check(f"a wrong key → 400, said plainly ({r.status_code})", r.status_code == 400 and "Zelty" in r.text)
    r = http("POST", "/api/owner/pos/zelty/connect-key", bearer=OWN, json={"api_key": "ZK-BRAND"})
    check(f"a brand key → 400, « clé du restaurant » ({r.status_code} {r.text[:120]})", r.status_code == 400 and "restaurant" in r.text)
    r = http("POST", "/api/owner/pos/zelty/connect-key", bearer=OWN, json={"api_key": "ZK BURGER <script>"})
    check(f"a key with odd characters → 400 before Zelty is asked ({r.status_code})", r.status_code == 400)
    r = http("POST", "/api/owner/pos/zelty/connect-key", bearer=OWN4, json={"api_key": "  " + B64KEY + " "})
    check(f"a real-shaped Zelty key (base64: « = », « + », « / ») connects ({r.status_code} {r.text[:100]})",
          r.status_code == 200 and (db.pos_connections.find_one({"tenant_id": "t4", "provider": "zelty"}) or {}).get("merchant_id") == "122")
    for bad in ("ZK BURGER", "ZK-<b>x</b>", "ZK\nBURGER", "ZK;DROP", "ZK\"quote"):
        r = http("POST", "/api/owner/pos/zelty/connect-key", bearer=OWN4, json={"api_key": bad + "-123456"})
        if r.status_code != 400:
            break
    check("…spaces inside, tags, new lines, quotes and « ; » are still refused", r.status_code == 400)
    r = http("POST", "/api/owner/pos/zelty/connect-key", bearer=OWN, json={"api_key": "ZK-BURGER"})
    check(f"the restaurant key connects ({r.status_code})", r.status_code == 200)
    conn = db.pos_connections.find_one({"tenant_id": "t1", "provider": "zelty"})
    raw = json.dumps(conn, default=str)
    check("one connection: the restaurant 119, by key", conn and conn["merchant_id"] == "119" and conn["via"] == "key"
          and conn["status"] == "connected" and conn["merchant_name"] == "Burger Zelty")
    check("the key and the webhook secret are sealed, never in clear",
          "ZK-BURGER" not in raw and zelty["secrets"]["ZK-BURGER"] not in raw and conn.get("tokens_sealed"))
    sub = zelty["subs"].get("ZK-BURGER", {}).get("order.ended")
    check(f"order.ended subscribed on FidClic's door, v2 ({sub})",
          sub == {"target": "https://app.fidclic.com/api/pos/zelty/webhook", "version": "v2"})
    SECRET = zelty["secrets"]["ZK-BURGER"]
    check("the sealed secret is the one given to Zelty", P._open(conn).get("webhook_secret") == SECRET)
    r = http("POST", "/api/owner/pos/zelty/connect-key", bearer=OWN3, json={"api_key": "ZK-BURGER"})
    check(f"the same restaurant for another business → 409 ({r.status_code})", r.status_code == 409)
    pushed = {c["remote_id"]: c for c in zelty["customers"].values()}
    check(f"the cards went to Zelty at once, card code as remote_id ({sorted(pushed)})", {"FT-AAA111", "FT-BBB222"} <= set(pushed))
    check("…a first name and a name only — no phone, no e-mail",
          all(set(c) <= {"remote_id", "fname", "name", "check_existing", "id"} for c in zelty["customers"].values())
          and pushed["FT-AAA111"]["fname"] == "Inès" and pushed["FT-AAA111"]["name"] == "Fontaine")
    check("another business's card never goes", "FT-XXX999" not in pushed)
    Z1 = next(cid for cid, c in zelty["customers"].items() if c["remote_id"] == "FT-AAA111")
    Z2 = next(cid for cid, c in zelty["customers"].items() if c["remote_id"] == "FT-BBB222")

    print("\nThe status page")
    st = http("GET", "/api/owner/pos", bearer=OWN).json()
    s = json.dumps(st)
    check("no key, no secret, no sealed blob", "ZK-BURGER" not in s and SECRET not in s and "tokens_sealed" not in s)

    print("\norder.ended → the visit")
    r = ring(order(1, customer=cust(int(Z1), "FT-AAA111"), price=1250), SECRET)
    check(f"accepted ({r.status_code})", r.status_code == 200)
    c1 = db.customers.find_one({"id": "c1"})
    v = db.visits.find_one({"customer_id": "c1"})
    check(f"one visit at the caisse's amount, 12,50 € ({v and v.get('amount_paid')})", c1["visits"] == 1 and v and abs(v["amount_paid"] - 12.5) < 0.001)
    check("…from the caisse", v.get("source") == "pos" and v.get("pos_provider") == "zelty" and v.get("pos_ticket_id") == "1")
    check(f"…its product found in the catalogue by name, the amount untouched ({v.get('items')})",
          any(i.get("item_id") == "it-burger" for i in (v.get("items") or [])))
    t = db.pos_tickets.find_one({"provider": "zelty", "ticket_id": "1"})
    check("the ticket kept, matched", t and t["status"] == "matched" and t["customer_id"] == "c1")
    check("…the product lines kept on it, the unknown ones too", (t.get("lines") or [{}])[0].get("name") == "Burger Lumière")
    r = ring(order(1, customer=cust(int(Z1), "FT-AAA111"), price=1250), SECRET)
    r2 = ring(order(1, customer=cust(int(Z1), "FT-AAA111"), price=1250), SECRET, event_id="ev-other-for-1")
    check("the same order twice (same event, or another event) → still one visit",
          db.customers.find_one({"id": "c1"})["visits"] == 1 and db.visits.count_documents({"customer_id": "c1"}) == 1)
    ring(order(2, customer=None, price=800), SECRET)
    t2 = db.pos_tickets.find_one({"provider": "zelty", "ticket_id": "2"})
    check("an unscanned sale → a ticket without a client, no visit", t2 and t2["status"] == "unmatched" and t2.get("customer_id") is None)
    ring(order(3, customer=cust(int(Z2), None), price=500), SECRET)
    check("a Zelty customer whose remote_id was wiped → found by the link FidClic made",
          db.customers.find_one({"id": "c2"})["visits"] == 1)
    ring(order(4, customer=cust(99, "FT-XXX999"), price=900), SECRET)
    check("another business's card code on the order → never its visit, nobody's here",
          db.customers.find_one({"id": "cx"})["visits"] == 0 and db.pos_tickets.find_one({"ticket_id": "4"})["status"] == "unmatched")
    ring(order(5, customer=cust(77, "ft-aaa111 "), price=300), SECRET)
    check("a card code typed in Zelty by hand (case, spaces) still finds the card", db.customers.find_one({"id": "c1"})["visits"] == 2)

    print("\nSignatures")
    r = ring(order(6, customer=cust(int(Z1), "FT-AAA111")), SECRET, sig="")
    check(f"no signature → 401 ({r.status_code})", r.status_code == 401)
    r = ring(order(6, customer=cust(int(Z1), "FT-AAA111")), SECRET, sig="0" * 64)
    check(f"a wrong signature → 401 ({r.status_code})", r.status_code == 401)
    r = ring(order(6, customer=cust(int(Z1), "FT-AAA111")), "another-restaurant-secret")
    check(f"signed with another secret → 401 ({r.status_code})", r.status_code == 401)
    r = ring(order(6, customer=cust(int(Z1), "FT-AAA111"), rid=120), SECRET, rid=120)
    check(f"an unknown restaurant → 401 (no secret to check it with) ({r.status_code})", r.status_code == 401)
    check("…none of them made a visit", db.customers.find_one({"id": "c1"})["visits"] == 2 and not db.pos_tickets.find_one({"ticket_id": "6"}))
    body = b"{not json"
    r = http("POST", "/api/pos/zelty/webhook", content=body, headers={"X-Zelty-Hmac-Sha256": sign(body, SECRET)})
    check(f"garbage → refused, nothing written ({r.status_code})", r.status_code in (200, 400, 401) and db.pos_events.count_documents({"provider": "zelty", "id": None}) == 0)
    r = http("POST", "/api/pos/zelty/webhook", content=b"x" * (P.MAX_BODY + 1), headers={"X-Zelty-Hmac-Sha256": "a"})
    check(f"too big → 413 ({r.status_code})", r.status_code == 413)

    print("\nCancellation")
    ring(order(1, status=192, customer=cust(int(Z1), "FT-AAA111"), price=1250), SECRET)
    t = db.pos_tickets.find_one({"provider": "zelty", "ticket_id": "1"})
    check(f"the order cancelled → its visit cancelled ({t and t['status']})", t and t["status"] in ("cancelled", "refunded"))
    check("…the client back to one visit", db.customers.find_one({"id": "c1"})["visits"] == 1)
    ring(order(9, status=192, customer=None, price=400), SECRET)
    check("a cancellation of an order FidClic never saw → waits, no visit touched",
          (db.pos_tickets.find_one({"ticket_id": "9:cancelled"}) or {}).get("status") == "refund_waiting")

    print("\nThe catch-up: what Zelty never sent")
    zelty["orders"] = [{"id": 30, "id_restaurant": 119, "status": "closed", "created_at": (now - dt.timedelta(minutes=40)).isoformat(),
                        "closed_at": (now - dt.timedelta(minutes=30)).isoformat(), "price": {"final_amount_inc_tax": 2000},
                        "customer": cust(int(Z2), "FT-BBB222"), "items": [{"name": "Frites", "quantity": 2, "price": {"final_amount_inc_tax": 600}}]},
                       {"id": 31, "id_restaurant": 120, "status": "closed", "created_at": now.isoformat(), "closed_at": now.isoformat(),
                        "price": {"final_amount_inc_tax": 999}, "customer": cust(5, "FT-BBB222"), "items": []}]
    before = db.customers.find_one({"id": "c2"})["visits"]
    out = P.run_due(now)
    check(f"the tick reads the last hours and applies the missed sale ({out})", db.customers.find_one({"id": "c2"})["visits"] == before + 1)
    v30 = db.visits.find_one({"pos_ticket_id": "30"})
    check("…at its amount, with its product ×2", v30 and abs(v30["amount_paid"] - 20.0) < 0.001
          and any(i.get("item_id") == "it-frites" and i.get("qty") == 2 for i in (v30.get("items") or [])))
    check("…only this restaurant's orders (the key sees its own)", not db.pos_tickets.find_one({"ticket_id": "31"}))
    calls = len([c for c in zelty["calls"] if c["path"] == "/orders"])
    P.run_due(now + dt.timedelta(minutes=5))
    check("a second tick 5 min later does not ask again (one catch-up per 15 min)",
          len([c for c in zelty["calls"] if c["path"] == "/orders"]) == calls)
    P.run_due(now + dt.timedelta(minutes=16))
    check("…16 min later it does, and nothing is counted twice",
          len([c for c in zelty["calls"] if c["path"] == "/orders"]) > calls and db.customers.find_one({"id": "c2"})["visits"] == before + 1)

    print("\nThe time budget holds with Zelty's pace")
    import time as _t
    Z.ZeltyAdapter.pace = 0.05
    db.customers.insert_many([{"id": f"cb{k}", "tenant_id": "t1", "barcode_id": f"FT-BUD{k:04d}", "name": f"B {k}", "visits": 0,
                               "points": 0, "created_at": now} for k in range(200)])
    t0 = _t.monotonic(); n = P.sync_customers(conn["id"], limit=200, budget_s=0.5)
    took = _t.monotonic() - t0
    check(f"a 0,5 s budget stops after a few cards, not 100 ({n} cards, {took:.2f}s)", 1 <= n <= 20 and took < 1.5)
    Z.ZeltyAdapter.pace = 0
    P.sync_customers(conn["id"], limit=500, budget_s=60)

    print("\nA new card goes to Zelty with the tick")
    db.customers.insert_one({"id": "c3", "tenant_id": "t1", "barcode_id": "FT-CCC333", "name": "Nora", "visits": 0, "points": 0, "created_at": now})
    P.run_due(now + dt.timedelta(minutes=32))
    check("pushed", any(c["remote_id"] == "FT-CCC333" for c in zelty["customers"].values()))

    print("\nOn Vercel the switch decides")
    os.environ["VERCEL"] = "1"
    check("without ZELTY_ENABLED: hidden", POS.offered("zelty") is False)
    r = http("POST", "/api/pos/zelty/webhook", content=b"{}", headers={"X-Zelty-Hmac-Sha256": "a"})
    check(f"…its door closed (404) ({r.status_code})", r.status_code == 404)
    os.environ["ZELTY_ENABLED"] = "1"
    check("ZELTY_ENABLED=1 → offered", POS.offered("zelty") is True)
    os.environ.pop("VERCEL"); os.environ.pop("ZELTY_ENABLED")

    print("\nA Marketplace key: Zelty signs with FidClic's integration secret")
    r = http("POST", "/api/owner/pos/zelty/connect-key", bearer=OWN3, json={"api_key": "ZK-MARKET"})
    check(f"connected ({r.status_code})", r.status_code == 200)
    mk = db.pos_connections.find_one({"tenant_id": "t3", "provider": "zelty"})
    check("subscribed without a secret of ours (Zelty refused to change it)",
          zelty["subs"].get("ZK-MARKET", {}).get("order.ended", {}).get("target") == "https://app.fidclic.com/api/pos/zelty/webhook"
          and not P._open(mk).get("webhook_secret"))
    Zx = next(cid for cid, c in zelty["customers"].items() if c["remote_id"] == "FT-XXX999")
    r = ring(order(60, rid=121, customer=cust(int(Zx), "FT-XXX999")), "zelty-partner-secret", rid=121)
    check(f"FidClic's integration secret not set yet → refused, the catch-up will read it ({r.status_code})", r.status_code == 401)
    os.environ["ZELTY_WEBHOOK_SECRET"] = "zelty-partner-secret"
    r = ring(order(60, rid=121, customer=cust(int(Zx), "FT-XXX999")), "zelty-partner-secret", rid=121)
    check(f"set → accepted, the visit is the café's ({r.status_code})", r.status_code == 200 and db.customers.find_one({"id": "cx"})["visits"] == 1)
    r = ring(order(61, rid=121, customer=cust(int(Z1), "FT-AAA111")), "zelty-partner-secret", rid=121)
    check("…another business's card code on the café's order → never Burger's visit",
          db.customers.find_one({"id": "c1"})["visits"] == 1 and db.pos_tickets.find_one({"tenant_id": "t3", "ticket_id": "61"})["status"] == "unmatched")
    r = ring(order(62, rid=119, customer=cust(int(Z1), "FT-AAA111")), "zelty-partner-secret", rid=119)
    check("the integration secret also opens Burger's own events (one secret for all of FidClic's keys)", r.status_code == 200)
    os.environ.pop("ZELTY_WEBHOOK_SECRET")

    print("\nDisconnecting")
    cid = conn["id"]
    r = http("DELETE", f"/api/owner/pos/connections/{cid}", bearer=OWN3)
    check(f"another business cannot ({r.status_code})", r.status_code == 404)
    r = http("DELETE", f"/api/owner/pos/connections/{cid}", bearer=OWN)
    check(f"the owner can ({r.status_code})", r.status_code == 200)
    for k in range(4):
        P.run_due(now + dt.timedelta(minutes=50 + k))
    done = db.pos_connections.find_one({"id": cid})
    check("the connection ends disconnected, the key gone", done["status"] == "disconnected" and not done.get("tokens_sealed"))
    check("FidClic's webhook removed in Zelty", zelty["subs"]["ZK-BURGER"].get("order.ended") is None)
    anon = {cid_: j for cid_, j in zelty["updated"]}
    check(f"the customers FidClic made are anonymised in Zelty ({len(anon)})",
          Z1 in anon and anon[Z1].get("fname") == "Carte" and anon[Z1].get("remote_id") != "FT-AAA111")
    check("…a customer the restaurant typed by hand (with a card's code) is never touched", "77" not in anon)
    r = ring(order(40, customer=cust(int(Z1), "FT-AAA111")), SECRET)
    check(f"after it, an old signed event is refused ({r.status_code})", r.status_code == 401)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
