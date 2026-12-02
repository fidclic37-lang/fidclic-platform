"""
Caisse connector — the SumUp plug alone (services/pos/sumup.py): the connect
link, the token exchange (form-encoded, merchant code read after it), the
nightly list of transactions in FidClic's ticket shape (refunds, paging,
tips, failed ones left out), and the Solo terminal calls (pair, list, send an
amount, stop it, read the answer). No database, no network: SumUp's HTTP
answers are played by a fake.

Run: cd api && /usr/local/bin/python3 tests/test_pos_sumup_adapter.py
"""
import datetime as dt
import os
import sys
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.update(SUMUP_CLIENT_ID="cc_classic_TEST", SUMUP_CLIENT_SECRET="cc_sk_classic_SECRET",
                  SUMUP_REDIRECT_URL="https://app.fidclic.com/api/pos/sumup/callback",
                  SUMUP_AFFILIATE_APP_ID="com.fidclic.app", SUMUP_AFFILIATE_KEY="sup_afk_TEST")
os.environ.pop("SUMUP_API_BASE", None)
os.environ.pop("VERCEL_ENV", None)

from services.pos import sumup as SU  # noqa: E402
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


def fake(method, path, token=None, json=None, params=None, form=None):
    calls.append({"method": method, "path": path, "token": token, "json": json, "params": params, "form": form})
    hit = answers.get((method, path))
    if callable(hit):
        return hit(json=json, params=params, form=form)
    return hit if hit is not None else (404, {"error_code": "NOT_FOUND", "message": "Not found"})


SU.SumUpAdapter.http = staticmethod(fake)
a = SU.SumUpAdapter()


def tx(tid="TX1", amount=12.5, status="SUCCESSFUL", typ="PAYMENT", refunded=0.0, tip=0.0, at="2026-11-30T10:15:00.000Z", **extra):
    t = {"id": tid, "transaction_code": "TCODE" + tid, "amount": amount, "currency": "EUR", "status": status, "type": typ,
         "timestamp": at, "payment_type": "POS", "refunded_amount": refunded, "tip_amount": tip}
    t.update(extra)
    return t


print("\nThe plug is known to the frame")
check("POS.get('sumup') gives the SumUp plug", isinstance(POS.get("sumup"), SU.SumUpAdapter))
check("Square is still there", POS.get("square") is not None)
check("SumUp has no customers to push (the frame skips the card sync)", a.customers is False)
check("its tokens live one hour: refreshed well before (≤ 30 min ahead)", a.refresh_before <= dt.timedelta(minutes=30))
check("configured with a client id + secret", a.configured())
check("Solo ready with an affiliate app id + key", a.pay_ready())
old = os.environ.pop("SUMUP_AFFILIATE_KEY")
check("…not without the affiliate key", not SU.SumUpAdapter().pay_ready())
os.environ["SUMUP_AFFILIATE_KEY"] = old

print("\nThe switch (hidden on Vercel until SUMUP_ENABLED, user 2026-12-01)")
os.environ.pop("VERCEL", None)
os.environ.pop("SUMUP_ENABLED", None)
check("on a laptop SumUp is offered without a switch", POS.offered("sumup"))
check("…written any way (« SumUp »)", POS.offered(" SumUp "))
check("an unknown caisse is never offered", not POS.offered("tiller") and not POS.offered("") and not POS.offered(None))
os.environ["VERCEL"] = "1"
check("on Vercel without the switch: hidden", not POS.offered("sumup"))
check("…Square has no switch: always offered", POS.offered("square"))
for v, want in (("1", True), ("true", True), ("ON", True), (" yes ", True), ("0", False), ("off", False),
                ("no", False), ("", False), ("enabled", False), ("2", False)):
    os.environ["SUMUP_ENABLED"] = v
    check(f"SUMUP_ENABLED={v!r} → {'on' if want else 'off'}", POS.offered("sumup") is want)
os.environ.pop("SUMUP_ENABLED")
os.environ.pop("VERCEL")

print("\nWhere it talks to")
check("SumUp's one API host", a.base == "https://api.sumup.com")
os.environ["SUMUP_API_BASE"] = "http://127.0.0.1:8899/"
check("a local stand-in for e2e (not production)", SU.SumUpAdapter().base == "http://127.0.0.1:8899")
os.environ["VERCEL_ENV"] = "production"
check("…ignored in production", SU.SumUpAdapter().base == "https://api.sumup.com")
os.environ.pop("VERCEL_ENV")
os.environ.pop("SUMUP_API_BASE")

print("\nConnect link (OAuth)")
url = a.authorize_url("STATE123")
q = parse_qs(urlsplit(url).query)
check("goes to api.sumup.com/authorize", url.startswith("https://api.sumup.com/authorize?"))
check("code flow, our client id, our redirect, the state", q.get("response_type") == ["code"] and q.get("client_id") == ["cc_classic_TEST"]
      and q.get("redirect_uri") == ["https://app.fidclic.com/api/pos/sumup/callback"] and q.get("state") == ["STATE123"])
scopes = (q.get("scope") or [""])[0].split()
check("asks the readers + transactions + profile scopes", {"readers.read", "readers.write", "transactions.history", "user.profile_readonly"} <= set(scopes))
check("never the secret in the link", "SECRET" not in url)

print("\nCode → tokens (+ merchant code)")
answers[("POST", "/token")] = (200, {"access_token": "AT-1", "refresh_token": "RT-1", "expires_in": 3599, "token_type": "Bearer"})
answers[("GET", "/v0.1/me")] = (200, {"merchant_profile": {"merchant_code": "MCODE1", "company_name": "Burger SAS",
                                                         "doing_business_as": {"business_name": "Burger Lumière"}}})
before = dt.datetime.now(dt.timezone.utc)
tok = a.exchange_code("the-code")
post = [c for c in calls if c["path"] == "/token"][-1]
check("the token call is form-encoded (not JSON) with the code + secret", post["form"] and post["form"].get("grant_type") == "authorization_code"
      and post["form"].get("code") == "the-code" and post["form"].get("client_secret") == "cc_sk_classic_SECRET" and not post["json"])
check("…and our redirect", post["form"].get("redirect_uri") == "https://app.fidclic.com/api/pos/sumup/callback")
check("tokens come back", tok["access_token"] == "AT-1" and tok["refresh_token"] == "RT-1")
check("expires_at ≈ now + 1 h", before + dt.timedelta(minutes=55) < tok["expires_at"] < before + dt.timedelta(minutes=61))
check("merchant_id = SumUp's merchant code (read with the new token)", tok["merchant_id"] == "MCODE1"
      and [c for c in calls if c["path"] == "/v0.1/me"][-1]["token"] == "AT-1")
answers[("POST", "/token")] = (400, {"error": "invalid_grant", "error_description": "bad code"})
try:
    a.exchange_code("bad")
    check("a refused code raises", False)
except B.PosError as e:
    check("a refused code raises PosError (4xx)", e.status == 400)
answers[("POST", "/token")] = (200, {"token_type": "Bearer"})
try:
    a.exchange_code("x")
    check("no token → PosError no_token", False)
except B.PosError as e:
    check("no token → PosError no_token", e.code == "no_token")

print("\nRefresh")
answers[("POST", "/token")] = (200, {"access_token": "AT-2", "expires_in": 3599})
r = a.refresh("RT-1")
post = [c for c in calls if c["path"] == "/token"][-1]
check("refresh_token grant, form-encoded", post["form"].get("grant_type") == "refresh_token" and post["form"].get("refresh_token") == "RT-1")
check("SumUp may keep the same refresh token: the old one is kept", r["access_token"] == "AT-2" and r["refresh_token"] == "RT-1")
answers[("POST", "/token")] = (401, {"error": "invalid_grant"})
try:
    a.refresh("RT-dead")
    check("a dead refresh token raises unauthorized", False)
except B.PosError as e:
    check("a dead refresh token raises unauthorized", e.code == "unauthorized")
check("revoke never fails (SumUp has no revoke call)", a.revoke("AT-2") is True)

print("\nThe shop")
answers[("GET", "/v1/merchants/MCODE1")] = (200, {"merchant_code": "MCODE1", "default_currency": "EUR",
                                                  "business_profile": {"name": "Burger Lumière"}, "company": {"name": "Burger SAS"}})
check("whoami → merchant code + name", a.whoami("AT-2") == {"merchant_code": "MCODE1", "name": "Burger Lumière"})
check("merchant_name", a.merchant_name("AT-2") == "Burger Lumière")
locs = a.list_locations("AT-2")
check("one location = the SumUp account (readers map to stores, not locations)", len(locs) == 1 and locs[0]["id"] == "MCODE1")
answers[("GET", "/v0.1/me")] = (200, {"merchant_profile": {"merchant_code": "MCODE9", "company_name": "Sans Nom SAS"}})
check("no trade name → the company name", a.whoami("AT-x")["name"] == "Sans Nom SAS")
answers[("GET", "/v0.1/me")] = (401, {"error_code": "NOT_AUTHORIZED"})
try:
    a.whoami("AT-dead")
    check("a dead key → unauthorized", False)
except B.PosError as e:
    check("a dead key → unauthorized", e.code == "unauthorized")

print("\nNo webhooks for in-store sales")
check("verify_webhook is never True", a.verify_webhook("sig", b"{}", "https://x") is False)
ev = a.parse_event({"event_type": "solo.transaction.updated"})
check("parse_event gives no ticket", ev["ticket"] is None and ev["revoked"] is False)
check("no customers at SumUp: reference None, push {}, delete 0",
      a.customer_reference("AT", "c1") is None and a.push_customers("AT", [{"fidclic_id": "x"}]) == {} and a.delete_customers("AT", ["x"]) == 0)

print("\nThe nightly list (transactions history)")
answers[("GET", "/v0.1/me")] = (200, {"merchant_profile": {"merchant_code": "MCODE1", "company_name": "Burger SAS"}})
pages = {
    None: (200, {"items": [tx("T1", 12.5), tx("T2", 30.0, status="FAILED"), tx("T3", 20.0, refunded=20.0, status="REFUNDED"),
                           tx("T4", 15.0, tip=2.0), tx("R1", 5.0, typ="REFUND")],
                 "links": [{"rel": "next", "href": "limit=100&oldest_ref=REF2&order=ascending"}]}),
    "REF2": (200, {"items": [tx("T5", 8.0, refunded=3.0), tx("T6", 9.0, status="CANCELLED")], "links": []}),
}
answers[("GET", "/v2.1/merchants/MCODE1/transactions/history")] = lambda json=None, params=None, form=None: pages[(params or {}).get("oldest_ref")]
calls.clear()
begin = dt.datetime(2026, 11, 29, 2, 0, tzinfo=dt.timezone.utc)
end = dt.datetime(2026, 11, 30, 3, 0, tzinfo=dt.timezone.utc)
ts = a.list_tickets("AT-2", ["MCODE1"], begin, end)
hist = [c for c in calls if c["path"].endswith("/transactions/history")]
check("reads by change time (a refund on an old sale is seen), 100 a page, oldest first",
      hist[0]["params"].get("changes_since") == "2026-11-29T02:00:00Z" and hist[0]["params"].get("limit") == 100
      and hist[0]["params"].get("order") == "ascending")
check("follows SumUp's own next link (not a ref we make up)", len(hist) == 2 and hist[1]["params"].get("oldest_ref") == "REF2")
sales = {t["ticket_id"]: t for t in ts if t["kind"] == "sale"}
refunds = {t["ticket_id"]: t for t in ts if t["kind"] == "refund"}
check("successful payments are sales; failed / cancelled left out", set(sales) == {"T1", "T3", "T4", "T5"})
check("a sale's shape: provider, euros, EUR, the account as location, no customer, aware time",
      sales["T1"] == {**sales["T1"], "provider": "sumup", "amount": 12.5, "currency": "EUR", "location_id": "MCODE1",
                      "customer_id": None, "refund_of": None} and sales["T1"]["at"].tzinfo is not None)
check("the tip is not the goods: 15 € with 2 € tip → 13 €", sales["T4"]["amount"] == 13.0)
check("a refunded amount → one refund ticket for that sale", refunds.get("T3:refund", {}).get("refund_of") == "T3"
      and refunds["T3:refund"]["amount"] == 20.0 and refunds.get("T5:refund", {}).get("amount") == 3.0)
check("REFUND rows are not counted twice (the sale's refunded amount says it)", "R1" not in sales and "R1" not in refunds)
check("…refunds after their sale", [t["kind"] for t in ts].index("refund") > 0)
calls.clear()
answers[("GET", "/v2.1/merchants/MCODE1/transactions/history")] = lambda json=None, params=None, form=None: (
    200, {"items": [tx("L" + str((params or {}).get("oldest_ref") or 0))], "links": [{"rel": "next", "href": f"oldest_ref={int((params or {}).get('oldest_ref') or 0) + 1}"}]})
ts = a.list_tickets("AT-2", ["MCODE1"], begin, end)
check(f"at most {SU.MAX_PAGES} pages a night", len([c for c in calls if c["path"].endswith("/history")]) == SU.MAX_PAGES)
check("no merchant code given → read with whoami", a.list_tickets("AT-2", [], begin, end) is not None)

print("\nOne transaction")
answers[("GET", "/v2.1/merchants/MCODE1/transactions")] = lambda json=None, params=None, form=None: (
    (200, tx("T9", 18.0, client_transaction_id="CT-9")) if (params or {}).get("client_transaction_id") == "CT-9" or (params or {}).get("id") == "T9"
    else (404, {"error_code": "NOT_FOUND"}))
t = a.transaction("AT-2", "MCODE1", "CT-9")
check("by client_transaction_id → id, status, euros", t and t["id"] == "T9" and t["status"] == "SUCCESSFUL" and t["amount"] == 18.0
      and t["currency"] == "EUR" and t["client_transaction_id"] == "CT-9")
check("unknown → None (not an error)", a.transaction("AT-2", "MCODE1", "CT-nope") is None)
check("get_sale by id (frame contract)", (a.get_sale("AT-2", "T9") or {}).get("ticket_id") == "T9")
check("get_sale unknown → None", a.get_sale("AT-2", "T-nope") is None)

print("\nSolo: pairing")
answers[("POST", "/v0.1/merchants/MCODE1/readers")] = lambda json=None, params=None, form=None: (
    (201, {"id": "rdr_1ABC", "name": json["name"], "status": "paired", "device": {"identifier": "DEV1", "model": "virtual-solo"}})
    if json.get("pairing_code") == "ABCD1234" else (404, {"errors": {"type": "NOT_FOUND", "detail": "No pending reader"}}))
r = a.pair_reader("AT-2", "MCODE1", "abcd1234 ", "Comptoir")
check("pairing code is trimmed + uppercased", [c for c in calls if c["path"].endswith("/readers") and c["method"] == "POST"][-1]["json"]["pairing_code"] == "ABCD1234")
check("paired → id, name, model", r == {"id": "rdr_1ABC", "name": "Comptoir", "status": "paired", "model": "virtual-solo", "identifier": "DEV1"})
try:
    a.pair_reader("AT-2", "MCODE1", "WRONG999", "X")
    check("a wrong / expired code → not_found", False)
except B.PosError as e:
    check("a wrong / expired code → not_found", e.code == "not_found")
for bad in ("", "abc", "AB CD 12 34 56", "<script>"):
    try:
        a.pair_reader("AT-2", "MCODE1", bad, "X")
        check(f"pairing code {bad!r} refused before calling SumUp", False)
    except B.PosError as e:
        check(f"pairing code {bad!r} refused before calling SumUp", e.code == "bad_pairing_code")
answers[("GET", "/v0.1/merchants/MCODE1/readers")] = (200, {"items": [{"id": "rdr_1ABC", "name": "Comptoir", "status": "paired",
                                                                      "device": {"identifier": "DEV1", "model": "solo"}}]})
check("list readers", a.list_readers("AT-2", "MCODE1") == [{"id": "rdr_1ABC", "name": "Comptoir", "status": "paired", "model": "solo", "identifier": "DEV1"}])
answers[("DELETE", "/v0.1/merchants/MCODE1/readers/rdr_1ABC")] = (204, {})
check("delete a reader", a.delete_reader("AT-2", "MCODE1", "rdr_1ABC") is True)
check("deleting one SumUp no longer has is fine", a.delete_reader("AT-2", "MCODE1", "rdr_gone") is True)
answers[("GET", "/v0.1/merchants/MCODE1/readers/rdr_1ABC/status")] = (200, {"data": {"status": "ONLINE", "state": "IDLE", "battery_level": 80}})
check("reader status", a.reader_status("AT-2", "MCODE1", "rdr_1ABC") == {"status": "ONLINE", "state": "IDLE"})

print("\nSolo: sending an amount")
answers[("POST", "/v0.1/merchants/MCODE1/readers/rdr_1ABC/checkout")] = (201, {"data": {"checkout_id": "chk_1", "client_transaction_id": "CT-1"}})
out = a.checkout("AT-2", "MCODE1", "rdr_1ABC", 18.4, "EUR", "Burger Lumière", "https://app.fidclic.com/api/pos/sumup/solo/pay_1?t=x", "pay_1")
body = [c for c in calls if c["path"].endswith("/checkout")][-1]["json"]
check("amount in cents, an integer (18,40 € → 1840)", body["total_amount"] == {"currency": "EUR", "minor_unit": 2, "value": 1840})
check("0.1 + 0.2 style floats never round wrong (12,35 € → 1235)", SU.cents(12.35) == 1235 and SU.cents(0.1 + 0.2) == 30 and SU.cents(19.99) == 1999)
check("our affiliate app id + key, our payment id as foreign id", body["affiliate"] == {"app_id": "com.fidclic.app", "key": "sup_afk_TEST", "foreign_transaction_id": "pay_1"})
check("return_url + description sent; no tips asked", body["return_url"].startswith("https://") and body["description"] == "Burger Lumière" and "tip_rates" not in body)
check("answer → checkout id + client transaction id", out == {"checkout_id": "chk_1", "client_transaction_id": "CT-1"})
a.checkout("AT-2", "MCODE1", "rdr_1ABC", 5, "EUR", "X", None, "pay_2")
check("no return_url (local, not https) → not sent", "return_url" not in [c for c in calls if c["path"].endswith("/checkout")][-1]["json"])
for code, mine in (("READER_OFFLINE", "reader_offline"), ("READER_BUSY", "reader_busy"), ("INVALID_AFFILIATE_KEY", "affiliate")):
    answers[("POST", "/v0.1/merchants/MCODE1/readers/rdr_1ABC/checkout")] = (422 if code != "INVALID_AFFILIATE_KEY" else 400,
                                                                             {"errors": {"type": code, "detail": "x"}})
    try:
        a.checkout("AT-2", "MCODE1", "rdr_1ABC", 5, "EUR", "X", None, "pay_3")
        check(f"{code} → {mine}", False)
    except B.PosError as e:
        check(f"{code} → PosError {mine}, a message naming SumUp", e.code == mine and "SumUp" in str(e))
for bad in (0, -1, 0.004, float("nan"), float("inf"), 100001):
    try:
        a.checkout("AT-2", "MCODE1", "rdr_1ABC", bad, "EUR", "X", None, "pay_4")
        check(f"amount {bad!r} refused before calling SumUp", False)
    except B.PosError as e:
        check(f"amount {bad!r} refused before calling SumUp", e.code == "bad_amount")
for bad_id in ("../../me", "rdr_1 OR 1", "", "rdr_" + "x" * 80):
    try:
        a.checkout("AT-2", "MCODE1", bad_id, 5, "EUR", "X", None, "pay_5")
        check(f"reader id {bad_id[:12]!r} refused (no path tricks)", False)
    except B.PosError as e:
        check(f"reader id {bad_id[:12]!r} refused (no path tricks)", e.code == "bad_reader")

print("\nSolo: stop, read the answer")
answers[("POST", "/v0.1/merchants/MCODE1/readers/rdr_1ABC/terminate")] = (202, {})
check("terminate → True", a.terminate("AT-2", "MCODE1", "rdr_1ABC") is True)
answers[("POST", "/v0.1/merchants/MCODE1/readers/rdr_1ABC/terminate")] = (422, {"errors": {"type": "READER_OFFLINE"}})
check("terminate on an offline reader → False (never raises)", a.terminate("AT-2", "MCODE1", "rdr_1ABC") is False)
answers[("GET", "/v0.1/merchants/MCODE1/readers/rdr_1ABC/checkout/chk_1")] = (200, {"data": {"status": "failed", "client_transaction_id": "CT-1",
                                                                                            "payment_failure_reason": "declined"}})
st = a.checkout_state("AT-2", "MCODE1", "rdr_1ABC", "chk_1")
check("checkout state: status + reason", st == {"status": "failed", "client_transaction_id": "CT-1", "reason": "declined"})
check("unknown checkout → None", a.checkout_state("AT-2", "MCODE1", "rdr_1ABC", "chk_nope") is None)

print("\nNever leaks")
answers[("GET", "/v0.1/me")] = (500, {"message": "boom AT-2"})
try:
    a.whoami("AT-2")
except B.PosError as e:
    check("an error message never carries the token", "AT-2" not in str(e))

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
