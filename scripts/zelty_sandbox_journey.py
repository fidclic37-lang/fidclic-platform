"""Local FidClic (mongomock, the real server code) ⇄ Zelty's REAL sandbox restaurant 119.

Real sales are created in the sandbox through Zelty's REST API (order + payment +
closure), the way a Zelty caisse records them; FidClic reads them with its own
catch-up (no public door on a laptop, so no webhook). Zelty's REST API has no
cancel / refund: the cancellation is the order.ended event Zelty would send,
signed locally — said so in the report. Never prints the key.

Run: cd api && python3 ../scripts/zelty_sandbox_journey.py ../../.secrets/zelty-sandbox.env
(creates ~6 real orders in the sandbox restaurant 119, ~2 min with Zelty's pace)
"""
import asyncio, datetime as dt, hashlib, hmac, json, os, sys, time, uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "api"))
os.environ["DISABLE_SEED"] = "1"
os.environ.pop("ZELTY_API_BASE", None)
os.environ.pop("ZELTY_WEBHOOK_URL", None)
os.environ.pop("PUBLIC_APP_URL", None)
os.environ["ZELTY_WEBHOOK_SECRET"] = "local-test-secret-" + uuid.uuid4().hex

import mongomock
import httpx

KEY = next(l.split("=", 1)[1].strip() for l in open(sys.argv[1]) if l.startswith("ZELTY_API_KEY="))
ZB = "https://api.zelty.fr/2.12"
H = {"Authorization": "Bearer " + KEY}
RUN = uuid.uuid4().hex[:6].upper()
rows = []


def report(n, what, ok, detail=""):
    rows.append((n, what, ok, detail))
    print(("  ✓ " if ok else "  ✗ ") + f"[{n}] {what}" + (f"  — {detail}" if detail else ""), flush=True)


def z(method, path, body=None, params=None):
    for attempt in range(3):
        r = httpx.request(method, ZB + path, headers=H, json=body, params=params, timeout=30)
        time.sleep(1.2)
        if r.status_code != 429:
            break
        time.sleep(6)
    try:
        return r.status_code, (r.json() if r.content else {})
    except Exception:
        return r.status_code, {}


import services.email_check as EC  # noqa: E402
EC.domain_receives_mail = lambda d: None

with mongomock.patch(servers=(("localhost", 27017),)):
    import server, auth
    from features import pos_connectors as P
    from features import merchant_api as M
    db = server.db

    st, info = z("GET", "/info")
    assert st == 200 and info.get("restaurant_id") == 119, "not the sandbox restaurant"

    def http(method, url, bearer=None, **kw):
        headers = kw.pop("headers", {})
        if bearer:
            headers["Authorization"] = "Bearer " + bearer
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://local") as ac:
                return await ac.request(method, url, headers=headers, **kw)
        out = asyncio.new_event_loop().run_until_complete(run())
        M.drain_webhooks(10)
        return out

    now = dt.datetime.now(dt.timezone.utc)
    db.tenants.insert_one({"id": "t1", "slug": "test-zelty", "name": "Test Zelty Local", "plan": "vip",
                           "subscription_status": "active", "created_at": now})
    db.card_templates.insert_one({"tenant_id": "t1", "reward_threshold_stamps": 3, "visits_per_stamp": 1,
                                  "reward_description": "Un dessert offert", "programme": "stamps"})
    db.tenant_catalog.insert_one({"tenant_id": "t1", "items": [{"id": "it-eau", "name": "Eau gazeuse", "price": 3.0},
                                                               {"id": "it-plat", "name": "plat du jour", "price": 4.0}]})
    db.users.insert_one({"email": "owner@test.local", "role": "business_owner", "tenant_id": "t1"})
    OWN = auth.create_access_token({"sub": "owner@test.local", "role": "business_owner", "tenant_id": "t1"})
    A, B, C = f"FT-ZA{RUN}", f"FT-ZB{RUN}", f"FT-ZC{RUN}"
    db.customers.insert_many([
        {"id": "ca", "tenant_id": "t1", "barcode_id": A, "name": "Alice Test", "visits": 0, "points": 0, "total_amount_paid": 0, "created_at": now},
        {"id": "cb", "tenant_id": "t1", "barcode_id": B, "name": "Bruno Test", "visits": 0, "points": 0, "total_amount_paid": 0, "created_at": now},
        {"id": "cc", "tenant_id": "t1", "barcode_id": C, "name": "Chloé Test", "visits": 0, "points": 0, "total_amount_paid": 0, "created_at": now},
    ])

    print("\n1. Connect the sandbox key (Paramètres › Caisse › Zelty)")
    r = http("POST", "/api/owner/pos/zelty/connect-key", bearer=OWN, json={"api_key": KEY})
    conn = db.pos_connections.find_one({"tenant_id": "t1", "provider": "zelty"})
    report(1, "key connects the restaurant", r.status_code == 200 and conn and conn["merchant_id"] == "119",
           f"{r.status_code}, « {conn and conn.get('merchant_name')} »")
    P.sync_customers(conn["id"], limit=10, budget_s=60)
    links = {l["customer_id"]: l["provider_customer_id"] for l in db.pos_customer_links.find({"conn_id": conn["id"]})}
    zc = {}
    for cid, zid in links.items():
        s, c = z("GET", f"/customers/{zid}")
        zc[cid] = (c.get("customer") or {}).get("remote_id")
    report(1, "the 3 cards are Zelty customers, card code as remote_id",
           len(links) == 3 and zc.get("ca") == A and zc.get("cb") == B and zc.get("cc") == C, f"{links}")

    def sale(customer_cid, items, method=11715):
        total = sum(p for _, p in items)
        body = {"remote_id": f"fidclic-test-{uuid.uuid4().hex[:10]}", "source": "web", "mode": "takeaway",
                "items": [{"type": "dish", "id": d, "price": p} for d, p in items], "total": total}
        if customer_cid:
            body["customer"] = {"id": int(links[customer_cid])}
        s, o = z("POST", "/orders", body)
        oid = (o.get("order") or o).get("id") if isinstance(o, dict) else None
        if not oid:
            return None, f"create {s} {json.dumps(o)[:200]}"
        s2, t = z("POST", f"/orders/{oid}/transactions",
                  {"transactions": [{"id_transaction_method": method, "price": total, "remote_id": str(uuid.uuid4())}], "close_if_paid": True})
        s3, g = z("GET", f"/orders/{oid}")
        stt = (g.get("order") or {}).get("status")
        if stt != "closed":
            s4, cl = z("POST", f"/orders/{oid}/closure")
            s3, g = z("GET", f"/orders/{oid}")
            stt = (g.get("order") or {}).get("status")
        return oid, f"order {oid} {stt} (pay {s2})"

    def catchup(minutes):
        return P.run_due(now + dt.timedelta(minutes=minutes))

    print("\n2. A sale with Alice's card: Eau gazeuse + Plat du jour = 7,00 €")
    o1, why = sale("ca", [(2023, 300), (9099, 400)])
    report(2, "real order created, paid, closed in the sandbox", bool(o1), why)
    out = catchup(16)
    v = db.visits.find_one({"customer_id": "ca"})
    ca = db.customers.find_one({"id": "ca"})
    report(2, "FidClic's catch-up finds it: one visit at 7,00 €", v and abs(v["amount_paid"] - 7.0) < 0.01 and ca["visits"] == 1,
           f"visits {ca['visits']}, amount {v and v.get('amount_paid')}, tick {out}")
    report(2, "…its products from the catalogue", v and {i.get("item_id") for i in (v.get("items") or [])} == {"it-eau", "it-plat"},
           f"{v and v.get('items')}")
    t1 = db.pos_tickets.find_one({"provider": "zelty", "ticket_id": str(o1)})
    report(2, "…the ticket matched to Alice", t1 and t1["status"] == "matched" and t1["customer_id"] == "ca")

    print("\n3. A sale without a card: Plat du jour 4,00 €")
    o2, why = sale(None, [(9099, 400)])
    catchup(32)
    t2 = db.pos_tickets.find_one({"provider": "zelty", "ticket_id": str(o2)})
    report(3, "the ticket arrives, no visit", t2 and t2["status"] == "unmatched" and db.visits.count_documents({}) == 1, why)

    print("\n4. Bruno comes 3 times (3 tampons = the reward)")
    for k in range(3):
        o, why = sale("cb", [(2023, 300)], method=5187)
        print("    ", why)
    catchup(48)
    cb = db.customers.find_one({"id": "cb"})
    cyc = int(cb.get("visits") or 0) - int(cb.get("visits_at_last_redemption") or 0)
    earned = db.rewards_earned.count_documents({"customer_id": "cb"}) if "rewards_earned" in db.list_collection_names() else 0
    report(4, "3 visits, card full → the reward is earned", cb["visits"] == 3 and cyc >= 3,
           f"visits {cb['visits']}, in cycle {cyc}, rewards_earned rows {earned}")
    card = (server._serialize_card_payload(db.customers.find_one({"id": "cb"}, {"_id": 0})) or {}).get("card") or {}
    report(4, "…the card shows it full: stamps = the reward's threshold",
           card.get("stamps_earned") == card.get("reward_threshold") == 3, f"{card.get('stamps_earned')}/{card.get('reward_threshold')}")

    print("\n5. The same orders read again (catch-up twice)")
    before = db.visits.count_documents({})
    P.reconcile(db.pos_connections.find_one({"id": conn["id"]}), now + dt.timedelta(minutes=60), begin=now - dt.timedelta(hours=2))
    report(5, "nothing counted twice", db.visits.count_documents({}) == before, f"{before} visits before and after")

    print("\n6. Alice's order cancelled at the caisse (SIMULATED: Zelty's REST API cannot cancel)")
    body = json.dumps({"event_id": f"local-cancel-{o1}", "event_name": "order.ended", "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                       "version": "v2", "brand_id": 34, "restaurant_id": 119,
                       "data": {"id": o1, "id_restaurant": 119, "status": 192, "price": 700, "created_at": now.isoformat(),
                                "contents": [], "transactions": [], "customer": {"id": int(links["ca"]), "remote_id": A}}}).encode()
    sig = hmac.new(os.environ["ZELTY_WEBHOOK_SECRET"].encode(), body, hashlib.sha256).hexdigest()
    r = http("POST", "/api/pos/zelty/webhook", content=body, headers={"X-Zelty-Hmac-Sha256": sig, "content-type": "application/json"})
    t1 = db.pos_tickets.find_one({"provider": "zelty", "ticket_id": str(o1)})
    ca = db.customers.find_one({"id": "ca"})
    report(6, "signed order.ended 192 → Alice's visit cancelled, tampon back", r.status_code == 200 and ca["visits"] == 0
           and t1["status"] in ("cancelled", "refunded"), f"{r.status_code}, ticket {t1 and t1['status']}, visits {ca['visits']}")
    r = http("POST", "/api/pos/zelty/webhook", content=body, headers={"X-Zelty-Hmac-Sha256": "0" * 64, "content-type": "application/json"})
    report(6, "the same event with a wrong signature → 401", r.status_code == 401)

    print("\n7. Chloé's card deleted in FidClic")
    db.customers.update_one({"id": "cc"}, {"$set": {"deleted_at": dt.datetime.now(dt.timezone.utc)}})
    catchup(64)
    s, c = z("GET", f"/customers/{links['cc']}")
    cz = c.get("customer") or {}
    report(7, "her Zelty customer anonymised (no name, card code gone)", cz.get("remote_id") != C and cz.get("fname") == "Carte",
           f"remote_id {cz.get('remote_id')}, name « {cz.get('fname')} {cz.get('name')} »")

    print("\n8. Disconnect")
    r = http("DELETE", f"/api/owner/pos/connections/{conn['id']}", bearer=OWN)
    for k in range(3):
        catchup(80 + k)
    done = db.pos_connections.find_one({"id": conn["id"]})
    s, ca_z = z("GET", f"/customers/{links['ca']}")
    s, cb_z = z("GET", f"/customers/{links['cb']}")
    report(8, "disconnected, key gone", r.status_code == 200 and done["status"] == "disconnected" and not done.get("tokens_sealed"))
    report(8, "Alice's and Bruno's Zelty customers anonymised too",
           (ca_z.get("customer") or {}).get("remote_id") != A and (cb_z.get("customer") or {}).get("remote_id") != B)

    ok = sum(1 for r_ in rows if r_[2]); print(f"\n{ok} ok, {len(rows) - ok} failed")
    json.dump([{"n": n, "what": w, "ok": o, "detail": d} for n, w, o, d in rows],
              open(os.path.join(os.environ.get("TMPDIR", "/tmp"), "zelty_sandbox_journey.json"), "w"), ensure_ascii=False, indent=1)
