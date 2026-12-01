"""
SumUp Solo « Payer avec FidClic » (features/pos_pay.py) through the real HTTP
endpoints and the database (mongomock). SumUp's answers are played by a
fake; nothing leaves the laptop.

The flow: the till scans the card in FidClic, types or picks the amount, the
cashier CHOOSES the offer / reward (nothing preselected), FidClic sends what is
left to the Solo; the visit, its points and the reward are written only when
SumUp itself says the payment went through — never on the word of the
callback's body, never at an amount other than the one sent.

Covers: connecting with a SumUp API key (owner only, sealed, one account → one
business), pairing a Solo to a store, the till's list of terminals per store,
the quote (offer %, fixed, card reward by catalogue price or typed, refusals),
sending (cents, affiliate, unguessable return link, one payment per terminal,
the reward held), the answer (wrong link, body lies, amount differs, failed,
cancelled), the visit written once (callback replayed, poll + callback race),
another shop's payment (IDOR), the tick (no answer, expired, retry), the
nightly list (the Solo sale not counted twice, its refund cancels the visit)
and the frame skipping the card sync for SumUp.

Run: cd api && /usr/local/bin/python3 tests/test_pos_solo_pay.py
"""
import asyncio
import datetime as dt
import json
import os
import sys
from urllib.parse import parse_qs, urlsplit

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_SEED"] = "1"
os.environ.update(SUMUP_CLIENT_ID="cc_classic_TEST", SUMUP_CLIENT_SECRET="cc_sk_classic_SECRET",
                  SUMUP_AFFILIATE_APP_ID="com.fidclic.app", SUMUP_AFFILIATE_KEY="sup_afk_TEST",
                  SUMUP_CALLBACK_BASE="https://app.fidclic.com")
os.environ.pop("SUMUP_API_BASE", None)

import services.email_check as EC  # noqa: E402

EC.domain_receives_mail = lambda d: None

with mongomock.patch(servers=(("localhost", 27017),)):
    import server
    import auth
    import httpx
    from features import pos_connectors as P
    from features import pos_pay as PAY
    from features import merchant_api as M
    from services.pos import sumup as SU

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

    # ---- SumUp, played by a fake ----------------------------------------
    su = {"keys": {"sup_sk_GOOD1": "MCODE1", "sup_sk_GOOD2": "MCODE2", "sup_sk_GOOD1b": "MCODE1"},
          "readers": {}, "pending_codes": {"ABCD1234": "solo", "VIRT5678": "virtual-solo", "SECOND99": "solo"},
          "checkouts": [], "txs": {}, "states": {}, "terminated": [], "history": [], "busy": set(), "offline": set(),
          "calls": [], "n": 0}

    def merchant_of(token):
        return su["keys"].get(token)

    def fake_http(method, path, token=None, json=None, params=None, form=None):
        su["calls"].append({"method": method, "path": path, "token": token, "json": json, "params": params})
        mc = merchant_of(token)
        if path == "/v0.1/me":
            return (200, {"merchant_profile": {"merchant_code": mc, "company_name": f"Shop {mc}",
                                               "doing_business_as": {"business_name": f"Burger {mc}"}}}) if mc else (401, {"error_code": "NOT_AUTHORIZED"})
        if not mc:
            return 401, {"error_code": "NOT_AUTHORIZED"}
        if f"/merchants/{mc}/" not in path + "/":
            return 403, {"error_code": "FORBIDDEN"}
        if path.endswith("/readers") and method == "POST":
            model = su["pending_codes"].pop((json or {}).get("pairing_code"), None)
            if not model:
                return 404, {"errors": {"type": "NOT_FOUND", "detail": "no pending reader"}}
            su["n"] += 1
            rid = f"rdr_{mc}{su['n']:04d}"
            su["readers"][rid] = {"id": rid, "name": json["name"], "status": "paired", "device": {"identifier": "D" + rid, "model": model}, "mc": mc}
            return 201, su["readers"][rid]
        if path.endswith("/readers") and method == "GET":
            return 200, {"items": [r for r in su["readers"].values() if r["mc"] == mc]}
        if "/readers/" in path and method == "DELETE":
            rid = path.rsplit("/", 1)[1]
            return (204, {}) if su["readers"].pop(rid, None) else (404, {"errors": {"type": "NOT_FOUND"}})
        if path.endswith("/checkout") and method == "POST":
            rid = path.split("/readers/")[1].split("/")[0]
            if rid not in su["readers"] or su["readers"][rid]["mc"] != mc:
                return 404, {"errors": {"type": "NOT_FOUND"}}
            if rid in su["offline"]:
                return 422, {"errors": {"type": "READER_OFFLINE", "detail": "The device is offline."}}
            if rid in su["busy"]:
                return 422, {"errors": {"type": "READER_BUSY", "detail": "There is a pending checkout for the device."}}
            su["n"] += 1
            ct, ck = f"CT-{su['n']}", f"chk_{su['n']}"
            su["checkouts"].append({"reader": rid, "json": json, "ct": ct, "ck": ck, "mc": mc})
            su["states"][ck] = {"status": "pending", "client_transaction_id": ct}
            return 201, {"data": {"checkout_id": ck, "client_transaction_id": ct}}
        if path.endswith("/terminate"):
            su["terminated"].append(path.split("/readers/")[1].split("/")[0])
            return 202, {}
        if "/checkout/" in path and method == "GET":
            ck = path.rsplit("/", 1)[1]
            st = su["states"].get(ck)
            return (200, {"data": st}) if st else (404, {"errors": {"type": "NOT_FOUND"}})
        if path.endswith("/transactions/history"):
            return 200, {"items": list(su["history"]), "links": []}
        if path.endswith("/transactions") and method == "GET":
            q = params or {}
            t = su["txs"].get(q.get("client_transaction_id")) if q.get("client_transaction_id") else \
                next((x for x in su["txs"].values() if x["id"] == q.get("id")), None)
            return (200, t) if t else (404, {"error_code": "NOT_FOUND"})
        return 404, {}

    SU.SumUpAdapter.http = staticmethod(fake_http)

    def paid(ck, amount, status="SUCCESSFUL", tid=None, currency="EUR", mc="MCODE1"):
        """The customer paid on the Solo: SumUp now knows the transaction."""
        ct = next(c["ct"] for c in su["checkouts"] if c["ck"] == ck)
        tid = tid or "TX-" + ck
        su["txs"][ct] = {"id": tid, "transaction_code": "TC" + tid, "amount": amount, "currency": currency, "status": status,
                         "merchant_code": mc, "client_transaction_id": ct, "timestamp": "2026-11-30T10:00:00Z"}
        su["states"][ck] = {"status": "successful" if status == "SUCCESSFUL" else "failed", "client_transaction_id": ct}
        return tid

    def last_checkout():
        return su["checkouts"][-1]

    def ring(pid, t, body=None):
        """SumUp calls the return_url (its body is never believed)."""
        return http("POST", f"/api/pos/sumup/solo/{pid}?t={t}", content=json.dumps(body or {}).encode(),
                    headers={"content-type": "application/json"})

    def link_of(chk):
        u = urlsplit(chk["json"]["return_url"])
        return u.path.rsplit("/", 1)[1], parse_qs(u.query)["t"][0]

    # ---- businesses -------------------------------------------------------
    now = dt.datetime.now(dt.timezone.utc)
    db.tenants.insert_many([
        {"id": "t1", "slug": "burger", "name": "Burger Lumière", "plan": "vip", "subscription_status": "active", "created_at": now,
         "branches": [{"id": "main", "name": "Centre"}, {"id": "b2", "name": "Nord"}]},
        {"id": "t2", "slug": "boul", "name": "Boulangerie", "plan": "silver", "subscription_status": "active", "created_at": now},
        {"id": "t3", "slug": "cafe", "name": "Café", "plan": "vip", "subscription_status": "active", "created_at": now},
    ])
    db.card_templates.insert_many([
        {"tenant_id": "t1", "programme": "stamps", "reward_threshold_stamps": 3, "visits_per_stamp": 1, "reward_description": "Frites offertes"},
        {"tenant_id": "t3", "programme": "stamps", "reward_threshold_stamps": 3, "visits_per_stamp": 1}])
    db.tenant_catalog.insert_one({"tenant_id": "t1", "items": [{"id": "burger", "name": "Burger", "price": 12.0},
                                                               {"id": "frites", "name": "Frites", "price": 3.5}]})
    db.users.insert_many([{"email": "o@burger.fr", "role": "business_owner", "tenant_id": "t1"},
                          {"email": "s@burger.fr", "role": "staff", "tenant_id": "t1", "branch_ids": ["main"]},
                          {"email": "n@burger.fr", "role": "staff", "tenant_id": "t1", "branch_ids": ["b2"]},
                          {"email": "m@burger.fr", "role": "manager", "tenant_id": "t1", "branch_ids": ["main"]},
                          {"email": "o@boul.fr", "role": "business_owner", "tenant_id": "t2"},
                          {"email": "o@cafe.fr", "role": "business_owner", "tenant_id": "t3"}])
    tok = lambda e, r, t: auth.create_access_token({"sub": e, "role": r, "tenant_id": t})  # noqa: E731
    OWN, STAFF, NORD, MAN = tok("o@burger.fr", "business_owner", "t1"), tok("s@burger.fr", "staff", "t1"), \
        tok("n@burger.fr", "staff", "t1"), tok("m@burger.fr", "manager", "t1")
    OWN2, OWN3 = tok("o@boul.fr", "business_owner", "t2"), tok("o@cafe.fr", "business_owner", "t3")
    db.customers.insert_many([
        # Inès: 3 visits on a 3-tampon card → her reward is waiting
        {"id": "c1", "tenant_id": "t1", "barcode_id": "FT-AAA111", "name": "Inès Fontaine", "visits": 3, "points": 0,
         "visits_at_last_redemption": 0, "total_amount_paid": 30, "created_at": now, "branch_id": "main"},
        {"id": "c2", "tenant_id": "t1", "barcode_id": "FT-BBB222", "name": "Malik", "visits": 0, "points": 0, "total_amount_paid": 0,
         "created_at": now, "branch_id": "main"},
        # Zoé: 2 visits — this visit fills her card: the reward is for the NEXT one
        {"id": "c3", "tenant_id": "t1", "barcode_id": "FT-CCC333", "name": "Zoé", "visits": 2, "points": 0, "visits_at_last_redemption": 0,
         "total_amount_paid": 0, "created_at": now, "branch_id": "main"},
        {"id": "cdel", "tenant_id": "t1", "barcode_id": "FT-DEL000", "name": "Parti", "visits": 0, "points": 0, "created_at": now, "deleted_at": now},
        {"id": "cx", "tenant_id": "t3", "barcode_id": "FT-XXX999", "name": "Autre", "visits": 3, "points": 0, "created_at": now},
    ])
    # an offer sent to Malik: -10 %
    db.campaigns.insert_one({"id": "off10", "tenant_id": "t1", "status": "sent", "kind": "offre", "name": "-10 % ce mois-ci",
                             "recipient_ids": ["c2", "c1"], "sent_at": now - dt.timedelta(days=1),
                             "offer": {"discount_type": "percent", "discount_value": 10, "all_day": True,
                                       "start_date": (now - dt.timedelta(days=1)).date().isoformat(),
                                       "end_date": (now + dt.timedelta(days=6)).date().isoformat()}})

    def visits(cid):
        return db.visits.count_documents({"customer_id": cid})

    print("\nConnecting SumUp with an API key")
    r = http("POST", "/api/owner/pos/sumup/connect-key", bearer=MAN, json={"api_key": "sup_sk_GOOD1"})
    check("a manager cannot connect (owner only)", r.status_code == 403)
    r = http("POST", "/api/owner/pos/sumup/connect-key", bearer=OWN2, json={"api_key": "sup_sk_GOOD2"})
    check("a plan without « API & Intégrations » → 403", r.status_code == 403)
    r = http("POST", "/api/owner/pos/sumup/connect-key", bearer=OWN, json={"api_key": "sup_sk_WRONG"})
    check("a key SumUp does not know → 400, nothing linked", r.status_code == 400 and db.pos_connections.count_documents({}) == 0)
    r = http("POST", "/api/owner/pos/sumup/connect-key", bearer=OWN, json={"api_key": "sup sk <script>"})
    check("a key with odd characters → 400 before calling SumUp", r.status_code == 400)
    r = http("POST", "/api/owner/pos/square/connect-key", bearer=OWN, json={"api_key": "sup_sk_GOOD1"})
    check("Square has no key connect → 409", r.status_code == 409)
    r = http("POST", "/api/owner/pos/sumup/connect-key", bearer=OWN, json={"api_key": "sup_sk_GOOD1"})
    conn = db.pos_connections.find_one({"tenant_id": "t1", "provider": "sumup"}, {"_id": 0})
    check("a good key → connected to SumUp account MCODE1", r.status_code == 200 and conn and conn["status"] == "connected" and conn["merchant_id"] == "MCODE1")
    check("the key is sealed, never in clear in the database", "sup_sk_GOOD1" not in json.dumps(db.pos_connections.find_one({}, {"_id": 0}), default=str))
    check("…and never on the page", "sup_sk_GOOD1" not in http("GET", "/api/owner/pos", bearer=OWN).text)
    r = http("POST", "/api/owner/pos/sumup/connect-key", bearer=OWN3, json={"api_key": "sup_sk_GOOD1b"})
    check("the same SumUp account for another business → 409", r.status_code == 409 and db.pos_connections.count_documents({"tenant_id": "t3"}) == 0)
    page = http("GET", "/api/owner/pos", bearer=OWN).json()
    sp = next(p for p in page["providers"] if p["name"] == "sumup")
    check("the page says SumUp takes a key and drives a terminal", sp["key_connect"] and sp["terminal"] and sp["pay_ready"])
    CID = conn["id"]

    print("\nThe frame and SumUp")
    calls0 = len(su["calls"])
    check("no card sync for SumUp (no customers there)", P.sync_customers(CID) == 0 and not any("customer" in c["path"] for c in su["calls"][calls0:]))
    P.run_due(now)
    check("a key never expires: the tick does not try to refresh it", not any(c["path"] == "/token" for c in su["calls"]))

    print("\nPairing a Solo")
    R = f"/api/owner/pos/connections/{CID}/readers"
    check("staff cannot pair", http("POST", R, bearer=STAFF, json={"pairing_code": "ABCD1234", "name": "Comptoir", "branch_id": "main"}).status_code == 403)
    check("another business cannot pair on this connection → 404",
          http("POST", R, bearer=OWN3, json={"pairing_code": "ABCD1234", "name": "X"}).status_code == 404)
    check("an unknown store → 400", http("POST", R, bearer=OWN, json={"pairing_code": "ABCD1234", "name": "X", "branch_id": "nope"}).status_code == 400)
    r = http("POST", R, bearer=OWN, json={"pairing_code": "WRONG000", "name": "X", "branch_id": "main"})
    check("a code the Solo never showed → 400 in plain words", r.status_code == 400 and "code" in r.text.lower())
    r = http("POST", R, bearer=OWN, json={"pairing_code": "abcd1234", "name": "Comptoir <b>", "branch_id": "main"})
    check("paired to Centre", r.status_code == 201 and r.json()["reader"]["branch_id"] == "main")
    RID = r.json()["reader"]["id"]
    r = http("POST", R, bearer=OWN, json={"pairing_code": "SECOND99", "name": "Nord", "branch_id": "b2"})
    RID2 = r.json()["reader"]["id"]
    conn = db.pos_connections.find_one({"id": CID}, {"_id": 0})
    check("both kept on the connection", {x["id"] for x in conn["readers"]} == {RID, RID2})
    t = http("GET", "/api/owner/pos/terminals", bearer=STAFF).json()
    check("the Centre staff sees the Centre terminal only", [x["id"] for x in t["terminals"]] == [RID] and t["ready"])
    t = http("GET", "/api/owner/pos/terminals", bearer=OWN).json()
    check("the owner sees both", {x["id"] for x in t["terminals"]} == {RID, RID2})
    check("another business sees none", http("GET", "/api/owner/pos/terminals", bearer=OWN3).json()["terminals"] == [])
    r = http("PUT", f"{R}/{RID2}", bearer=OWN, json={"branch_id": "nope"})
    check("moving a terminal to an unknown store → 400", r.status_code == 400)

    print("\nThe quote (what the Solo will ask)")
    Q = "/api/owner/pos/pay/quote"

    def quote(bearer=STAFF, **kw):
        body = {"reader_id": RID, "barcode_id": "FT-BBB222", "amount_paid": 20.0, "amount_manual": True, **kw}
        return http("POST", Q, bearer=bearer, json=body)

    r = quote()
    check("nothing chosen → the whole amount (nothing is preselected)", r.status_code == 200 and r.json()["net"] == 20.0 and r.json()["discount"] == 0)
    r = quote(apply="offer:off10")
    check("the -10 % offer → 18,00 € on the Solo", r.json()["net"] == 18.0 and r.json()["discount"] == 2.0)
    r = quote(amount_manual=False, items=[{"item_id": "burger", "qty": 2, "price": 0.01}])
    check("picked items: the catalogue's prices, never the browser's (2 × 12 € = 24 €)", r.json()["gross"] == 24.0)
    r = quote(barcode_id="FT-AAA111", apply="card", reward_item_id="frites")
    check("the card reward, a free product: its catalogue price comes off (20 − 3,50)", r.json()["net"] == 16.5 and r.json()["reward_value"] == 3.5)
    r = quote(barcode_id="FT-AAA111", apply="card", reward_value=4)
    check("…or the value the cashier types", r.json()["net"] == 16.0)
    r = quote(barcode_id="FT-AAA111", apply="card")
    check("the card reward with no value → 400 (the Solo would charge it in full)", r.status_code == 400)
    for bad in (-3, 0, "abc", "NaN", 1e9):
        r = quote(barcode_id="FT-AAA111", apply="card", reward_value=bad)
        check(f"reward value {bad!r} → 400", r.status_code in (400, 422))
    r = quote(barcode_id="FT-AAA111", apply="card", reward_value=20)
    check("a reward worth the whole amount → nothing to charge: 400, record the visit without the Solo", r.status_code == 400)
    r = quote(barcode_id="FT-AAA111", apply="card", reward_value=50)
    check("…worth more than the amount → the same (never a negative charge)", r.status_code == 400)
    r = quote(apply="card", reward_value=3)
    check("Malik has no reward → 409", r.status_code == 409)
    r = quote(barcode_id="FT-CCC333", apply="card", reward_value=3)
    check("this visit fills Zoé's card: her reward is for the NEXT visit → 409", r.status_code == 409)
    r = quote(apply="offer:not-mine")
    check("an offer that is not his → 409", r.status_code == 409)
    r = quote(apply="defi:nope")
    check("an unknown défi reward → 409", r.status_code == 409)
    r = quote(apply="card; drop")
    check("a made-up choice → 409", r.status_code in (400, 409))
    check("a deleted card → 410", quote(barcode_id="FT-DEL000").status_code == 410)
    check("another business's card → 404", quote(barcode_id="FT-XXX999").status_code == 404)
    for bad in (-1, 0, 100001, "x"):
        check(f"amount {bad!r} → refused", quote(amount_paid=bad).status_code in (400, 422))
    check("Nord's staff cannot use Centre's terminal → 403", quote(bearer=NORD).status_code == 403)
    check("an unknown terminal → 404", quote(reader_id="rdr_nope0000").status_code == 404)
    check("another business cannot use this terminal → 404", http("POST", Q, bearer=OWN3, json={
        "reader_id": RID, "barcode_id": "FT-XXX999", "amount_paid": 5, "amount_manual": True}).status_code == 404)
    check("no login → 401", http("POST", Q, json={"reader_id": RID, "barcode_id": "FT-BBB222", "amount_paid": 5}).status_code in (401, 403))
    check("a quote writes nothing", visits("c2") == 0 and db.pos_payments.count_documents({}) == 0 and not su["checkouts"])

    print("\nSending the amount to the Solo")
    PAYU = "/api/owner/pos/pay"

    def pay(bearer=STAFF, **kw):
        body = {"reader_id": RID, "barcode_id": "FT-AAA111", "amount_paid": 20.0, "amount_manual": True,
                "apply": "card", "reward_item_id": "frites", "expected_net": 16.5, **kw}
        return http("POST", PAYU, bearer=bearer, json=body)

    r = pay(expected_net=20.0)
    check("the screen showed another amount than the server's → 409 with the right one, nothing sent",
          r.status_code == 409 and "16,50" in r.text and not su["checkouts"])
    r = pay()
    p1 = r.json().get("payment") or {}
    chk = last_checkout()
    check("sent: waiting for the card", r.status_code == 201 and p1.get("status") == "waiting" and p1.get("net") == 16.5)
    check("SumUp got 1650 cents, EUR, our affiliate key, our payment id", chk["json"]["total_amount"]["value"] == 1650
          and chk["json"]["affiliate"]["key"] == "sup_afk_TEST" and chk["json"]["affiliate"]["foreign_transaction_id"] == p1["id"])
    PID, T = link_of(chk)
    check("the answer comes back to an https link with a long secret", chk["json"]["return_url"].startswith("https://app.fidclic.com/api/pos/sumup/solo/")
          and PID == p1["id"] and len(T) >= 32)
    check("the secret is not stored in clear", T not in json.dumps(db.pos_payments.find_one({"id": PID}, {"_id": 0}), default=str))
    check("…nor shown to the till", T not in r.text)
    check("no visit yet (nothing paid)", visits("c1") == 0)
    check("Inès's reward is held while she pays", (db.customers.find_one({"id": "c1"}) or {}).get("reward_hold", {}).get("id"))
    r = pay(reader_id=RID, barcode_id="FT-BBB222", apply=None, reward_item_id=None, expected_net=20.0)
    check("a second payment on the same Solo while one waits → 409", r.status_code == 409 and len(su["checkouts"]) == 1)
    r = http("POST", "/api/owner/scan", bearer=STAFF, json={"barcode_id": "FT-AAA111", "amount_paid": 5, "apply": "card", "branch_id": "main"})
    check("…and her held reward cannot be used at the till meanwhile", (r.json().get("applied") or {}).get("ok") is False
          and db.rewards_redeemed.count_documents({"customer_id": "c1"}) == 0)
    db.visits.delete_many({"customer_id": "c1"})
    db.customers.update_one({"id": "c1"}, {"$set": {"visits": 3, "visits_at_last_redemption": 0, "total_amount_paid": 30}})

    print("\nThe answer")
    check("a wrong secret → 404, nothing changes", ring(PID, "x" * 43).status_code == 404
          and db.pos_payments.find_one({"id": PID})["status"] == "waiting")
    check("an unknown payment → 404", ring("pay_nope", T).status_code == 404)
    r = ring(PID, T, {"event_type": "solo.transaction.updated", "payload": {"client_transaction_id": chk["ct"], "status": "successful"}})
    check("the body says « successful » but SumUp does not know it yet → still waiting (the body is never believed)",
          r.status_code == 200 and db.pos_payments.find_one({"id": PID})["status"] == "waiting" and visits("c1") == 0)
    tid = paid(chk["ck"], 16.5)
    r = ring(PID, T, {"event_type": "solo.transaction.updated", "payload": {"client_transaction_id": chk["ct"], "status": "successful"}})
    p = db.pos_payments.find_one({"id": PID}, {"_id": 0})
    check("SumUp says SUCCESSFUL at 16,50 € → paid", p["status"] == "paid")
    v = db.visits.find_one({"customer_id": "c1"}, {"_id": 0}) or {}
    check("one visit, at what the card paid (16,50 €)", visits("c1") == 1 and v.get("amount_paid") == 16.5)
    check("…tagged SumUp with its transaction", v.get("external_id") == f"sumup:{tid}" and v.get("pos_provider") == "sumup")
    rr = db.rewards_redeemed.find_one({"customer_id": "c1"}, {"_id": 0}) or {}
    check("the reward is used, worth 3,50 €", rr.get("reward_value_eur") == 3.5)
    check("the hold is gone with it", not (db.customers.find_one({"id": "c1"}) or {}).get("reward_hold"))
    check("the sale is a matched SumUp ticket (the night check will not count it again)",
          db.pos_tickets.find_one({"tenant_id": "t1", "provider": "sumup", "ticket_id": tid}, {"_id": 0}).get("status") == "matched")
    ring(PID, T, {"payload": {"status": "successful"}})
    g = http("GET", f"{PAYU}/{PID}", bearer=STAFF).json()["payment"]
    check("the answer again (SumUp retries) → still one visit, one reward", visits("c1") == 1 and db.rewards_redeemed.count_documents({"customer_id": "c1"}) == 1)
    check("the till reads « paid » with the visit's summary", g["status"] == "paid" and g.get("result", {}).get("stamps_in_cycle") is not None)
    check("another business cannot read this payment → 404", http("GET", f"{PAYU}/{PID}", bearer=OWN3).status_code == 404)
    check("…nor cancel it → 404", http("POST", f"{PAYU}/{PID}/cancel", bearer=OWN3).status_code == 404)

    print("\nThe poll alone (no answer from SumUp, a till on localhost)")
    r = pay(barcode_id="FT-BBB222", apply="offer:off10", reward_item_id=None, expected_net=18.0)
    P2 = r.json()["payment"]["id"]
    chk2 = last_checkout()
    n0 = len(su["calls"])
    http("GET", f"{PAYU}/{P2}", bearer=STAFF)
    http("GET", f"{PAYU}/{P2}", bearer=STAFF)
    check("two polls within seconds → SumUp asked at most once", len([c for c in su["calls"][n0:] if "/transactions" in c["path"] or "/checkout/" in c["path"]]) <= 2)
    paid(chk2["ck"], 18.0)
    db.pos_payments.update_one({"id": P2}, {"$set": {"checked_at": now - dt.timedelta(minutes=1)}})
    g = http("GET", f"{PAYU}/{P2}", bearer=STAFF).json()["payment"]
    check("the poll finds it paid → the visit at 18,00 €, the offer used", g["status"] == "paid" and visits("c2") == 1
          and db.offer_uses.count_documents({"campaign_id": "off10", "customer_id": "c2"}) == 1)
    r = quote(apply="offer:off10")
    check("the offer is used: no longer offered → 409", r.status_code == 409)

    print("\nAn amount other than the one sent")
    db.customers.update_one({"id": "c2"}, {"$set": {"visits": 0}})
    r = pay(barcode_id="FT-BBB222", apply=None, reward_item_id=None, expected_net=20.0)
    P3 = r.json()["payment"]["id"]
    chk3 = last_checkout()
    paid(chk3["ck"], 2.0)
    _, T3 = link_of(chk3)
    ring(P3, T3)
    p3 = db.pos_payments.find_one({"id": P3}, {"_id": 0})
    check("SumUp says 2 € for a 20 € payment → « mismatch », no visit, the owner looks", p3["status"] == "mismatch" and visits("c2") == 1)

    print("\nDeclined / cancelled")
    r = pay()
    P4 = r.json()["payment"]["id"]
    chk4 = last_checkout()
    _, T4 = link_of(chk4)
    db.customers.update_one({"id": "c1"}, {"$set": {"visits": 6, "visits_at_last_redemption": 3}})
    r = pay(bearer=OWN, reader_id=RID2)
    check("her reward is held by the waiting payment: another Solo cannot take it → 409", r.status_code == 409 and "réserv" in r.text)
    su["states"][chk4["ck"]] = {"status": "failed", "client_transaction_id": chk4["ct"], "payment_failure_reason": "Carte refusée"}
    ring(P4, T4, {"payload": {"status": "failed"}})
    p4 = db.pos_payments.find_one({"id": P4}, {"_id": 0})
    check("declined → failed with SumUp's reason, no visit", p4["status"] == "failed" and "refus" in (p4.get("message") or "").lower()
          and visits("c1") == 1)
    check("…her reward is free again", not (db.customers.find_one({"id": "c1"}) or {}).get("reward_hold"))
    r = pay()
    P5 = r.json()["payment"]["id"]
    chk5 = last_checkout()
    r = http("POST", f"{PAYU}/{P5}/cancel", bearer=STAFF)
    check("« Annuler » stops the Solo", RID in su["terminated"] and r.status_code == 200)
    su["states"][chk5["ck"]] = {"status": "cancelled", "client_transaction_id": chk5["ct"]}
    db.pos_payments.update_one({"id": P5}, {"$set": {"checked_at": now - dt.timedelta(minutes=1)}})
    g = http("GET", f"{PAYU}/{P5}", bearer=STAFF).json()["payment"]
    check("SumUp confirms → cancelled, the reward free, no visit", g["status"] == "cancelled" and visits("c1") == 1
          and not (db.customers.find_one({"id": "c1"}) or {}).get("reward_hold"))
    r = pay()
    P6 = r.json()["payment"]["id"]
    chk6 = last_checkout()
    paid(chk6["ck"], 16.5)                              # the card was already tapped when « Annuler » was pressed
    http("POST", f"{PAYU}/{P6}/cancel", bearer=STAFF)
    g = http("GET", f"{PAYU}/{P6}", bearer=STAFF).json()["payment"]
    check("cancelled too late (SumUp took the money) → recorded as paid, never lost", g["status"] == "paid" and visits("c1") == 2)

    print("\nThe Solo refuses")
    su["offline"].add(RID)
    r = pay(barcode_id="FT-BBB222", apply=None, reward_item_id=None, expected_net=20.0)
    check("offline → 409 in plain words, the payment failed, nothing held", r.status_code == 409 and "hors ligne" in r.text
          and db.pos_payments.find_one({"id": {"$exists": True}}, sort=[("created_at", -1)])["status"] == "failed")
    su["offline"].discard(RID)
    su["busy"].add(RID)
    r = pay(barcode_id="FT-BBB222", apply=None, reward_item_id=None, expected_net=20.0)
    check("busy on SumUp's side → 409", r.status_code == 409 and "en cours" in r.text)
    su["busy"].discard(RID)
    os.environ.pop("SUMUP_AFFILIATE_KEY")
    r = pay(barcode_id="FT-BBB222", apply=None, reward_item_id=None, expected_net=20.0)
    check("no affiliate key on the server → 409, nothing sent", r.status_code == 409)
    os.environ["SUMUP_AFFILIATE_KEY"] = "sup_afk_TEST"

    print("\nThe tick (answers that never came)")
    r = pay(barcode_id="FT-BBB222", apply=None, reward_item_id=None, expected_net=20.0)
    P7 = r.json()["payment"]["id"]
    chk7 = last_checkout()
    paid(chk7["ck"], 20.0)
    db.pos_payments.update_one({"id": P7}, {"$set": {"created_at": now - dt.timedelta(minutes=5), "checked_at": now - dt.timedelta(minutes=5)}})
    out = PAY.run_due(dt.datetime.now(dt.timezone.utc))
    check("the tick asks SumUp and records it", db.pos_payments.find_one({"id": P7})["status"] == "paid" and out.get("settled", 0) >= 1)
    r = pay(barcode_id="FT-BBB222", apply=None, reward_item_id=None, expected_net=20.0)
    P8 = r.json()["payment"]["id"]
    db.pos_payments.update_one({"id": P8}, {"$set": {"created_at": now - dt.timedelta(hours=25), "checked_at": now - dt.timedelta(hours=1)}})
    PAY.run_due(dt.datetime.now(dt.timezone.utc))
    check("no answer after 24 h → expired", db.pos_payments.find_one({"id": P8})["status"] == "expired")

    print("\nThe night check and refunds")
    su["history"] = [{"id": tid, "amount": 16.5, "currency": "EUR", "status": "SUCCESSFUL", "type": "PAYMENT", "timestamp": "2026-11-30T10:00:00Z"},
                     {"id": "TX-other", "amount": 9.0, "currency": "EUR", "status": "SUCCESSFUL", "type": "PAYMENT", "timestamp": "2026-11-30T11:00:00Z"}]
    conn = db.pos_connections.find_one({"id": CID}, {"_id": 0})
    before = db.visits.count_documents({"tenant_id": "t1"})
    P.reconcile(conn, dt.datetime.now(dt.timezone.utc), begin=now - dt.timedelta(days=1))
    check("the Solo sale is not counted twice; a sale without a card is kept unmatched",
          db.visits.count_documents({"tenant_id": "t1"}) == before
          and db.pos_tickets.find_one({"ticket_id": "TX-other"}, {"_id": 0})["status"] == "unmatched")
    su["history"][0].update(status="REFUNDED", refunded_amount=16.5)
    P.reconcile(conn, dt.datetime.now(dt.timezone.utc), begin=now - dt.timedelta(days=1))
    check("refunded in full on SumUp → the Solo visit is cancelled", db.visits.count_documents({"external_id": f"sumup:{tid}"}) == 0
          and db.pos_tickets.find_one({"ticket_id": tid}, {"_id": 0})["status"] == "refunded")

    print("\nRemoving a terminal")
    check("staff cannot remove it", http("DELETE", f"{R}/{RID2}", bearer=STAFF).status_code == 403)
    r = http("DELETE", f"{R}/{RID2}", bearer=OWN)
    check("the owner removes it (SumUp too)", r.status_code == 200 and RID2 not in su["readers"]
          and all(x["id"] != RID2 for x in db.pos_connections.find_one({"id": CID})["readers"]))

    print("\nThe SumUp switch (user 2026-12-01: hidden on Vercel until SUMUP_ENABLED)")
    r = pay(barcode_id="FT-BBB222", apply=None, reward_item_id=None, expected_net=20.0)
    check("(set-up) a payment is open on the Solo", r.status_code == 201)
    OPEN = r.json()["payment"]["id"] if r.status_code == 201 else ""
    opid, ot = link_of(last_checkout())
    os.environ["VERCEL"] = "1"
    os.environ["JWT_SECRET"] = "switch-test-" + "9" * 40               # Vercel refuses the local key: new tokens
    OWN, STAFF = tok("o@burger.fr", "business_owner", "t1"), tok("s@burger.fr", "staff", "t1")
    os.environ["POS_TOKENS_SECRET"] = "fidclic-dev-secret"           # as in production; opens the tokens sealed above
    os.environ.pop("SUMUP_ENABLED", None)
    names = [p["name"] for p in http("GET", "/api/owner/pos", bearer=OWN).json()["providers"]]
    check("off: Paramètres › Caisse shows no SumUp, Square stays", "sumup" not in names and "square" in names)
    n0, c0 = len(su["calls"]), len(su["checkouts"])
    check("off: connect with a key → 404", http("POST", "/api/owner/pos/sumup/connect-key", bearer=OWN,
                                                json={"api_key": "sup_sk_GOOD2"}).status_code == 404)
    check("off: « SUMUP » in capitals does not slip through", http("POST", "/api/owner/pos/SUMUP/connect-key", bearer=OWN,
                                                                  json={"api_key": "sup_sk_GOOD2"}).status_code == 404)
    check("off: the OAuth connect → 404", http("POST", "/api/owner/pos/sumup/connect", bearer=OWN).status_code == 404)
    r = http("GET", "/api/pos/sumup/callback?code=x&state=y")
    check("off: the OAuth return links nothing", r.status_code == 303 and "raison=caisse" in r.headers.get("location", ""))
    check("off: the webhook door → 404", http("POST", "/api/pos/sumup/webhook", content=b"{}").status_code == 404)
    r = http("GET", "/api/owner/pos/terminals", bearer=STAFF)
    check("off: the till sees no terminal (no error)", r.status_code == 200 and r.json() == {"terminals": [], "ready": False})
    check("off: quote → 404", quote(bearer=STAFF).status_code == 404)         # (the helpers' default token is the old key's)
    check("off: pay → 404", pay(bearer=STAFF, barcode_id="FT-BBB222", apply=None, reward_item_id=None, expected_net=20.0).status_code == 404)
    check("off: pairing → 404", http("POST", R, bearer=OWN, json={"pairing_code": "SECOND99", "name": "X", "branch_id": "main"}).status_code == 404)
    check("off: renaming / removing a terminal → 404",
          http("PUT", f"{R}/{RID}", bearer=OWN, json={"name": "Y"}).status_code == 404
          and http("DELETE", f"{R}/{RID}", bearer=OWN).status_code == 404)
    check("off: reading / cancelling a payment → 404",
          http("GET", f"{PAYU}/{OPEN}", bearer=STAFF).status_code == 404
          and http("POST", f"{PAYU}/{OPEN}/cancel", bearer=STAFF).status_code == 404)
    check("off: SumUp's answer link → 404, the payment untouched",
          ring(opid, ot).status_code == 404 and db.pos_payments.find_one({"id": OPEN})["status"] == "waiting")
    db.pos_payments.update_one({"id": OPEN}, {"$set": {"created_at": now - dt.timedelta(hours=25)}})
    PAY.run_due(dt.datetime.now(dt.timezone.utc))
    check("off: the tick leaves Solo payments alone", db.pos_payments.find_one({"id": OPEN})["status"] == "waiting")
    night = dt.datetime.now(P.PARIS).replace(hour=23, minute=30).astimezone(dt.timezone.utc)
    db.pos_connections.update_one({"id": CID}, {"$unset": {"last_reconcile_day": "", "reconcile_lease": ""}})
    out = P.run_due(night)                                                      # the frame's tick, night check due
    check("off: the frame's tick leaves the SumUp connection alone (no night check)", out["reconciled"] == 0 and out["errors"] == 0)
    db.pos_connections.update_one({"id": CID}, {"$unset": {"manual_sync_at": ""}})
    check("off: the owner's « Vérifier maintenant » on an old SumUp link → 404",
          http("POST", f"/api/owner/pos/connections/{CID}/sync", bearer=OWN).status_code == 404)
    check("off: not one call reached SumUp", len(su["calls"]) == n0 and len(su["checkouts"]) == c0)
    for v in ("", "0", "false", "off", "no"):
        os.environ["SUMUP_ENABLED"] = v
        if "sumup" in [p["name"] for p in http("GET", "/api/owner/pos", bearer=OWN).json()["providers"]]:
            break
    else:
        v = None
    check("« 0 / false / off / no / empty » keep it off", v is None)
    ons = []
    for v in ("1", "true", "ON", " yes "):
        os.environ["SUMUP_ENABLED"] = v
        ons.append("sumup" in [p["name"] for p in http("GET", "/api/owner/pos", bearer=OWN).json()["providers"]])
    check("« 1 / true / on / yes » turn it on", all(ons))
    r = http("GET", "/api/owner/pos/terminals", bearer=STAFF)
    check("on: the till sees its terminal again", r.status_code == 200 and any(t["id"] == RID for t in r.json()["terminals"]))
    check("on: the open payment reads again", http("GET", f"{PAYU}/{OPEN}", bearer=STAFF).status_code == 200)
    os.environ.pop("SUMUP_ENABLED", None)
    os.environ.pop("VERCEL", None)
    os.environ.pop("JWT_SECRET", None)
    os.environ.pop("POS_TOKENS_SECRET", None)
    OWN, STAFF = tok("o@burger.fr", "business_owner", "t1"), tok("s@burger.fr", "staff", "t1")
    check("off Vercel (laptop, tests) SumUp needs no switch",
          "sumup" in [p["name"] for p in http("GET", "/api/owner/pos", bearer=OWN).json()["providers"]])

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
