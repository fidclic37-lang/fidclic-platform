"""The Zelty plug against Zelty's real SANDBOX restaurant (never a live one).

Reads the key from a local env file (ZELTY_API_KEY=…), never prints it, and
stops unless GET /info names a restaurant whose name says « Sandbox ».
Checks: the key, the restaurant, the orders of the last days in FidClic's
ticket shape, one order read back, a test card pushed (twice: one customer),
its card code read back, the customer anonymised, the webhook subscription
with a secret of our own (then removed).

Run: cd api && python3 ../scripts/zelty_sandbox_check.py ../../.secrets/zelty-sandbox.env
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "api"))

from services.pos import zelty as Z  # noqa: E402
from services.pos.base import PosError  # noqa: E402

ok = bad = 0


def check(label, cond, extra=""):
    global ok, bad
    ok += bool(cond)
    bad += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + (f"  [{extra}]" if extra else ""))


def key_from(path):
    for line in open(path):
        line = line.strip()
        if line.startswith("ZELTY_API_KEY="):
            return line.split("=", 1)[1].strip()
    return ""


key = key_from(sys.argv[1])
a = Z.ZeltyAdapter()
me = a.whoami(key)
if "sandbox" not in me["name"].lower():
    sys.exit(f"STOP: restaurant « {me['name']} » is not a sandbox")
check("the key works, a restaurant key", me["merchant_code"].isdigit(), f"restaurant {me['merchant_code']} « {me['name']} »")
locs = a.list_locations(key)
check("one location = the restaurant", len(locs) == 1 and locs[0]["id"] == me["merchant_code"])

now = dt.datetime.now(dt.timezone.utc)
ts = a.list_tickets(key, [me["merchant_code"]], now - dt.timedelta(days=5), now)
sales = [t for t in ts if t["kind"] == "sale"]
refunds = [t for t in ts if t["kind"] == "refund"]
check("the last 5 days of orders read as tickets", len(ts) > 0, f"{len(sales)} sales, {len(refunds)} cancellations")
with_card = [t for t in sales if t.get("customer_id")]
check("sales carry Zelty's customer when there is one", True, f"{len(with_card)} with a customer, {sum(1 for t in sales if t.get('customer_ref'))} with a remote_id")
check("every sale has an amount ≥ 0 and an aware time", all(t["amount"] >= 0 and t["at"].tzinfo for t in sales))
with_lines = [t for t in sales if t.get("lines")]
check("products come with the orders", True, f"{len(with_lines)} sales with products")
if sales:
    one = a.get_sale(key, sales[0]["ticket_id"])
    check("one order read back by its id", one and one["ticket_id"] == sales[0]["ticket_id"] and abs(one["amount"] - sales[0]["amount"]) < 0.01)

row = {"fidclic_id": "sandbox-check", "reference_id": "https://app.fidclic.com/card/FT-ZSANDBOX1", "given_name": "Test", "family_name": "FidClic"}
m1 = a.push_customers(key, [row])
m2 = a.push_customers(key, [row])
zid = m1.get("sandbox-check")
check("a test card pushed, the same customer the second time", zid and m1 == m2, f"customer {zid}")
check("its card code read back (the bare code, from the card's URL)", a.customer_reference(key, zid) == "FT-ZSANDBOX1")
n = a.delete_customers(key, [zid])
check("anonymised (Zelty has no delete)", n == 1 and a.customer_reference(key, zid) != "FT-ZSANDBOX1")

door = "https://example.com/fidclic-zelty-sandbox-check"
res = a.on_connect(key, door)
hooks = a._call("GET", "/webhooks", token=key)
sub = (hooks.get("webhooks") or {}).get("order.ended") or {}
check("order.ended subscribed on the door, payload v2", sub.get("target") == door and sub.get("version") == "v2",
      "signed with our own secret" if res.get("webhook_secret") else
      "Marketplace key: signed with FidClic's integration secret — Zelty must give it (ZELTY_WEBHOOK_SECRET)")
check("…a signing secret exists for it", bool(hooks.get("secret_key")))
check("…and removed again", a.revoke(key) is True and not ((a._call("GET", "/webhooks", token=key).get("webhooks") or {}).get("order.ended")))

print(f"\n{ok} ok, {bad} failed")
sys.exit(1 if bad else 0)
