"""
Récompense à la caisse (Square) — the customer group + pricing rule that makes
Square's till apply the client's earned reward by itself, and the webhook that
marks it used exactly once. Square is played by a fake; nothing leaves the
laptop.

Covers: turning the feature on (owner only, own shop only, value checked),
what is created on Square (group, discount, pricing rule on that group),
changing the value, who belongs to the reward group (a banked reward, a full
card from before banking, nobody else), the sale whose order carries our
discount (visit + reward used once, never twice), the next-visit rule at the
till, a discount with nothing to hand over (refused, the owner sees it),
turning it off (rule deleted, members leave), and that no token ever shows.

Run: cd api && python3 tests/test_pos_square_rewards.py
"""
import asyncio
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import sys
import uuid
from urllib.parse import parse_qs, urlsplit

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_SEED"] = "1"
os.environ.update(SQUARE_ENV="sandbox", SQUARE_APPLICATION_ID="sandbox-sq0idb-TESTAPP",
                  SQUARE_APPLICATION_SECRET="sandbox-sq0csb-TESTSECRET", SQUARE_WEBHOOK_SIGNATURE_KEY="whkey-123",
                  SQUARE_WEBHOOK_URL="https://app.fidclic.com/api/pos/square/webhook")

import services.email_check as EC  # noqa: E402

EC.domain_receives_mail = lambda d: None

with mongomock.patch(servers=(("localhost", 27017),)):
    import server
    import auth
    import httpx
    from features import pos_connectors as P
    from features import merchant_api as M
    from services.pos import square as SQ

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

    # ---- Square, played by a fake --------------------------------------
    square = {"locations": [{"id": "LOC1", "name": "Centre", "currency": "EUR", "status": "ACTIVE"}],
              "calls": [], "customers": {}, "payments": [], "refunds": [],
              "groups": {}, "group_seq": 0, "catalog": {}, "cat_seq": 0, "cat_deleted": [], "orders": {}}

    def _cat_upsert(body):
        """Square's catalog batch-upsert: temp ids (#…) become real ids, an
        existing id must carry its current version or Square refuses."""
        mappings, out = [], []
        for batch in (body or {}).get("batches") or []:
            for obj in batch.get("objects") or []:
                oid = obj.get("id") or ""
                if oid.startswith("#"):
                    square["cat_seq"] += 1
                    real = {"DISCOUNT": "DISC", "PRODUCT_SET": "PSET", "PRICING_RULE": "RULE"}.get(obj.get("type"), "OBJ") + str(square["cat_seq"])
                    mappings.append({"client_object_id": oid, "object_id": real})
                else:
                    real = oid
                    cur = square["catalog"].get(real)
                    if not cur:
                        return 404, {"errors": [{"code": "NOT_FOUND", "detail": real}]}
                    if int(obj.get("version") or 0) != int(cur.get("version") or 0):
                        return 409, {"errors": [{"code": "VERSION_MISMATCH", "detail": real}]}
                row = {**obj, "id": real, "version": int(square["catalog"].get(real, {}).get("version") or 0) + 1}
                square["catalog"][real] = row
                out.append(row)
        # temp references inside objects (#d → DISC1) the way Square resolves them
        trans = {m["client_object_id"]: m["object_id"] for m in mappings}
        for row in square["catalog"].values():
            pr = row.get("pricing_rule_data")
            if pr:
                for k in ("discount_id", "match_products_id"):
                    if pr.get(k) in trans:
                        pr[k] = trans[pr[k]]
        return 200, {"objects": out, "id_mappings": mappings}

    def fake_http(method, path, token=None, json=None, params=None, client_auth=False):
        square["calls"].append({"method": method, "path": path, "json": json, "params": params})
        if path == "/oauth2/token":
            return 200, {"access_token": "EAAA-secret-MERCH1", "refresh_token": "EQAA-secret-MERCH1",
                         "expires_at": "2027-06-28T10:00:00Z", "merchant_id": "MERCH1"}
        if path == "/v2/merchants/me":
            return 200, {"merchant": {"id": "MERCH1", "business_name": "Burger Lumière (Square)"}}
        if path == "/v2/locations":
            return 200, {"locations": square["locations"]}
        if path == "/v2/customers/groups" and method == "POST":
            square["group_seq"] += 1
            gid = "GRP" + str(square["group_seq"])
            square["groups"][gid] = set()
            return 200, {"group": {"id": gid, "name": ((json or {}).get("group") or {}).get("name")}}
        m = re.match(r"^/v2/customers/([^/]+)/groups/([^/]+)$", path)
        if m and method == "PUT":
            if m.group(2) not in square["groups"]:
                return 404, {"errors": [{"code": "NOT_FOUND"}]}
            square["groups"][m.group(2)].add(m.group(1))
            return 200, {}
        if m and method == "DELETE":
            square["groups"].get(m.group(2), set()).discard(m.group(1))
            return 200, {}
        if path.startswith("/v2/customers/") and method == "GET":
            cid = path.rsplit("/", 1)[1]
            ref = square["customers"].get(cid)
            return (200, {"customer": {"id": cid, "reference_id": ref}}) if ref else (404, {"errors": [{"code": "NOT_FOUND"}]})
        if path == "/v2/customers/bulk-create":
            out = {}
            for k, v in (json or {}).get("customers", {}).items():
                mm = re.search(r"(FT-[A-Z0-9]+)", v.get("reference_id") or "")
                fid = (db.customers.find_one({"barcode_id": mm.group(1)}) or {}).get("id") if mm else None
                if fid:
                    square["customers"]["SQ-" + fid] = v.get("reference_id")
                    out[k] = {"customer": {"id": "SQ-" + fid}}
            return 200, {"responses": out}
        if path == "/v2/customers/bulk-delete":
            return 200, {"responses": {i: {} for i in (json or {}).get("customer_ids") or []}}
        if path == "/v2/catalog/batch-upsert":
            return _cat_upsert(json)
        if path == "/v2/catalog/batch-retrieve":
            ids = (json or {}).get("object_ids") or []
            return 200, {"objects": [square["catalog"][i] for i in ids if i in square["catalog"]]}
        if path == "/v2/catalog/batch-delete":
            ids = (json or {}).get("object_ids") or []
            square["cat_deleted"].extend(ids)
            for i in ids:
                square["catalog"].pop(i, None)
            return 200, {"deleted_object_ids": ids}
        mo = re.match(r"^/v2/orders/([^/]+)$", path)
        if mo and method == "GET":
            o = square["orders"].get(mo.group(1))
            return (200, {"order": o}) if o else (404, {"errors": [{"code": "NOT_FOUND"}]})
        if path == "/v2/payments":
            return 200, {"payments": square["payments"]}
        if path == "/v2/refunds":
            return 200, {"refunds": square["refunds"]}
        if path.startswith("/v2/payments/") and method == "GET":
            pid = path.rsplit("/", 1)[1]
            hit = next((p for p in square["payments"] if p["id"] == pid), None)
            return (200, {"payment": hit}) if hit else (404, {"errors": [{"code": "NOT_FOUND"}]})
        return 404, {}

    SQ.SquareAdapter.http = staticmethod(fake_http)

    URL = os.environ["SQUARE_WEBHOOK_URL"]

    def sign(body: bytes) -> str:
        return base64.b64encode(hmac.new(b"whkey-123", URL.encode() + body, hashlib.sha256).digest()).decode()

    def pay_obj(pid, amount=1250, cust=None, order=None, loc="LOC1", status="COMPLETED", at="2026-12-02T10:15:00Z"):
        p = {"id": pid, "status": status, "amount_money": {"amount": amount, "currency": "EUR"}, "location_id": loc,
             "created_at": at, "updated_at": at}
        if cust:
            p["customer_id"] = cust
        if order:
            p["order_id"] = order
        return p

    def hook(obj, kind="payment", merchant="MERCH1", event_id=None):
        body = json.dumps({"merchant_id": merchant, "type": f"{kind}.updated", "event_id": event_id or f"ev-{obj['id']}-{obj['status']}",
                           "created_at": "2026-12-02T10:15:03Z", "data": {"type": kind, "id": obj["id"], "object": {kind: obj}}}).encode()
        return http("POST", "/api/pos/square/webhook", content=body,
                    headers={"x-square-hmacsha256-signature": sign(body), "content-type": "application/json"})

    def order_obj(oid, discount_id=None, applied=500):
        o = {"id": oid, "state": "COMPLETED"}
        if discount_id:
            o["discounts"] = [{"uid": "d-1", "catalog_object_id": discount_id,
                               "applied_money": {"amount": applied, "currency": "EUR"}}]
        square["orders"][oid] = o
        return oid

    def banked(cid, tid="t1", threshold=3, after=None):
        row = {"id": str(uuid.uuid4()), "tenant_id": tid, "customer_id": cid, "threshold": threshold,
               "reward_description": "Frites offertes", "earned_at": dt.datetime.now(dt.timezone.utc),
               "status": "pending", "visits_at_completion": threshold}
        if after is not None:
            row["available_after_visits"] = after
        db.rewards_earned.insert_one(row)
        return row["id"]

    # ---- one business, connected ----------------------------------------
    now = dt.datetime.now(dt.timezone.utc)
    db.tenants.insert_many([
        {"id": "t1", "slug": "burger", "name": "Burger Lumière", "plan": "vip", "subscription_status": "active", "created_at": now,
         "branches": [{"id": "main", "name": "Centre"}]},
        {"id": "t3", "slug": "cafe", "name": "Café", "plan": "vip", "subscription_status": "active", "created_at": now},
    ])
    db.card_templates.insert_one({"tenant_id": "t1", "reward_threshold_stamps": 3, "visits_per_stamp": 1,
                                  "reward_description": "Frites offertes"})
    db.users.insert_many([{"email": "o@burger.fr", "role": "business_owner", "tenant_id": "t1"},
                          {"email": "m@burger.fr", "role": "manager", "tenant_id": "t1"},
                          {"email": "o@cafe.fr", "role": "business_owner", "tenant_id": "t3"}])
    OWN = auth.create_access_token({"sub": "o@burger.fr", "role": "business_owner", "tenant_id": "t1"})
    MAN = auth.create_access_token({"sub": "m@burger.fr", "role": "manager", "tenant_id": "t1"})
    OWN3 = auth.create_access_token({"sub": "o@cafe.fr", "role": "business_owner", "tenant_id": "t3"})
    db.customers.insert_many([
        {"id": "c1", "tenant_id": "t1", "barcode_id": "FT-AAA111", "name": "Inès Fontaine", "visits": 4, "points": 0,
         "visits_at_last_redemption": 3, "total_amount_paid": 0, "created_at": now, "branch_id": "main"},
        {"id": "c2", "tenant_id": "t1", "barcode_id": "FT-BBB222", "name": "Malik", "visits": 1, "points": 0,
         "visits_at_last_redemption": 0, "total_amount_paid": 0, "created_at": now, "branch_id": "main"},
        {"id": "c3", "tenant_id": "t1", "barcode_id": "FT-CCC333", "name": "Léa", "visits": 3, "points": 0,
         "visits_at_last_redemption": 0, "total_amount_paid": 0, "created_at": now, "branch_id": "main"},
        {"id": "c4", "tenant_id": "t1", "barcode_id": "FT-DDD444", "name": "Noah", "visits": 2, "points": 0,
         "visits_at_last_redemption": 0, "total_amount_paid": 0, "created_at": now, "branch_id": "main"},
    ])
    banked("c1")                                       # earned on an earlier visit: claimable now

    # connect through the real OAuth door, like the till does
    r = http("POST", "/api/owner/pos/square/connect", bearer=OWN)
    state = parse_qs(urlsplit(r.json()["url"]).query)["state"][0]
    nonce = r.cookies.get("fc_pos_nonce") or ""
    r = http("GET", f"/api/pos/square/callback?code=code-1&state={state}", headers={"cookie": f"fc_pos_nonce={nonce}"})
    conn = db.pos_connections.find_one({"tenant_id": "t1"}, {"_id": 0})
    assert conn and conn["status"] == "connected", "setup: the OAuth connect must work"
    CONN = conn["id"]
    http("PUT", f"/api/owner/pos/connections/{CONN}/locations", bearer=OWN, json={"map": {"LOC1": "main"}})
    P.sync_customers(CONN)                             # c1..c4 → SQ-c1..SQ-c4

    def members():
        return set().union(*square["groups"].values()) if square["groups"] else set()

    def reward_conf():
        return (db.pos_connections.find_one({"id": CONN}, {"_id": 0}) or {}).get("reward") or {}

    # =====================================================================
    print("\nTurning « Récompense à la caisse » on")
    r = http("PUT", f"/api/owner/pos/connections/{CONN}/reward", bearer=MAN, json={"on": True, "value_eur": 5})
    check("a manager may not touch it (owner only)", r.status_code == 403)
    r = http("PUT", f"/api/owner/pos/connections/{CONN}/reward", bearer=OWN3, json={"on": True, "value_eur": 5})
    check("another shop's owner gets 404, not 403 (no probing)", r.status_code == 404)
    for bad in (0, -3, 100001, "abc", None):
        r = http("PUT", f"/api/owner/pos/connections/{CONN}/reward", bearer=OWN, json={"on": True, "value_eur": bad})
        if not (r.status_code in (400, 422)):
            check(f"a bad value ({bad!r}) is refused", False)
            break
    else:
        check("a bad value (0, négatif, énorme, texte, absent) is refused", True)
    r = http("PUT", f"/api/owner/pos/connections/{CONN}/reward", bearer=OWN, json={"on": True, "value_eur": 5})
    conf = reward_conf()
    check("the owner turns it on with 5 €", r.status_code == 200 and conf.get("on") is True and conf.get("value_eur") == 5.0)
    check("Square got a customer group", bool(conf.get("group_id")) and conf["group_id"] in square["groups"])
    disc = square["catalog"].get(conf.get("discount_id") or "") or {}
    check("…a fixed discount of exactly 5 € (500 centimes)",
          disc.get("type") == "DISCOUNT" and (disc.get("discount_data") or {}).get("discount_type") == "FIXED_AMOUNT"
          and ((disc.get("discount_data") or {}).get("amount_money") or {}).get("amount") == 500)
    rule = square["catalog"].get(conf.get("rule_id") or "") or {}
    rd = rule.get("pricing_rule_data") or {}
    check("…and a pricing rule tied to that group and that discount",
          rule.get("type") == "PRICING_RULE" and rd.get("discount_id") == conf.get("discount_id")
          and conf["group_id"] in (rd.get("customer_group_ids_any") or []))
    pset = square["catalog"].get(rd.get("match_products_id") or "") or {}
    check("…that matches the whole order (all products)",
          pset.get("type") == "PRODUCT_SET" and (pset.get("product_set_data") or {}).get("all_products") is True)
    page = http("GET", "/api/owner/pos", bearer=OWN).json()
    shown = (page.get("connections") or [{}])[0].get("reward") or {}
    check("the page shows it on at 5 €, and never a token",
          shown.get("on") is True and shown.get("value_eur") == 5.0 and "EAAA" not in json.dumps(page))

    r = http("PUT", f"/api/owner/pos/connections/{CONN}/reward", bearer=OWN, json={"on": True, "value_eur": 7.5})
    disc = square["catalog"].get(reward_conf().get("discount_id") or "") or {}
    check("changing the value updates the SAME Square discount to 7,50 €",
          r.status_code == 200 and ((disc.get("discount_data") or {}).get("amount_money") or {}).get("amount") == 750
          and reward_conf().get("discount_id") == conf.get("discount_id"))
    http("PUT", f"/api/owner/pos/connections/{CONN}/reward", bearer=OWN, json={"on": True, "value_eur": 5})

    # =====================================================================
    print("\nWho stands in the reward group")
    n = P.sync_reward_members(db.pos_connections.find_one({"id": CONN}, {"_id": 0}))
    check("the sweep puts the client with a banked reward in (c1)", "SQ-c1" in members())
    check("…and the full card from before banking too (c3)", "SQ-c3" in members())
    check("…but not the client with nothing (c2)", "SQ-c2" not in members())
    check("turning it on already swept: a second sweep touches nothing", n == 0)
    link = db.pos_customer_links.find_one({"conn_id": CONN, "customer_id": "c1"}, {"_id": 0})
    check("the link remembers the membership (no Square read needed)", link and link.get("reward_in_group") is True)

    db.rewards_earned.update_many({"customer_id": "c1"}, {"$set": {"status": "redeemed"}})
    P.sync_reward_members(db.pos_connections.find_one({"id": CONN}, {"_id": 0}))
    check("a reward used at the counter leaves the group on the next sweep", "SQ-c1" not in members())
    db.rewards_earned.update_many({"customer_id": "c1"}, {"$set": {"status": "pending"}})
    P.sync_reward_members(db.pos_connections.find_one({"id": CONN}, {"_id": 0}))

    # =====================================================================
    print("\nA sale whose order carries the discount")
    conf = reward_conf()
    oid = order_obj("ORD-1", discount_id=conf["discount_id"], applied=500)
    p = pay_obj("PAY-R1", amount=700, cust="SQ-c1", order=oid)
    square["payments"].append(p)
    r = hook(p)
    t = db.pos_tickets.find_one({"ticket_id": "PAY-R1"}, {"_id": 0})
    v = db.visits.find_one({"customer_id": "c1", "tenant_id": "t1"}, {"_id": 0})
    check("the visit is written at what was paid (7,00 €)", t and t.get("status") == "matched" and v and float(v.get("amount_paid") or 0) == 7.0)
    check("the banked reward is used", db.rewards_earned.count_documents({"customer_id": "c1", "status": "redeemed"}) == 1)
    check("the ticket says the reward and its 5 €", t.get("reward_state") == "redeemed" and float(t.get("reward_eur") or 0) == 5.0)
    check("the client leaves the group at once", "SQ-c1" not in members())
    redeemed_before = db.rewards_earned.count_documents({"customer_id": "c1", "status": "redeemed"})
    hook(p, event_id="ev-again")
    check("the same payment again changes nothing (idempotent)",
          db.rewards_earned.count_documents({"customer_id": "c1", "status": "redeemed"}) == redeemed_before
          and db.visits.count_documents({"customer_id": "c1"}) == 1)

    print("\nA discount with nothing to hand over")
    oid = order_obj("ORD-2", discount_id=conf["discount_id"], applied=500)
    p = pay_obj("PAY-R2", amount=300, cust="SQ-c2", order=oid)
    square["payments"].append(p)
    hook(p)
    t = db.pos_tickets.find_one({"ticket_id": "PAY-R2"}, {"_id": 0})
    check("the visit is still written", t and t.get("status") == "matched" and db.visits.count_documents({"customer_id": "c2"}) == 1)
    check("…but the ticket shows the refused reward for the owner", t.get("reward_state") == "refused")
    check("nothing was taken off the client", db.rewards_earned.count_documents({"customer_id": "c2"}) == 0)

    print("\nA plain sale (no discount)")
    calls_before = len([c for c in square["calls"] if c["path"].startswith("/v2/orders/")])
    p = pay_obj("PAY-R3", amount=900, cust="SQ-c3", order=order_obj("ORD-3"))
    square["payments"].append(p)
    hook(p)
    t = db.pos_tickets.find_one({"ticket_id": "PAY-R3"}, {"_id": 0})
    check("visit written, no reward taken", t and t.get("status") == "matched" and not t.get("reward_state")
          and db.rewards_earned.count_documents({"customer_id": "c3", "status": "redeemed"}) == 0)

    # =====================================================================
    print("\nThe next-visit rule holds at the till")
    # Noah's 3rd visit fills the card AT the till; that very sale may not eat the reward.
    oid = order_obj("ORD-4", discount_id=conf["discount_id"], applied=500)
    p = pay_obj("PAY-R4", amount=1000, cust="SQ-c4", order=oid)
    square["payments"].append(p)
    hook(p)
    t = db.pos_tickets.find_one({"ticket_id": "PAY-R4"}, {"_id": 0})
    c4 = db.customers.find_one({"id": "c4"}, {"_id": 0})
    check("the filling sale may not eat the reward it just earned",
          t and t.get("status") == "matched" and t.get("reward_state") == "refused"
          and t.get("reward_reason") == "reward_next_visit"
          and int(c4.get("visits_at_last_redemption") or 0) == 0
          and db.rewards_redeemed.count_documents({"customer_id": "c4"}) == 0)
    P.sync_reward_members(db.pos_connections.find_one({"id": CONN}, {"_id": 0}))
    check("…and Noah enters the group for his NEXT visit", "SQ-c4" in members())
    oid = order_obj("ORD-5", discount_id=conf["discount_id"], applied=500)
    p = pay_obj("PAY-R5", amount=400, cust="SQ-c4", order=oid)
    square["payments"].append(p)
    hook(p)
    t = db.pos_tickets.find_one({"ticket_id": "PAY-R5"}, {"_id": 0})
    c4 = db.customers.find_one({"id": "c4"}, {"_id": 0})
    check("the next sale hands it over, and the card starts again", t and t.get("reward_state") == "redeemed"
          and db.rewards_redeemed.count_documents({"customer_id": "c4"}) == 1
          and int(c4.get("visits_at_last_redemption") or 0) == 3)

    # =====================================================================
    print("\nTurning it off")
    r = http("PUT", f"/api/owner/pos/connections/{CONN}/reward", bearer=OWN, json={"on": False})
    conf2 = reward_conf()
    check("off: the pricing rule is removed from Square", r.status_code == 200 and conf2.get("on") is False
          and conf["rule_id"] in square["cat_deleted"])
    P.sync_reward_members(db.pos_connections.find_one({"id": CONN}, {"_id": 0}))
    check("…and everyone leaves the group", members() == set())
    oid = order_obj("ORD-6", discount_id=conf["discount_id"], applied=500)
    banked("c3")
    p = pay_obj("PAY-R6", amount=600, cust="SQ-c3", order=oid)
    square["payments"].append(p)
    hook(p)
    t = db.pos_tickets.find_one({"ticket_id": "PAY-R6"}, {"_id": 0})
    check("off: a stale discount on an order takes nothing", t and t.get("status") == "matched"
          and not t.get("reward_state") and db.rewards_earned.count_documents({"customer_id": "c3", "status": "redeemed"}) == 0)

    print("\nThe tick keeps the group honest")
    http("PUT", f"/api/owner/pos/connections/{CONN}/reward", bearer=OWN, json={"on": True, "value_eur": 5})
    db.pos_connections.update_one({"id": CONN}, {"$set": {"reward_synced_at": now - dt.timedelta(hours=2)}})
    out = P.run_due(dt.datetime.now(dt.timezone.utc))
    check("run_due sweeps the reward group too", "SQ-c3" in members() and "SQ-c1" not in members())

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
