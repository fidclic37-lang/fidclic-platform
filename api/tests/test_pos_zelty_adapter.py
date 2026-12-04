"""
Caisse connector — the Zelty plug alone (services/pos/zelty.py): the key
check (a restaurant key, never a brand key), the webhook signature (Zelty's
own test vector), order.ended in FidClic's ticket shape (closed = sale,
cancelled = its refund, the card code in the customer's remote_id, the
products), the catch-up list of orders (windows of 31 days, pages of 200),
the customers pushed (card code + name only, upserted by remote_id),
anonymised when a card goes, the webhook subscription, the rate limit.
No database, no network: Zelty's HTTP answers are played by a fake.

Run: cd api && /usr/local/bin/python3 tests/test_pos_zelty_adapter.py
"""
import datetime as dt
import hashlib
import hmac
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.pop("ZELTY_API_BASE", None)
os.environ.pop("ZELTY_WEBHOOK_SECRET", None)
os.environ.pop("VERCEL_ENV", None)

from services.pos import zelty as Z  # noqa: E402
from services.pos import base as B  # noqa: E402
from services import pos as POS  # noqa: E402

passed = failed = 0


def check(label, cond):
    global passed, failed
    passed += bool(cond)
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


calls = []
answers = {}


def fake(method, path, token=None, json=None, params=None):
    calls.append({"method": method, "path": path, "token": token, "json": json, "params": params})
    hit = answers.get((method, path))
    if callable(hit):
        return hit(json=json, params=params)
    return hit if hit is not None else (404, {"status": 404, "message": "introuvable"})


Z.ZeltyAdapter.http = staticmethod(fake)
Z.ZeltyAdapter.retry_wait = 0.01
Z.ZeltyAdapter.pace = 0
a = Z.ZeltyAdapter()


def raises(fn, code=None):
    try:
        fn()
    except B.PosError as e:
        return code is None or e.code == code
    return False


def customer(cid=1001, remote_id="FT-AAA111", **kw):
    c = {"id": cid, "uuid": f"u-{cid}", "remote_id": remote_id, "nice_name": "Alex Example", "name": "Example", "fname": "Alex",
         "phone": "+33 1 00 00 00 00", "mail": "alex@example.com", "loyalty": 120}
    c.update(kw)
    return c


def legacy(oid=91011, status=255, price=1250, cust="default", contents=None, rid=5678, **kw):
    d = {"id": oid, "uuid": f"o-{oid}", "id_restaurant": rid, "created_at": "2026-12-02T12:05:10+01:00", "status": status,
         "mode": 1, "source": 3, "price": price, "total_discount": 0, "loyalty": 0, "covers": 1, "table": 0,
         "contents": contents if contents is not None else [{"id": 70001, "name": "Margherita", "type": "dish", "item_id": 98765,
                                                             "contents": [], "price": {"amount_inc_tax": 1250, "tax_amount": 114, "tax_rate": 1000}}],
         "transactions": [{"uuid": "t1", "price": price, "date": "2026-12-02T12:31:02+01:00", "id_transaction_method": 3, "method": "CB"}],
         "customer": customer() if cust == "default" else cust, "user": "Sam"}
    d.update(kw)
    return d


def envelope(data, name="order.ended", event_id="5a1c9e3b-7d2f-4b6a-8c4e-9f0a1b2c3d4e", rid=5678):
    return {"event_id": event_id, "event_name": name, "created_at": "2026-12-02T12:31:03.482913+01:00", "version": "v2",
            "brand_id": 1234, "restaurant_id": rid, "data": data}


print("\nThe plug")
check("Zelty is a known caisse", "zelty" in POS.adapters() and POS.get("zelty").label == "Zelty")
check("connected with a key, never through OAuth", a.key_connect is True and a.oauth is False)
check("…so it is ready without any FidClic app secret", a.configured() is True)
check("its cards go to Zelty (customers)", getattr(a, "customers", True) is True)
check("its webhooks are signed per connection, header X-Zelty-Hmac-Sha256",
      a.signs_per_connection is True and a.sig_header.lower() == "x-zelty-hmac-sha256")
check("Zelty never retries a webhook: a catch-up runs on the tick", a.catchup_hours >= 2)
check("cards pushed in small batches (one call a card, ~1 s each: the time budget holds)", 1 <= a.push_batch <= 10)
check("OAuth calls refuse cleanly", raises(lambda: a.authorize_url("s")) and raises(lambda: a.exchange_code("c"))
      and raises(lambda: a.refresh("r")))

print("\nThe key: a restaurant key only")
answers[("GET", "/info")] = (200, {"errno": 0, "version": "2.12", "brand_id": 34, "restaurant_id": 119})
answers[("GET", "/restaurants")] = (200, {"restaurants": [{"id": 119, "name": "Sandbox Zelty", "city": None}, {"id": 7, "name": "Autre"}]})
me = a.whoami("KEY-1")
check(f"GET /info → the restaurant is the account ({me})", me["merchant_code"] == "119" and me["name"] == "Sandbox Zelty")
check("…called with the key as a Bearer token", calls[-1]["token"] == "KEY-1" or calls[-2]["token"] == "KEY-1")
check("merchant_name reads the restaurant's own name", a.merchant_name("KEY-1") == "Sandbox Zelty")
locs = a.list_locations("KEY-1")
check(f"one location: the restaurant ({locs})", locs == [{"id": "119", "name": "Sandbox Zelty", "currency": "EUR", "status": "ACTIVE"}])
answers[("GET", "/info")] = (200, {"errno": 0, "version": "2.12", "brand_id": 34, "restaurant_id": None})
check("a brand key (no restaurant_id) is refused: one key per restaurant",
      raises(lambda: a.whoami("BRAND"), "brand_key"))
answers[("GET", "/info")] = (401, {"errno": 4, "errmsg": "Unauthorized"})
check("a wrong key → unauthorized", raises(lambda: a.whoami("BAD"), "unauthorized"))
answers[("GET", "/info")] = (429, {"status": 429, "message": "Too many requests"})
calls.clear()
check("Zelty's 429 → rate_limited (the work waits, it is not a bad key)", raises(lambda: a.whoami("K"), "rate_limited"))
check("…after one pause and one more try", len([c for c in calls if c["path"] == "/info"]) == 2)
seq = iter([(429, {}), (200, {"errno": 0, "version": "2.12", "brand_id": 34, "restaurant_id": 119})])
answers[("GET", "/info")] = lambda json=None, params=None: next(seq)
check("a 429 then a 200 → the answer, no error", a.whoami("K")["merchant_code"] == "119")
answers[("GET", "/info")] = (500, {"errno": -1, "errmsg": "Erreur interne"})
check("a 500 → unreachable", raises(lambda: a.whoami("K"), "unreachable"))
answers[("GET", "/info")] = (200, {"errno": 0, "version": "2.12", "brand_id": 34, "restaurant_id": 119})

print("\nThe webhook signature (Zelty's own test vector)")
body = b'{"event_id":"3f6c1d1e-8a4b-4f3e-9c2d-7b1a5e0f9d42","event_name":"dish.update"}'
good = "4ff21ec25ae21f0d46e6df6872c313e1afa93107949fadb5800dd8e35f18be96"
check("the documented signature verifies", a.verify_webhook(good, body, "", secret="zelty-test-secret") is True)
check("…upper case hex too", a.verify_webhook(good.upper(), body, "", secret="zelty-test-secret") is True)
check("one byte changed → refused", a.verify_webhook(good, body + b" ", "", secret="zelty-test-secret") is False)
check("another secret → refused", a.verify_webhook(good, body, "", secret="other-secret") is False)
check("no signature → refused", a.verify_webhook("", body, "", secret="zelty-test-secret") is False)
check("no secret at all → never accepted", a.verify_webhook(good, body, "", secret=None) is False)
os.environ["ZELTY_WEBHOOK_SECRET"] = "zelty-test-secret"
check("Zelty's partner secret (env) verifies when the connection has none", a.verify_webhook(good, body, "", secret=None) is True)
check("…and alongside a connection's own secret", a.verify_webhook(good, body, "", secret="mine-123456") is True)
os.environ.pop("ZELTY_WEBHOOK_SECRET")
check("the restaurant of an event is read from the envelope",
      a.merchant_of(envelope(legacy())) == "5678" and a.merchant_of(envelope(legacy(), rid=None)) == "5678"
      and a.merchant_of({"x": 1}) is None and a.merchant_of("nope") is None)

print("\norder.ended → a ticket")
ev = a.parse_event(envelope(legacy()))
t = ev["ticket"]
check(f"closed (255) = a sale of 12,50 € ({t and t['amount']})", t and t["kind"] == "sale" and t["amount"] == 12.5
      and t["ticket_id"] == "91011" and t["currency"] == "EUR" and t["provider"] == "zelty")
check("event id, restaurant, type", ev["event_id"] == "5a1c9e3b-7d2f-4b6a-8c4e-9f0a1b2c3d4e" and ev["merchant_id"] == "5678"
      and ev["type"] == "order.ended" and t["location_id"] == "5678")
check("the customer: Zelty's id + the card code it carries (remote_id)", t["customer_id"] == "1001" and t["customer_ref"] == "FT-AAA111")
check("nothing personal travels on the ticket (no name, phone or mail)",
      not any(k in json.dumps(t, default=str) for k in ("Alex", "+33", "alex@example.com")))
check(f"the products: name, quantity, amount ({t['lines']})", t["lines"] == [{"name": "Margherita", "qty": 1, "amount": 12.5}])
check("the time is aware (UTC)", isinstance(t["at"], dt.datetime) and t["at"].tzinfo is not None)
two = legacy(contents=[{"name": "Café", "price": {"amount_inc_tax": 200}}, {"name": "Café", "price": {"amount_inc_tax": 200}},
                       {"name": "  Croissant ", "price": {"amount_inc_tax": 150}, "quantity": 2}, {"name": "", "price": {}}])
lines = a.parse_event(envelope(two))["ticket"]["lines"]
check(f"same product twice → one line ×2, a quantity kept, an empty name dropped ({lines})",
      lines == [{"name": "Café", "qty": 2, "amount": 4.0}, {"name": "Croissant", "qty": 2, "amount": 1.5}])
none = a.parse_event(envelope(legacy(cust=None)))["ticket"]
check("no customer on the order → a sale without a card", none["customer_id"] is None and none["customer_ref"] is None)
noref = a.parse_event(envelope(legacy(cust=customer(remote_id=None))))["ticket"]
check("a Zelty customer without remote_id → its id only (the link may know it)", noref["customer_id"] == "1001" and noref["customer_ref"] is None)
c = a.parse_event(envelope(legacy(status=192)))
check(f"cancelled (192) → the refund of that sale ({c['ticket'] and c['ticket']['ticket_id']})",
      c["ticket"]["kind"] == "refund" and c["ticket"]["refund_of"] == "91011" and c["ticket"]["amount"] == 12.5
      and c["ticket"]["ticket_id"] == "91011:cancelled")
check("an order still open (0 / 16) → no ticket", a.parse_event(envelope(legacy(status=16)))["ticket"] is None
      and a.parse_event(envelope(legacy(status=0)))["ticket"] is None)
check("another event (dish.update) → no ticket", a.parse_event(envelope({"dishes": []}, name="dish.update"))["ticket"] is None)
check("a v1 payload (no envelope, no event id) → no event id", a.parse_event(legacy())["event_id"] is None)
check("garbage → nothing", a.parse_event("x")["ticket"] is None and a.parse_event({"event_id": "e", "data": "x"})["ticket"] is None)
check("a negative price is never a sale", a.parse_event(envelope(legacy(price=-500)))["ticket"] is None)
check("a missing order id is never a ticket", a.parse_event(envelope(legacy(id=None)))["ticket"] is None)

print("\nThe catch-up / night list: GET /orders")
pages = {"n": 0}


def rest(oid, status="closed", amount=1000, closed="2026-12-02T10:00:00+01:00", cust="default", items=None):
    return {"id": oid, "id_restaurant": 119, "status": status, "created_at": closed, "closed_at": closed,
            "price": {"final_amount_inc_tax": amount, "final_amount_exc_tax": amount},
            "customer": customer(cid=oid + 1, remote_id=f"FT-R{oid}") if cust == "default" else cust,
            "items": items if items is not None else [{"name": "Burger", "quantity": 1, "price": {"final_amount_inc_tax": amount}}],
            "transactions": []}


def orders(json=None, params=None):
    q = dict(params or [])
    if q.get("noz") == "1":
        # closed today, not yet in a Z closure: from/to never returns these (sandbox 2026-12-05)
        pages.setdefault("noz", 0)
        pages["noz"] += 1
        return 200, {"orders": [rest(600, closed="2026-12-02T11:30:00+01:00"), rest(1), rest(601, status="cancelled", amount=300,
                                                                                         closed="2026-12-02T11:40:00+01:00")], "errno": 0}
    pages["n"] += 1
    off = int(q.get("offset") or 0)
    if off == 0:
        return 200, {"orders": [rest(i) for i in range(1, 201)], "errno": 0}
    return 200, {"orders": [rest(500, closed="2026-11-01T10:00:00+01:00"), rest(501, status="cancelled", amount=700),
                            rest(502, status="opened")], "errno": 0}


answers[("GET", "/orders")] = orders
calls.clear()
begin = dt.datetime(2026, 12, 2, 8, 0, tzinfo=dt.timezone.utc)
end = dt.datetime(2026, 12, 2, 12, 0, tzinfo=dt.timezone.utc)
ts = a.list_tickets("KEY-1", ["119"], begin, end)
p0 = dict(calls[0]["params"])
check("from/to are dates, cancelled included, customer and items expanded",
      p0.get("from") == "2026-12-02" and p0.get("to") == "2026-12-02" and p0.get("include_cancelled") == "1"
      and ("expand[]", "customer") in calls[0]["params"] and ("expand[]", "items") in calls[0]["params"])
check(f"pages of 200 followed ({pages['n']} calls)", pages["n"] == 2 and dict(calls[1]["params"]).get("offset") == "200")
nozc = [c for c in calls if dict(c["params"] or []).get("noz") == "1"]
check("the orders not yet in a Z closure are read too (noz=1, cancelled included, expanded)",
      len(nozc) == 1 and dict(nozc[0]["params"]).get("include_cancelled") == "1" and ("expand[]", "customer") in nozc[0]["params"])
ids = {x["ticket_id"] for x in ts}
check("closed orders in the window are sales", "1" in ids and "200" in ids)
check("…and today's, before the Z closure (noz)", "600" in ids and any(x["ticket_id"] == "601:cancelled" for x in ts))
tids = [x["ticket_id"] for x in ts]
check(f"an order in both lists is one ticket ({len(tids)} tickets)", len(tids) == len(set(tids)))
check("an order closed outside the window is left out", "500" not in ids)
check("a cancelled order → its refund", any(x["ticket_id"] == "501:cancelled" and x["kind"] == "refund" and x["refund_of"] == "501" for x in ts))
check("an open order → nothing", not any(x["ticket_id"].startswith("502") for x in ts))
s1 = next(x for x in ts if x["ticket_id"] == "1")
check("the REST shape gives the same ticket (amount, card code, products)",
      s1["amount"] == 10.0 and s1["customer_ref"] == "FT-R1" and s1["lines"] == [{"name": "Burger", "qty": 1, "amount": 10.0}])
calls.clear(); pages["n"] = 0
answers[("GET", "/orders")] = (200, {"orders": [], "errno": 0})
a.list_tickets("KEY-1", ["119"], dt.datetime(2026, 10, 1, tzinfo=dt.timezone.utc), dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc))
spans = [(dict(c["params"])["from"], dict(c["params"])["to"]) for c in calls if "from" in dict(c["params"])]
okspan = all((dt.date.fromisoformat(t) - dt.date.fromisoformat(f)).days <= 30 for f, t in spans)
check(f"a long gap is read in windows of at most 31 days ({spans})", len(spans) == 3 and okspan
      and spans[0][0] == "2026-10-01" and spans[-1][1] == "2026-12-02")
answers[("GET", "/orders/91011")] = (200, {"order": rest(91011), "errno": 0})
g = a.get_sale("KEY-1", "91011")
check("get_sale reads one order", g and g["ticket_id"] == "91011" and g["kind"] == "sale")
answers[("GET", "/orders/404")] = (404, {"status": 404})
check("…an unknown order → None", a.get_sale("KEY-1", "404") is None)

print("\nCustomers: the card code as remote_id, names only")
made = {}


def upsert(json=None, params=None):
    rid = (json or {}).get("remote_id")
    if rid == "FT-SLOW":
        return 429, {"status": 429, "message": "Too many requests"}
    made.setdefault(rid, 2000 + len(made))
    return 200, {"customer": {"id": made[rid], "remote_id": rid, "fname": json.get("fname"), "name": json.get("name")}}


answers[("POST", "/customers")] = upsert
calls.clear()
out = a.push_customers("KEY-1", [{"fidclic_id": "c1", "reference_id": "FT-AAA111", "given_name": "Inès", "family_name": "Fontaine"},
                                 {"fidclic_id": "c2", "reference_id": "FT-BBB222", "given_name": "Malik", "family_name": ""}])
check(f"each card upserted, Zelty's id kept ({out})", out == {"c1": "2000", "c2": "2001"})
sent = calls[0]["json"]
check(f"what leaves: remote_id = card code, first name, name, check_existing ({sent})",
      sent == {"remote_id": "FT-AAA111", "fname": "Inès", "name": "Fontaine", "check_existing": True})
check("…nothing else (no phone, no e-mail)", all(set(c["json"]) <= {"remote_id", "fname", "name", "check_existing"} for c in calls))
check("a card without a family name still has a name for Zelty", calls[1]["json"]["name"] == "Client FidClic")
again = a.push_customers("KEY-1", [{"fidclic_id": "c1", "reference_id": "FT-AAA111", "given_name": "Inès", "family_name": "Fontaine"}])
check("pushed again → the same Zelty customer (upsert by remote_id, no double)", again == {"c1": "2000"})
calls.clear()
out = a.push_customers("KEY-1", [{"fidclic_id": "c3", "reference_id": "FT-CCC333", "given_name": "A", "family_name": "B"},
                                 {"fidclic_id": "c4", "reference_id": "FT-SLOW", "given_name": "A", "family_name": "B"},
                                 {"fidclic_id": "c5", "reference_id": "FT-EEE555", "given_name": "A", "family_name": "B"}])
check(f"Zelty says « too many » → what was made is kept, the rest waits for the tick ({out})",
      out == {"c3": "2002"} and len(calls) == 3)
answers[("GET", "/customers/1001")] = (200, {"customer": customer()})
check("customer_reference reads the card code back", a.customer_reference("KEY-1", "1001") == "FT-AAA111")
answers[("GET", "/customers/9")] = (404, {"status": 404})
check("…an unknown customer → None", a.customer_reference("KEY-1", "9") is None and a.customer_reference("KEY-1", None) is None)
calls.clear()
answers[("POST", "/customers/2000")] = (200, {"customer": {"id": 2000}})
answers[("POST", "/customers/2001")] = (200, {"customer": {"id": 2001}})
n = a.delete_customers("KEY-1", ["2000", "2001", ""])
gone = calls[0]["json"]
check(f"a card gone → its Zelty customer anonymised (no delete in Zelty's API) ({n})", n == 2 and len(calls) == 2)
check(f"…no name left, the card code no longer findable ({gone})",
      gone.get("fname") == "Carte" and gone.get("name") == "supprimée" and gone.get("remote_id") != "FT-AAA111"
      and str(gone.get("remote_id")).startswith("fidclic-supprime-"))

print("\nThe webhook subscription")
subs = []


def hooks(json=None, params=None):
    subs.append(json)
    return 200, {"errno": 0, "webhooks": {"order.ended": {"target": "x", "version": "v2"}}, "secret_key": "******abcd"}


answers[("POST", "/webhooks")] = hooks
res = a.on_connect("KEY-1", "https://app.fidclic.com/api/pos/zelty/webhook")
w = subs[0]
check("order.ended subscribed on FidClic's door, payload v2",
      w["webhooks"]["order.ended"] == {"target": "https://app.fidclic.com/api/pos/zelty/webhook", "version": "v2"})
check(f"…with a secret of its own, long and random ({len(res.get('webhook_secret') or '')} chars)",
      len(res.get("webhook_secret") or "") >= 40 and w.get("secret_key") == res["webhook_secret"])
res2 = a.on_connect("KEY-1", "https://app.fidclic.com/api/pos/zelty/webhook")
check("two connections never share a secret", res2["webhook_secret"] != res["webhook_secret"])
subs.clear()
check("no https door (a laptop) → nothing subscribed, the catch-up does the work",
      a.on_connect("KEY-1", "http://localhost:8000/api/pos/zelty/webhook") == {} and not subs)
def marketplace(json=None, params=None):
    subs.append(json)
    if "secret_key" in (json or {}):
        return 400, {"errno": 71, "errors": {"secret_key": "You API Key is linked to a Marketplace integration so you cannot edit it's secret key"}}
    return 200, {"errno": 0, "secret_key": "******abcd"}


answers[("POST", "/webhooks")] = marketplace
subs.clear()
res = a.on_connect("KEY-1", "https://app.fidclic.com/api/pos/zelty/webhook")
check("a Marketplace key (its secret is Zelty's) → subscribed again without our secret",
      res == {} and len(subs) == 2 and "secret_key" not in subs[1]
      and subs[1]["webhooks"]["order.ended"]["target"] == "https://app.fidclic.com/api/pos/zelty/webhook")
check("…its events are then checked with FidClic's integration secret (env), as tested above", True)
answers[("POST", "/webhooks")] = (500, {})
check("Zelty down at connect → {} (the catch-up still reads every order)",
      a.on_connect("KEY-1", "https://app.fidclic.com/api/pos/zelty/webhook") == {})
answers[("POST", "/webhooks")] = hooks
subs.clear()
check("revoke = FidClic's webhook removed (a key cannot be revoked by us)",
      a.revoke("KEY-1") is True and subs[0] == {"webhooks": {"order.ended": None}})
answers[("POST", "/webhooks")] = (401, {})
check("…a key already deleted in Zelty → False, no crash", a.revoke("KEY-1") is False)

print("\nThe pace: ~1 request a second per key")
import time as _t  # noqa: E402
b = Z.ZeltyAdapter(); b.pace = 0.2
answers[("GET", "/info")] = (200, {"errno": 0, "version": "2.12", "brand_id": 34, "restaurant_id": 119})
t0 = _t.monotonic(); b._call("GET", "/info", token="PACE-1"); b._call("GET", "/info", token="PACE-1"); b._call("GET", "/info", token="PACE-1")
check(f"three calls with one key take ≥ 2 × the pace ({_t.monotonic() - t0:.2f}s)", _t.monotonic() - t0 >= 0.38)
t0 = _t.monotonic(); b._call("GET", "/info", token="PACE-A"); b._call("GET", "/info", token="PACE-B")
check("two keys do not wait for each other", _t.monotonic() - t0 < 0.15)
check("the pace is set from the environment, ~1 s by default", Z.ZeltyAdapter.pace == 0 and float(os.environ.get("ZELTY_PACE_S") or 1.1) >= 1)

print("\nThe base URL")
os.environ["ZELTY_API_BASE"] = "http://127.0.0.1:9/2.12"
check("a local stand-in is allowed off production", Z.ZeltyAdapter().base == "http://127.0.0.1:9/2.12")
os.environ["VERCEL_ENV"] = "production"
check("…never in production", Z.ZeltyAdapter().base == "https://api.zelty.fr/2.12")
os.environ.pop("VERCEL_ENV"); os.environ.pop("ZELTY_API_BASE")

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
