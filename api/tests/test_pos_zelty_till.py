"""
Zelty's « Fidélité » page (app.fidclic.com/zelty/caisse) through the real HTTP
endpoints and the database (mongomock): pairing an iPad with a one-use code,
what a paired iPad may and may not do, reading a scanned card for the order
open on the till, the reward's amount, « Garder pour plus tard », and the
order's end (signed webhook or catch-up) → the visit, and the reward handed
over exactly once. Zelty's answers are played by a fake; nothing leaves.

Run: cd api && /usr/local/bin/python3 tests/test_pos_zelty_till.py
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
    from features import pos_till as T
    from features import merchant_api as M
    from services.pos import zelty as Z
    from services.pos.base import PosError  # noqa: F401

    db = server.db
    passed = failed = 0

    def check(label, cond):
        global passed, failed
        passed += bool(cond)
        failed += (not cond)
        print(("  ✓ " if cond else "  ✗ ") + label)

    def http(method, url, bearer=None, till=None, ip=None, **kw):
        headers = kw.pop("headers", {})
        if bearer:
            headers["Authorization"] = "Bearer " + bearer
        if till:
            headers["X-FidClic-Till"] = till
        if ip:
            headers["X-Forwarded-For"] = ip

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers, follow_redirects=False, **kw)
        out = asyncio.get_event_loop().run_until_complete(run())
        M.drain_webhooks(10)
        return out

    def code_of(r):
        d = (r.json() or {}).get("detail")
        return d.get("code") if isinstance(d, dict) else None

    keys = {"ZK-BURGER": 119, "ZK-CAFE-1": 120}
    zelty = {"subs": {}, "secrets": {}, "customers": {}, "next": 5000, "down": False, "posts": 0}

    def fake_http(method, path, token=None, json=None, params=None):
        if token not in keys:
            return 401, {}
        rid = keys[token]
        if path == "/info":
            return 200, {"errno": 0, "brand_id": 34, "restaurant_id": rid}
        if path == "/restaurants":
            return 200, {"restaurants": [{"id": 119, "name": "Burger Zelty"}, {"id": 120, "name": "Café Zelty"}]}
        if path == "/webhooks":
            if (json or {}).get("secret_key"):
                zelty["secrets"][token] = json["secret_key"]
            return 200, {"errno": 0}
        if path == "/customers" and method == "POST":
            zelty["posts"] += 1
            if zelty["down"]:
                return 429, {}
            ref = json["remote_id"]
            hit = next((c for c, v in zelty["customers"].items() if v["remote_id"] == ref), None) or str(zelty["next"])
            zelty["next"] += 1
            zelty["customers"][hit] = {**json, "id": hit}
            return 200, {"customer": {"id": int(hit), "remote_id": ref}}
        if path.startswith("/customers/"):
            c = zelty["customers"].get(path.rsplit("/", 1)[1])
            return (200, {"customer": c}) if c else (404, {})
        if path == "/orders":
            return 200, {"orders": []}
        return 404, {}

    Z.ZeltyAdapter.http = staticmethod(fake_http)
    Z.ZeltyAdapter.pace = 0
    Z.ZeltyAdapter.retry_wait = 0

    def ring(oid, price=2500, customer=None, status=255, rid=119, key="ZK-BURGER"):
        body = json.dumps({"event_id": f"ev-{oid}-{status}", "event_name": "order.ended", "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                           "version": "v2", "brand_id": 34, "restaurant_id": rid,
                           "data": {"id": oid, "id_restaurant": rid, "status": status, "price": price, "contents": [],
                                    "created_at": dt.datetime.now(dt.timezone.utc).isoformat(), "customer": customer}}).encode()
        sig = hmac.new(zelty["secrets"][key].encode(), body, hashlib.sha256).hexdigest()
        return http("POST", "/api/pos/zelty/webhook", content=body, headers={"X-Zelty-Hmac-Sha256": sig, "content-type": "application/json"})

    now = dt.datetime.now(dt.timezone.utc)
    db.tenants.insert_many([{"id": "t1", "slug": "burger", "name": "Burger Lumière", "plan": "vip", "subscription_status": "active", "created_at": now},
                            {"id": "t3", "slug": "cafe", "name": "Café", "plan": "vip", "subscription_status": "active", "created_at": now}])
    db.card_templates.insert_many([{"tenant_id": "t1", "reward_threshold_stamps": 5, "visits_per_stamp": 1, "reward_description": "Un burger offert"},
                                   {"tenant_id": "t3", "reward_threshold_stamps": 5, "visits_per_stamp": 1}])
    db.users.insert_many([{"email": "o@burger.fr", "role": "business_owner", "tenant_id": "t1"},
                          {"email": "m@burger.fr", "role": "manager", "tenant_id": "t1"},
                          {"email": "o@cafe.fr", "role": "business_owner", "tenant_id": "t3"}])
    OWN = auth.create_access_token({"sub": "o@burger.fr", "role": "business_owner", "tenant_id": "t1"})
    MAN = auth.create_access_token({"sub": "m@burger.fr", "role": "manager", "tenant_id": "t1"})
    OWN3 = auth.create_access_token({"sub": "o@cafe.fr", "role": "business_owner", "tenant_id": "t3"})

    def card(cid, tid, code, name, **kw):
        db.customers.insert_one({"id": cid, "tenant_id": tid, "barcode_id": code, "name": name, "phone": "0612345678", "email": f"{cid}@ex.fr",
                                 "visits": 0, "points": 0, "total_amount_paid": 0, "created_at": now, **kw})

    def banked(cid, tid="t1", **kw):
        db.rewards_earned.insert_one({"id": f"rw-{cid}-{db.rewards_earned.count_documents({})}", "tenant_id": tid, "customer_id": cid, "threshold": 5,
                                      "reward_description": "Un burger offert", "earned_at": now - dt.timedelta(days=3), "status": "pending", **kw})

    card("c1", "t1", "FT-AAA111", "Inès Fontaine", visits=2)
    card("c2", "t1", "FT-BBB222", "Malik Sow", visits=6, visits_at_last_redemption=5)
    banked("c2")
    card("c3", "t1", "FT-CCC333", "Nora Petit", visits=6, visits_at_last_redemption=5)
    banked("c3")
    card("c4", "t1", "FT-DDD444", "Omar Ba", visits=6, visits_at_last_redemption=5)
    banked("c4")
    card("gone", "t1", "FT-0DEAD0", "Partie", deleted_at=now)
    card("cx", "t3", "FT-EEE999", "Autre Commerce")
    for tok, key in ((OWN, "ZK-BURGER"), (OWN3, "ZK-CAFE-1")):
        assert http("POST", "/api/owner/pos/zelty/connect-key", bearer=tok, json={"api_key": key}).status_code == 200
    C1 = db.pos_connections.find_one({"tenant_id": "t1"})["id"]
    C3 = db.pos_connections.find_one({"tenant_id": "t3"})["id"]

    # ---------------------------------------------------------------- pure rules
    print("\nThe amount of the reward (unit)")
    check("10 € on a 25 € order → 10 €", T.reward_cents(10, 2500) == 1000)
    check("10 € on a 7,50 € order → 7,50 € (never more than the order)", T.reward_cents(10, 750) == 750)
    check("4,99 € → 499 (no float crumbs)", T.reward_cents(4.99, 2500) == 499)
    check("19,99 € → 1999", T.reward_cents(19.99, 5000) == 1999)
    check("an empty order → 0", T.reward_cents(10, 0) == 0)
    check("no value, a negative one, text, NaN → 0",
          [T.reward_cents(v, 2500) for v in (None, 0, -5, "abc", float("nan"), float("inf"))] == [0] * 6)
    check("a negative total → 0", T.reward_cents(10, -100) == 0)

    print("\nWhat counts as an order (unit)")
    good = {"order_id": 77, "restaurant_id": 119, "total_cents": 2500}
    check("numbers or text", T.order_ref({**good}) == "77" and T.order_ref({**good, "order_id": "77"}) == "77")
    for bad in (None, "", 0, -3, True, 1.5, "a" * 41, "x y", {"$ne": 1}, ["7"]):
        try:
            T.order_ref({**good, "order_id": bad}); ok = False
        except Exception:
            ok = True
        check(f"order_id {str(bad)[:20]!r} refused", ok)

    # ---------------------------------------------------------------- pairing
    print("\nPairing an iPad")
    U = f"/api/owner/pos/connections/{C1}"
    check("a manager cannot ask for a code", http("POST", U + "/till-code", bearer=MAN).status_code == 403)
    check("nobody signed in → 401", http("POST", U + "/till-code").status_code == 401)
    check("another business → 404", http("POST", U + "/till-code", bearer=OWN3).status_code == 404)
    r = http("POST", U + "/till-code", bearer=OWN)
    CODE = r.json().get("code", "")
    check(f"the owner gets a code of 8 easy signs ({r.status_code})", r.status_code == 200 and len(CODE.replace("-", "")) == 8
          and not set(CODE) & set("O0I1L") and r.json().get("expires_at"))
    check("the code is not kept in clear", CODE.replace("-", "") not in json.dumps(list(db.pos_pair_codes.find({}, {"_id": 0})), default=str))
    r = http("POST", "/api/pos/zelty/till/pair", json={"code": "ZZZZ-ZZZZ"}, ip="9.9.9.1")
    check(f"a wrong code → 400 ({r.status_code} {code_of(r)})", r.status_code == 400 and code_of(r) == "bad_code")
    r = http("POST", "/api/pos/zelty/till/pair", json={"code": CODE.lower().replace("-", " "), "name": "iPad <b>comptoir</b>"}, ip="9.9.9.2")
    TILL = r.json().get("token", "")
    check(f"the right code (lower case, a space) pairs ({r.status_code})", r.status_code == 200 and len(TILL) >= 40)
    check("…says the shop's name", r.json().get("shop") == "Burger Lumière")
    check("the iPad's token is kept hashed only", TILL not in json.dumps(list(db.pos_devices.find({}, {"_id": 0})), default=str))
    r = http("POST", "/api/pos/zelty/till/pair", json={"code": CODE}, ip="9.9.9.3")
    check(f"the same code twice → 400 ({r.status_code})", r.status_code == 400)
    r = http("POST", U + "/till-code", bearer=OWN); old = r.json()["code"]
    r = http("POST", U + "/till-code", bearer=OWN); new = r.json()["code"]
    check("a newer code replaces the older one", http("POST", "/api/pos/zelty/till/pair", json={"code": old}, ip="9.9.9.4").status_code == 400)
    db.pos_pair_codes.update_many({}, {"$set": {"expires_at": now - dt.timedelta(seconds=1)}})
    check("a code past its 10 minutes → 400", http("POST", "/api/pos/zelty/till/pair", json={"code": new}, ip="9.9.9.5").status_code == 400)
    got = [http("POST", "/api/pos/zelty/till/pair", json={"code": "ABCD-EFGH"}, ip="6.6.6.6").status_code for _ in range(12)]
    check(f"guessing from one place is stopped ({got})", got[-1] == 429 and got[0] == 400)
    for body in ({}, {"code": None}, {"code": {"$ne": ""}}, {"code": ""}, {"code": "x" * 500}):
        r = http("POST", "/api/pos/zelty/till/pair", json=body, ip="9.9.9.7")
        check(f"pair with {str(body)[:30]} → refused ({r.status_code})", r.status_code in (400, 422))
    check("a caisse without this page → 404", http("POST", "/api/pos/square/till/pair", json={"code": "ABCD-EFGH"}, ip="9.9.9.8").status_code == 404)
    CODE3 = http("POST", f"/api/owner/pos/connections/{C3}/till-code", bearer=OWN3).json()["code"]
    TILL3 = http("POST", "/api/pos/zelty/till/pair", json={"code": CODE3}, ip="9.9.9.9").json()["token"]

    print("\nThe paired iPads, seen by the owner")
    r = http("GET", U + "/tills", bearer=OWN)
    rows = r.json().get("tills") or []
    check(f"listed, with a name, never a token ({rows})", len(rows) == 1 and "comptoir" in rows[0]["name"] and "token" not in json.dumps(rows))
    check("another business sees none of them", http("GET", U + "/tills", bearer=OWN3).status_code == 404)

    # ---------------------------------------------------------------- reading a card
    print("\nReading a card")
    S = "/api/pos/zelty/till/scan"

    def closed():
        """The orders left open by the checks above no longer count against a card (2 open at most)."""
        db.pos_order_cards.update_many({}, {"$set": {"done_at": now}})

    def scan(code, oid=1, till=None, rid=119, total=2500):
        return http("POST", S, till=TILL if till is None else till, json={"code": code, "order_id": oid, "restaurant_id": rid, "total_cents": total})

    check("without a token → 401", http("POST", S, json={"code": "FT-AAA111", "order_id": 1, "restaurant_id": 119, "total_cents": 1}).status_code == 401)
    check("with a wrong token → 401", scan("FT-AAA111", till="x" * 43).status_code == 401)
    check("the owner's own login is not an iPad's token → 401", http("POST", S, bearer=OWN, json={"code": "FT-AAA111", "order_id": 1, "restaurant_id": 119, "total_cents": 1}).status_code == 401)
    check("an iPad's token opens nothing else", http("GET", "/api/owner/pos", bearer=TILL).status_code == 401)
    r = scan("https://app.fidclic.com/card/FT-AAA111?x=1")
    d = r.json()
    check(f"the card's QR (its URL) is read ({r.status_code})", r.status_code == 200 and d["customer"]["first_name"] == "Inès")
    check(f"…its tampons ({d['customer']})", d["customer"]["stamps"] == 2 and d["customer"]["threshold"] == 5)
    check("…no phone, e-mail, full name or id leaves", not any(x in r.text for x in ("0612345678", "ex.fr", "Fontaine", '"c1"')))
    check("…the Zelty customer to put on the order", isinstance(d.get("zelty_customer_id"), int)
          and zelty["customers"][str(d["zelty_customer_id"])]["remote_id"] == "FT-AAA111")
    check("…no reward: none", d["reward"]["state"] == "none")
    check("a typed code, lower case", scan("ft-aaa111").status_code == 200)
    r = scan("FT-EEE999")
    check(f"another business's card → unknown here ({r.status_code})", r.status_code == 404 and code_of(r) == "unknown_card")
    check("a deleted card → unknown", scan("FT-0DEAD0").status_code == 404)
    check("nonsense → unknown", scan("bonjour").status_code == 404 and scan("").status_code in (400, 404, 422))
    check("a phone number is not a card here", scan("0612345678").status_code == 404)
    r = scan("FT-AAA111", rid=120)
    check(f"the till of another restaurant → refused ({code_of(r)})", r.status_code == 409 and code_of(r) == "wrong_restaurant")
    check("no order open → refused", scan("FT-AAA111", oid=None).status_code == 400)
    check("an operator as code → refused", http("POST", S, till=TILL, json={"code": {"$ne": ""}, "order_id": 1, "restaurant_id": 119, "total_cents": 1}).status_code == 422)

    print("\nA client Zelty does not know yet")
    card("c5", "t1", "FT-FFF555", "Zoé Roy", visits=1)
    n = zelty["posts"]
    d = scan("FT-FFF555", oid=5).json()
    check("made in Zelty on the spot", zelty["posts"] == n + 1 and isinstance(d["zelty_customer_id"], int))
    check("…and linked, not made again", scan("FT-FFF555", oid=5).json()["zelty_customer_id"] == d["zelty_customer_id"] and zelty["posts"] == n + 1)
    card("c6", "t1", "FT-FFF666", "Léo Roy", visits=1)
    zelty["down"] = True
    r = scan("FT-FFF666", oid=6)
    check(f"Zelty busy: the card is read all the same ({r.status_code})", r.status_code == 200 and r.json()["zelty_customer_id"] is None)
    zelty["down"] = False
    ring(6, price=1800, customer=None)
    check("…and the visit is counted at the order's end, Zelty's customer missing",
          db.customers.find_one({"id": "c6"})["visits"] == 2 and db.pos_tickets.find_one({"ticket_id": "6"})["status"] == "matched")

    # ---------------------------------------------------------------- the reward
    closed()
    print("\nThe reward, not set by the owner yet")
    d = scan("FT-BBB222", oid=10).json()
    check(f"a reward is waiting: said, no amount ({d['reward']})", d["reward"]["state"] == "manual" and d["reward"]["name"] == "Un burger offert" and not d["reward"].get("cents"))
    print("\nThe owner sets « Récompense à la caisse »")
    check("a manager cannot", http("PUT", U + "/reward", bearer=MAN, json={"on": True, "value_eur": 10}).status_code == 403)
    for v in (0, -1, 1001, "abc", None):
        check(f"value {v!r} refused", http("PUT", U + "/reward", bearer=OWN, json={"on": True, "value_eur": v}).status_code == 400)
    r = http("PUT", U + "/reward", bearer=OWN, json={"on": True, "value_eur": 10, "label": "Burger fidélité"})
    check(f"10 € accepted for Zelty ({r.status_code})", r.status_code == 200 and r.json()["reward"]["on"] is True)

    d = scan("FT-BBB222", oid=10).json()
    check(f"now 10 € to take off ({d['reward']})", d["reward"]["state"] == "ready" and d["reward"]["cents"] == 1000)
    check("…never more than the order", scan("FT-BBB222", oid=10, total=600).json()["reward"]["cents"] == 600)
    check("…a client without a reward: none", scan("FT-AAA111", oid=11).json()["reward"]["state"] == "none")
    check("…reading a card takes nothing", db.rewards_earned.find_one({"customer_id": "c2"})["status"] == "pending")

    RW = "/api/pos/zelty/till/reward"

    def say(oid, applied, till=None, cents=1000, total=2500):
        return http("POST", RW, till=till or TILL, json={"order_id": oid, "applied": applied, "cents": cents, "total_cents": total})

    closed()
    print("\nApplied on the till, then the order ends")
    scan("FT-BBB222", oid=10)
    check("for an order nobody scanned → 404", say(999, True).status_code == 404)
    check("another business's iPad cannot touch it", say(10, True, till=TILL3).status_code == 404)
    r = say(10, True)
    check(f"accepted: 10 € ({r.status_code} {r.text[:80]})", r.status_code == 200 and r.json()["cents"] == 1000)
    check("…still the client's until the order ends", db.rewards_earned.find_one({"customer_id": "c2"})["status"] == "pending")
    d = scan("FT-BBB222", oid=12).json()
    check(f"…but reserved: a second till cannot take it too ({d['reward']['state']})", d["reward"]["state"] == "held")
    check("…not even by asking", say(12, True).status_code == 409)
    d = scan("FT-BBB222", oid=10).json()
    check(f"…the same order read again: applied ({d['reward']['state']})", d["reward"]["state"] == "applied")
    Z2 = d["zelty_customer_id"]
    ring(10, price=1500, customer={"id": Z2, "remote_id": "FT-BBB222"})
    t = db.pos_tickets.find_one({"tenant_id": "t1", "ticket_id": "10"})
    check(f"the order ends: one visit at 15 € ({t['status']})", t["status"] == "matched" and db.customers.find_one({"id": "c2"})["visits"] == 7)
    check(f"…the reward handed over, 10 € ({t.get('reward_state')} {t.get('reward_eur')} {t.get('reward_reason')})", t.get("reward_state") == "redeemed" and t.get("reward_eur") == 10.0
          and db.rewards_earned.find_one({"customer_id": "c2"})["status"] == "redeemed")
    rr = db.rewards_redeemed.find_one({"customer_id": "c2"})
    check(f"…written in the history with its value ({rr and rr.get('reward_value_eur')})", rr and rr["reward_value_eur"] == 10.0 and rr["reward_name"] == "Burger fidélité")
    check("…at once: with the visit counted, the next order sees no reward", scan("FT-BBB222", oid=13).json()["reward"]["state"] == "none")
    ring(10, price=1500, customer={"id": Z2, "remote_id": "FT-BBB222"})
    check("the same order twice → one visit, one reward", db.customers.find_one({"id": "c2"})["visits"] == 7 and db.rewards_redeemed.count_documents({"customer_id": "c2"}) == 1)
    r = scan("FT-BBB222", oid=10)
    check(f"a finished order is not read again ({code_of(r)})", r.status_code == 409 and code_of(r) == "order_done")
    check("…nor given a reward", say(10, True).status_code == 409)

    print("\n« Garder pour plus tard »")
    scan("FT-CCC333", oid=20); say(20, True)
    r = say(20, False)
    check(f"accepted ({r.status_code})", r.status_code == 200 and r.json()["cents"] == 0)
    check("…no longer reserved", not (db.customers.find_one({"id": "c3"}).get("reward_hold") or {}).get("id"))
    d = scan("FT-CCC333", oid=20).json()
    check(f"…the same order remembers the choice ({d['reward']['state']})", d["reward"]["state"] == "kept")
    ring(20, price=2500, customer=None)
    check("the order ends: the visit counted, the reward still there", db.customers.find_one({"id": "c3"})["visits"] == 7
          and db.rewards_earned.find_one({"customer_id": "c3"})["status"] == "pending" and not db.pos_tickets.find_one({"ticket_id": "20"}).get("reward_state"))
    scan("FT-CCC333", oid=21); say(21, True); say(21, False); say(21, True)
    ring(21, price=1500, customer=None)
    check("kept, then taken after all → handed over once", db.rewards_redeemed.count_documents({"customer_id": "c3"}) == 1)

    closed()
    print("\nThe wrong card first")
    scan("FT-DDD444", oid=30); say(30, True)
    r = scan("FT-AAA111", oid=30)
    check(f"a reward is on the order: it comes off first ({code_of(r)})", r.status_code == 409 and code_of(r) == "reward_on_order")
    check("…nothing moved: still the first card's order, its reward still reserved",
          db.pos_order_cards.find_one({"order_id": "30"})["customer_id"] == "c4" and (db.customers.find_one({"id": "c4"}).get("reward_hold") or {}).get("id"))
    say(30, False)
    d = scan("FT-AAA111", oid=30).json()
    before = db.customers.find_one({"id": "c1"})["visits"]
    check("another card on the same order takes its place", d["customer"]["first_name"] == "Inès")
    check("…the first one's reward is free again", not (db.customers.find_one({"id": "c4"}).get("reward_hold") or {}).get("id"))
    ring(30, price=2500, customer=None)
    check("the visit goes to the last card, no reward taken", db.customers.find_one({"id": "c1"})["visits"] == before + 1
          and db.customers.find_one({"id": "c4"})["visits"] == 6 and db.rewards_earned.find_one({"customer_id": "c4"})["status"] == "pending")
    scan("FT-AAA111", oid=31)
    ring(31, price=900, customer={"id": 4444, "remote_id": "FT-DDD444"})
    check("the customer Zelty says at the end wins over an older scan", db.pos_tickets.find_one({"ticket_id": "31"})["customer_id"] == "c4")

    closed()
    print("\nOrders that do not end well")
    n4 = db.customers.find_one({"id": "c4"})["visits"]
    scan("FT-DDD444", oid=40); say(40, True)
    ring(40, price=2500, customer=None, status=192)
    check("cancelled → the reward is free at once, for another order",
          not (db.customers.find_one({"id": "c4"}).get("reward_hold") or {}).get("id") and scan("FT-DDD444", oid=400).json()["reward"]["state"] == "ready")
    closed(); scan("FT-DDD444", oid=401); say(401, True)
    check("cancelled → no visit, the reward stays", db.customers.find_one({"id": "c4"})["visits"] == n4 and db.rewards_earned.find_one({"customer_id": "c4"})["status"] == "pending")
    db.customers.update_one({"id": "c4"}, {"$set": {"reward_hold.until": now - dt.timedelta(minutes=1)}})
    closed()
    check("never finished → the reservation ends alone", scan("FT-DDD444", oid=41).json()["reward"]["state"] == "ready")
    scan("FT-DDD444", oid=42); say(42, True)
    db.rewards_earned.update_many({"customer_id": "c4"}, {"$set": {"status": "redeemed"}})     # taken at the counter meanwhile
    ring(42, price=1500, customer=None)
    t = db.pos_tickets.find_one({"ticket_id": "42"})
    check(f"the reward gone meanwhile → the visit counts, the refusal is on the ticket ({t.get('reward_state')}/{t.get('reward_reason')})",
          t["status"] == "matched" and t.get("reward_state") == "refused")
    r = http("GET", "/api/owner/pos", bearer=OWN).json()["connections"][0]["reward"]
    check(f"…counted for the owner ({r})", r["refused_today"] >= 1 and r["redeemed_today"] >= 1)

    print("\nWhat the iPad says is never believed on the amount")
    card("c7", "t1", "FT-777777", "Lou", visits=6, visits_at_last_redemption=5); banked("c7")
    scan("FT-777777", oid=50)
    check("99999 cents asked → still 10 €", say(50, True, cents=999900).json()["cents"] == 1000)
    ring(50, price=1500, customer=None)
    check("…10 € in the history", db.rewards_redeemed.find_one({"customer_id": "c7"})["reward_value_eur"] == 10.0)
    card("c8", "t1", "FT-888888", "Sam", visits=1)
    scan("FT-888888", oid=51)
    check("a client without a reward: « applied » refused", say(51, True).status_code == 409)

    # ---------------------------------------------------------------- the pentest of 2026-12-10
    print("\nOne reward, two discounts (pentest 1)")
    card("p1", "t1", "FT-F10001", "Paul", visits=6, visits_at_last_redemption=5); banked("p1")
    scan("FT-F10001", oid=801); say(801, True)
    until = db.customers.find_one({"id": "p1"})["reward_hold"]["until"]
    until = until if until.tzinfo else until.replace(tzinfo=dt.timezone.utc)
    left = (until - dt.datetime.now(dt.timezone.utc)).total_seconds() / 3600
    check(f"reserved for a long meal, not 20 minutes ({left:.1f} h)", 5.9 < left <= 6.01)
    db.customers.update_one({"id": "p1"}, {"$set": {"reward_hold.until": until - dt.timedelta(hours=5)}})      # five hours later
    check("five hours later, another order cannot take it", scan("FT-F10001", oid=802).json()["reward"]["state"] == "held" and say(802, True).status_code == 409)
    ring(801, price=1500, customer=None); ring(802, price=1500, customer=None)
    check("both orders end: one reward, by the first", [db.pos_tickets.find_one({"ticket_id": o}).get("reward_state") for o in ("801", "802")] == ["redeemed", None]
          and db.rewards_redeemed.count_documents({"customer_id": "p1"}) == 1)
    check("…and the reservation is gone", not (db.customers.find_one({"id": "p1"}).get("reward_hold") or {}).get("id"))

    print("\nThe client changed on the till after the discount (pentest 2)")
    card("p2", "t1", "FT-F20002", "Rita", visits=6, visits_at_last_redemption=5); banked("p2")
    card("p3", "t1", "FT-F30003", "Bob", visits=1)
    scan("FT-F20002", oid=810); say(810, True)
    ring(810, price=1500, customer={"id": 9, "remote_id": "FT-F30003"})
    t = db.pos_tickets.find_one({"ticket_id": "810"})
    check("the visit is the other client's", t["customer_id"] == "p3" and db.customers.find_one({"id": "p3"})["visits"] == 2 and db.customers.find_one({"id": "p2"})["visits"] == 6)
    check(f"the discount was given: the reward it came from is used ({t.get('reward_state')})", t.get("reward_state") == "redeemed" and t.get("reward_customer_id") == "p2"
          and db.rewards_earned.find_one({"customer_id": "p2"})["status"] == "redeemed")
    ring(810, price=1500, customer={"id": 9, "remote_id": "FT-F30003"})
    scan("FT-F20002", oid=811)
    check("…once, and never again", db.rewards_redeemed.count_documents({"customer_id": "p2"}) == 1 and say(811, True).status_code == 409)
    card("p4", "t1", "FT-F40004", "Eva", visits=6, visits_at_last_redemption=5); banked("p4")
    scan("FT-F40004", oid=812); say(812, True); say(812, False)
    ring(812, price=1500, customer={"id": 9, "remote_id": "FT-F30003"})
    check("taken off on the page before: the reward stays", db.rewards_earned.find_one({"customer_id": "p4"})["status"] == "pending")

    print("\nOne card on everybody's orders (pentest 3)")
    card("p5", "t1", "FT-F50005", "Cheat", visits=1)
    got = [scan("FT-F50005", oid=900 + i).status_code for i in range(8)]
    check(f"at most 2 orders open at once ({got})", got == [200] * 2 + [409] * 6)
    r = scan("FT-F50005", oid=950)
    check(f"…said plainly ({code_of(r)})", code_of(r) == "too_many_open")
    check("…an order it is already on is read again", scan("FT-F50005", oid=900).status_code == 200)
    check("…another client is not stopped", scan("FT-F30003", oid=951).status_code == 200)
    ring(900, price=1000, customer=None)
    check("one ends → one more", scan("FT-F50005", oid=952).status_code == 200 and scan("FT-F50005", oid=953).status_code == 409)
    ring(901, price=1000, customer=None, status=192)
    check("one is cancelled → one more", scan("FT-F50005", oid=954).status_code == 200)
    db.pos_order_cards.update_many({"customer_id": "p5"}, {"$set": {"at": now - dt.timedelta(hours=7)}})
    check("forgotten orders stop counting", scan("FT-F50005", oid=955).status_code == 200)

    card("p6", "t1", "FT-F60006", "Daily", visits=0)
    for i in range(5):
        ring(1000 + i, price=1000, customer={"id": 66, "remote_id": "FT-F60006"})
    seen = [(t["status"], t.get("reason")) for t in db.pos_tickets.find({"customer_id": "p6"})]
    check(f"5 visits in a day are counted ({db.customers.find_one({'id': 'p6'})['visits']} {seen})", db.customers.find_one({"id": "p6"})["visits"] == 5)
    r = scan("FT-F60006", oid=1005)
    check(f"the 6th is refused on the page ({code_of(r)})", r.status_code == 409 and code_of(r) == "too_many_today")
    ring(1005, price=1000, customer={"id": 66, "remote_id": "FT-F60006"})
    t = db.pos_tickets.find_one({"ticket_id": "1005"})
    check(f"…and at the order's end, when the till's own list was used ({t['status']}/{t.get('reason')})", t["status"] == "not_applied" and t.get("reason") == "too_many_today"
          and db.customers.find_one({"id": "p6"})["visits"] == 5)
    db.pos_tickets.update_many({"customer_id": "p6", "status": "matched"}, {"$set": {"at": now - dt.timedelta(days=1)}})
    check("the next day it is counted again", scan("FT-F60006", oid=1006).status_code == 200)

    print("\nA points card")
    db.card_templates.update_one({"tenant_id": "t3"}, {"$set": {"programme": "points_euro", "reward_points": 100,
                                                               "reward_description": "Café offert", "points_mode": "per_euro"}})
    from features import loyalty_card as LC
    tpl3 = db.card_templates.find_one({"tenant_id": "t3"})
    check("(the fixture is a points card)", LC._is_points(LC._programme(tpl3)))
    http("PUT", f"/api/owner/pos/connections/{C3}/reward", bearer=OWN3, json={"on": True, "value_eur": 3})
    db.customers.update_one({"id": "cx"}, {"$set": {"points": 120}})
    r = scan("FT-EEE999", oid=60, till=TILL3, rid=120)
    check(f"120 points, a 100-point reward → ready ({r.json().get('reward')})", r.status_code == 200 and r.json()["reward"]["state"] == "ready" and r.json()["reward"]["cents"] == 300)

    closed()
    print("\nUnplugged")
    r = http("DELETE", U + "/tills/" + rows[0]["id"], bearer=OWN3)
    check(f"another business cannot remove the iPad ({r.status_code})", r.status_code == 404)
    db.tenants.update_one({"id": "t1"}, {"$set": {"suspended_at": now}})
    check("a suspended business → its iPads stop", scan("FT-AAA111", oid=70).status_code == 403)
    db.tenants.update_one({"id": "t1"}, {"$unset": {"suspended_at": ""}})
    os.environ["VERCEL"] = "1"
    check("Zelty switched off on Vercel → 404", scan("FT-AAA111", oid=70).status_code == 404)
    os.environ.pop("VERCEL")
    check("the owner removes the iPad", http("DELETE", U + "/tills/" + rows[0]["id"], bearer=OWN).status_code == 200)
    check("…it is out at once", scan("FT-AAA111", oid=70).status_code == 401)
    check("…and off the list", http("GET", U + "/tills", bearer=OWN).json()["tills"] == [])
    http("DELETE", f"/api/owner/pos/connections/{C3}", bearer=OWN3)
    check("Zelty disconnected → its iPads are out", scan("FT-EEE999", oid=71, till=TILL3, rid=120).status_code == 401)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
