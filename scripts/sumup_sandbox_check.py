"""SumUp sandbox check — the real SumUp API, a SANDBOX merchant only, the virtual Solo.

What it proves on SumUp's own servers (not a fake): the API key reads the
merchant code, the readers list, a pairing code from https://virtual-solo.sumup.com,
an amount sent to that virtual Solo (Reader Checkout, with FidClic's affiliate
key), the transaction read back by its client_transaction_id, a terminate, and
the nightly history read. Nothing touches FidClic's database.

Keys live in website_antiG/.secrets/sumup-sandbox.env (never in chat, never in git):
    SUMUP_API_KEY=sup_sk_…            the SANDBOX merchant's API key
    SUMUP_AFFILIATE_APP_ID=com.fidclic.app
    SUMUP_AFFILIATE_KEY=sup_afk_…
    SUMUP_PAIRING_CODE=…              optional: the code virtual-solo shows (5 minutes)

Run: cd api && /usr/local/bin/python3 ../scripts/sumup_sandbox_check.py
"""
import os
import sys
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "api"))
ENV = os.path.expanduser("~/Desktop/website_antiG/.secrets/sumup-sandbox.env")

if os.path.exists(ENV):
    for line in open(ENV):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"'))
os.environ.pop("SUMUP_API_BASE", None)

from services.pos import sumup as SU  # noqa: E402
from services.pos.base import PosError  # noqa: E402

ok = bad = 0


def step(label, fn):
    global ok, bad
    try:
        out = fn()
        ok += 1
        print(f"  ✓ {label}" + (f" → {out}" if out not in (None, True) else ""))
        return out
    except Exception as e:                     # a check script: say what failed and go on
        bad += 1
        print(f"  ✗ {label} → {type(e).__name__}: {e}")
        return None


key = os.environ.get("SUMUP_API_KEY", "")
if not key:
    print(f"No SUMUP_API_KEY: put the sandbox key in {ENV} (never in chat).")
    sys.exit(2)
a = SU.SumUpAdapter()
print("\nThe account")
me = step("the key reads the merchant", lambda: a.whoami(key))
if not me:
    sys.exit(1)
mc = me["merchant_code"]
m = step("it is a SANDBOX merchant (never a live one)", lambda: a._call("GET", f"/v1/merchants/{mc}", token=key).get("sandbox"))
if m is not True:
    print("  ✗ not a sandbox merchant: stopping here, nothing is sent to a real terminal.")
    sys.exit(1)

print("\nThe readers")
readers = step("list readers", lambda: [f"{r['name']} ({r['model']}, {r['status']})" for r in a.list_readers(key, mc)]) or []
code = os.environ.get("SUMUP_PAIRING_CODE", "").strip()
if code:
    step("pair the virtual Solo", lambda: a.pair_reader(key, mc, code, "FidClic test"))
solo = next((r for r in a.list_readers(key, mc) if r["model"] in ("virtual-solo", "solo") and r["status"] == "paired"), None)
if not solo:
    print("  ! no paired Solo: open https://virtual-solo.sumup.com, take its pairing code, set SUMUP_PAIRING_CODE and run again.")
    print(f"\n{ok} ok, {bad} failed")
    sys.exit(1 if bad else 0)
step("reader status", lambda: a.reader_status(key, mc, solo["id"]))

print("\nAn amount to the Solo")
if not a.pay_ready():
    print("  ! no SUMUP_AFFILIATE_APP_ID / SUMUP_AFFILIATE_KEY: create it at me.sumup.com › Affiliate keys.")
else:
    sent = step("12,34 € sent to the virtual Solo", lambda: a.checkout(key, mc, solo["id"], 12.34, "EUR", "FidClic test", None,
                                                                    "pay_sandbox_" + str(int(time.time()))))
    if sent:
        print("    → on virtual-solo.sumup.com, pay it now (60 s)…")
        tx = None
        for _ in range(30):
            time.sleep(3)
            tx = a.transaction(key, mc, sent["client_transaction_id"])
            if tx and tx["status"] != "PENDING":
                break
        def read_back():
            if not tx:
                raise RuntimeError("SumUp has no transaction for it (not paid on the virtual Solo?)")
            return f"{tx['status']} {tx['amount']} {tx['currency']}"
        step("the transaction read back by its client_transaction_id", read_back)
        step("the checkout state", lambda: a.checkout_state(key, mc, solo["id"], sent["checkout_id"]))
    sent2 = step("11,00 € (SumUp's declined test amount)", lambda: a.checkout(key, mc, solo["id"], 11.0, "EUR", "FidClic test", None,
                                                                          "pay_sandbox_d" + str(int(time.time()))))
    if sent2:
        time.sleep(5)
        step("terminate while it waits", lambda: a.terminate(key, mc, solo["id"]))

print("\nThe nightly list")
step("history since yesterday", lambda: f"{len(a.list_tickets(key, [mc], datetime.now(timezone.utc) - timedelta(days=1), datetime.now(timezone.utc)))} tickets")

print(f"\n{ok} ok, {bad} failed")
sys.exit(1 if bad else 0)
