"""The SumUp plug (see base.py for what a plug gives the frame).

Environment (Vercel / local):
    SUMUP_CLIENT_ID / SUMUP_CLIENT_SECRET   the OAuth app (server only)
    SUMUP_REDIRECT_URL                      https://app.fidclic.com/api/pos/sumup/callback
    SUMUP_AFFILIATE_APP_ID / SUMUP_AFFILIATE_KEY
                                            FidClic's affiliate key (me.sumup.com › Affiliate keys):
                                            needed by every Solo payment sent from FidClic
    SUMUP_CALLBACK_BASE                     https base the Solo answers come back to (default PUBLIC_APP_URL)
    SUMUP_API_BASE                          a local stand-in for SumUp (e2e); ignored in production

What SumUp gives (developer.sumup.com, read 2026-11-30): no customer on an
in-store sale and no in-store webhook, so a card never reaches a SumUp sale
by itself. FidClic therefore sends the amount TO the terminal: the Solo
« Cloud API » (Reader Checkout) — the till scans the card in FidClic, picks
the reward, and the Solo asks for the card payment of what is left
(features/pos_pay.py). The nightly list of transactions still comes in
(every sale, no customer) like any caisse.

Amounts: the terminal wants minor units (1234 = 12,34 €); the transactions
come back in euros (10.1 = 10,10 €).
"""
from __future__ import annotations

import math
import os
import re
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode

from services.pos.base import PosError, iso, parse_time

API = "https://api.sumup.com"
# readers.* are on SumUp's endpoint pages (Create Reader Checkout says readers.write)
SCOPES = ["payments", "transactions.history", "user.profile_readonly", "readers.read", "readers.write"]
MAX_PAGES = 50                 # the nightly list reads at most 50 pages (≈ 5 000 transactions)
PAGE = 100
TIMEOUT_S = 10
MAX_AMOUNT = 100000.0          # the frame's own ceiling for one visit
READER_ID = re.compile(r"^rdr_[A-Za-z0-9]{1,60}$")
PAIRING = re.compile(r"^[A-Z0-9]{8,9}$")
CHECKOUT_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
MERCHANT = re.compile(r"^[A-Za-z0-9]{1,32}$")
SALE_STATUSES = {"SUCCESSFUL", "PAID_OUT", "REFUNDED", "CHARGE_BACK", "CHARGEBACK"}
MESSAGES = {
    "reader_offline": "Le terminal SumUp Solo est hors ligne : allumez-le et vérifiez son Wi-Fi ou sa 4G.",
    "reader_busy": "Le terminal SumUp Solo a déjà un paiement en cours : terminez-le ou annulez-le sur le terminal.",
    "affiliate": "SumUp refuse la clé d'affiliation FidClic : prévenez le support FidClic.",
}


def _env(k: str) -> str:
    return (os.environ.get(k) or "").strip()


def cents(amount: float) -> int:
    """Euros → cents, the way a cashier rounds (never 0.1 + 0.2 = 30.000000004 → 30 or 29)."""
    return int(Decimal(str(round(float(amount), 6))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)


def _codes(body: Any) -> List[str]:
    """SumUp's error shapes vary by API: {errors: {type}}, {errors: [{code}]}, {error_code}, {error}, [{error_code}]."""
    out: List[str] = []
    rows = body if isinstance(body, list) else [body]
    for b in rows:
        if not isinstance(b, dict):
            continue
        e = b.get("errors")
        for x in (e if isinstance(e, list) else [e]):
            if isinstance(x, dict):
                out += [str(x.get(k)) for k in ("type", "code", "error_code") if x.get(k)]
        out += [str(b.get(k)) for k in ("error_code", "error", "type") if isinstance(b.get(k), str)]
    return out


class SumUpAdapter:
    name = "sumup"
    label = "SumUp"
    scopes = SCOPES
    customers = False                       # no customers at SumUp: the frame skips the card sync
    refresh_before = timedelta(minutes=20)  # one-hour tokens: the 15-minute tick keeps them fresh
    key_connect = True                      # an owner may connect with a SumUp API key too
    terminal = True                         # FidClic can send an amount to its terminal (Solo)

    def __init__(self):
        self.client_id = _env("SUMUP_CLIENT_ID")
        self.secret = _env("SUMUP_CLIENT_SECRET")
        self.app_id = _env("SUMUP_AFFILIATE_APP_ID")
        self.affiliate_key = _env("SUMUP_AFFILIATE_KEY")
        self.base = API
        override = _env("SUMUP_API_BASE")
        if override and _env("VERCEL_ENV").lower() != "production":
            self.base = override.rstrip("/")

    def configured(self) -> bool:
        return bool(self.client_id and self.secret)

    def pay_ready(self) -> bool:
        return bool(self.app_id and self.affiliate_key)

    # ------------------------------------------------------------------ HTTP
    def http(self, method: str, path: str, token: Optional[str] = None, json: Optional[dict] = None,
             params: Optional[dict] = None, form: Optional[dict] = None):
        """One call to SumUp → (status, body). Replaced by a fake in tests."""
        import requests
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        try:
            r = requests.request(method, self.base + path, headers=headers, json=json, params=params, data=form,
                                 timeout=TIMEOUT_S, allow_redirects=False)
        except Exception as e:
            raise PosError(f"SumUp injoignable : {type(e).__name__}", code="unreachable")
        try:
            body = r.json() if r.content else {}
        except Exception:
            body = {}
        return r.status_code, body if isinstance(body, (dict, list)) else {}

    def _call(self, method: str, path: str, **kw) -> Any:
        status, body = self.http(method, path, **kw)
        if status >= 400:
            codes = _codes(body)
            mine = next((m for c in codes for k, m in (("READER_OFFLINE", "reader_offline"), ("READER_BUSY", "reader_busy"),
                                                       ("INVALID_AFFILIATE_KEY", "affiliate")) if c.upper() == k), None)
            if mine:
                raise PosError(MESSAGES[mine], code=mine, status=status)
            code = "unauthorized" if status in (401, 403) else ("not_found" if status == 404 else "sumup_error")
            what = ", ".join(c for c in codes if re.fullmatch(r"[A-Za-z_.\-]{1,60}", c)) or f"HTTP {status}"
            raise PosError(f"SumUp a refusé : {what}", code=code, status=status)
        return body

    # ----------------------------------------------------------------- OAuth
    def authorize_url(self, state: str) -> str:
        q = {"response_type": "code", "client_id": self.client_id, "scope": " ".join(SCOPES), "state": state}
        redirect = _env("SUMUP_REDIRECT_URL")
        if redirect:
            q["redirect_uri"] = redirect
        return f"{API}/authorize?{urlencode(q)}"

    def _tokens(self, body: Dict[str, Any], keep_refresh: str = "") -> Dict[str, Any]:
        if not isinstance(body, dict) or not body.get("access_token"):
            raise PosError("SumUp n'a pas donné de jeton.", code="no_token")
        try:
            life = max(60, int(body.get("expires_in") or 3600))
        except (TypeError, ValueError):
            life = 3600
        return {"access_token": body["access_token"], "refresh_token": body.get("refresh_token") or keep_refresh,
                "expires_at": datetime.now(timezone.utc) + timedelta(seconds=life), "merchant_id": ""}

    def exchange_code(self, code: str) -> Dict[str, Any]:
        f = {"grant_type": "authorization_code", "client_id": self.client_id, "client_secret": self.secret, "code": code}
        redirect = _env("SUMUP_REDIRECT_URL")
        if redirect:
            f["redirect_uri"] = redirect
        tok = self._tokens(self._call("POST", "/token", form=f))
        tok["merchant_id"] = self.whoami(tok["access_token"])["merchant_code"]
        return tok

    def refresh(self, refresh_token: str) -> Dict[str, Any]:
        return self._tokens(self._call("POST", "/token", form={
            "grant_type": "refresh_token", "client_id": self.client_id, "client_secret": self.secret,
            "refresh_token": refresh_token}), keep_refresh=refresh_token)

    def revoke(self, access_token: str) -> bool:
        return True                          # SumUp documents no revoke call: the owner removes the app in SumUp

    # ---------------------------------------------------------------- shop
    def whoami(self, token: str) -> Dict[str, str]:
        p = (self._call("GET", "/v0.1/me", token=token) or {}).get("merchant_profile") or {}
        mc = str(p.get("merchant_code") or "")
        if not MERCHANT.match(mc):
            raise PosError("SumUp n'a pas donné le code du commerçant.", code="no_merchant")
        name = ((p.get("doing_business_as") or {}).get("business_name") or "").strip()
        if not name:
            try:
                m = self._call("GET", f"/v1/merchants/{mc}", token=token) or {}
                name = ((m.get("business_profile") or {}).get("name") or (m.get("company") or {}).get("name") or "").strip()
            except PosError:
                name = ""
        return {"merchant_code": mc, "name": (name or str(p.get("company_name") or "") or "SumUp")[:120]}

    def merchant_name(self, token: str) -> str:
        return self.whoami(token)["name"]

    def list_locations(self, token: str) -> List[Dict[str, Any]]:
        me = self.whoami(token)
        return [{"id": me["merchant_code"], "name": me["name"], "currency": "EUR", "status": "ACTIVE"}]

    # -------------------------------------------------------------- webhook
    def verify_webhook(self, signature: str, raw_body: bytes, url: str) -> bool:
        return False                         # SumUp sends no in-store sale webhook

    def parse_event(self, payload: Any) -> Dict[str, Any]:
        return {"event_id": None, "merchant_id": None, "type": None, "ticket": None, "revoked": False}

    # -------------------------------------------------------- transactions
    def _sale(self, t: Dict[str, Any], mc: str) -> Optional[Dict[str, Any]]:
        if not isinstance(t, dict) or not t.get("id"):
            return None
        if str(t.get("type") or "PAYMENT").upper() != "PAYMENT" or str(t.get("status") or "").upper() not in SALE_STATUSES:
            return None
        try:
            amount = float(t.get("amount") or 0) - float(t.get("tip_amount") or 0)
        except (TypeError, ValueError):
            return None
        return {"provider": self.name, "ticket_id": str(t["id"]), "kind": "sale", "amount": round(max(amount, 0.0), 2),
                "currency": str(t.get("currency") or "EUR").upper(), "location_id": mc, "customer_id": None, "refund_of": None,
                "at": parse_time(t.get("timestamp")) or datetime.now(timezone.utc)}

    def _refund(self, t: Dict[str, Any], sale: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            back = float(t.get("refunded_amount") or 0)
        except (TypeError, ValueError):
            back = 0.0
        if back <= 0:
            return None
        return {**sale, "ticket_id": f"{sale['ticket_id']}:refund", "kind": "refund", "amount": round(back, 2),
                "refund_of": sale["ticket_id"], "at": sale["at"]}

    def list_tickets(self, token: str, location_ids: List[str], begin: datetime, end: datetime) -> List[Dict[str, Any]]:
        mc = (location_ids or [None])[0] or self.whoami(token)["merchant_code"]
        sales: List[Dict[str, Any]] = []
        refunds: List[Dict[str, Any]] = []
        params: Dict[str, Any] = {"changes_since": iso(begin), "limit": PAGE, "order": "ascending"}
        for _ in range(MAX_PAGES):
            body = self._call("GET", f"/v2.1/merchants/{mc}/transactions/history", token=token, params=params) or {}
            for t in body.get("items") or []:
                s = self._sale(t, mc)
                if s:
                    sales.append(s)
                    r = self._refund(t, s)
                    if r:
                        refunds.append(r)
            nxt = next((l.get("href") for l in body.get("links") or [] if isinstance(l, dict) and l.get("rel") == "next"), None)
            if not nxt:
                break
            params = dict(parse_qsl(nxt.split("?", 1)[-1]))
            if "changes_since" not in params:
                params["changes_since"] = iso(begin)
        return sales + refunds

    def _tx(self, t: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": str(t.get("id") or ""), "status": str(t.get("status") or "").upper(),
                "amount": round(float(t.get("amount") or 0), 2), "tip": round(float(t.get("tip_amount") or 0), 2),
                "currency": str(t.get("currency") or "").upper(), "merchant_code": t.get("merchant_code"),
                "client_transaction_id": t.get("client_transaction_id"), "foreign_transaction_id": t.get("foreign_transaction_id"),
                "at": parse_time(t.get("timestamp")) or datetime.now(timezone.utc)}

    def _find_tx(self, token: str, mc: str, **q) -> Optional[Dict[str, Any]]:
        try:
            t = self._call("GET", f"/v2.1/merchants/{mc}/transactions", token=token, params=q)
        except PosError as e:
            if e.code == "not_found":
                return None
            raise
        return t if isinstance(t, dict) and t.get("id") else None

    def transaction(self, token: str, mc: str, client_transaction_id: str) -> Optional[Dict[str, Any]]:
        t = self._find_tx(token, mc, client_transaction_id=client_transaction_id)
        return self._tx(t) if t else None

    def get_sale(self, token: str, ticket_id: str) -> Optional[Dict[str, Any]]:
        mc = self.whoami(token)["merchant_code"]
        t = self._find_tx(token, mc, id=ticket_id)
        return self._sale(t, mc) if t else None

    # ------------------------------------------------------------ customers
    def customer_reference(self, token: str, customer_id: Optional[str]) -> Optional[str]:
        return None

    def push_customers(self, token: str, rows: List[Dict[str, Any]]) -> Dict[str, str]:
        return {}

    def delete_customers(self, token: str, customer_ids: List[str]) -> int:
        return 0

    # ------------------------------------------------------------ the Solo
    @staticmethod
    def _rid(reader_id: str) -> str:
        if not isinstance(reader_id, str) or not READER_ID.match(reader_id):
            raise PosError("Terminal inconnu.", code="bad_reader")
        return reader_id

    @staticmethod
    def _reader(r: Dict[str, Any]) -> Dict[str, Any]:
        dev = r.get("device") or {}
        return {"id": str(r.get("id") or ""), "name": str(r.get("name") or "")[:80], "status": str(r.get("status") or ""),
                "model": str(dev.get("model") or ""), "identifier": str(dev.get("identifier") or "")}

    def list_readers(self, token: str, mc: str) -> List[Dict[str, Any]]:
        body = self._call("GET", f"/v0.1/merchants/{mc}/readers", token=token) or {}
        return [self._reader(r) for r in body.get("items") or [] if isinstance(r, dict) and r.get("id")]

    def pair_reader(self, token: str, mc: str, pairing_code: str, name: str) -> Dict[str, Any]:
        code = (pairing_code or "").strip().upper()
        if not PAIRING.match(code):
            raise PosError("Code d'appairage invalide : 8 ou 9 lettres et chiffres, affichés sur le Solo.", code="bad_pairing_code")
        r = self._call("POST", f"/v0.1/merchants/{mc}/readers", token=token,
                       json={"pairing_code": code, "name": (name or "Solo").strip()[:80] or "Solo"})
        return self._reader(r or {})

    def delete_reader(self, token: str, mc: str, reader_id: str) -> bool:
        try:
            self._call("DELETE", f"/v0.1/merchants/{mc}/readers/{self._rid(reader_id)}", token=token)
        except PosError as e:
            if e.code != "not_found":
                raise
        return True

    def reader_status(self, token: str, mc: str, reader_id: str) -> Dict[str, str]:
        d = (self._call("GET", f"/v0.1/merchants/{mc}/readers/{self._rid(reader_id)}/status", token=token) or {}).get("data") or {}
        return {"status": str(d.get("status") or ""), "state": str(d.get("state") or "")}

    def checkout(self, token: str, mc: str, reader_id: str, amount: float, currency: str, description: str,
                 return_url: Optional[str], foreign_id: str) -> Dict[str, str]:
        rid = self._rid(reader_id)
        try:
            ok = math.isfinite(float(amount)) and 0.01 <= round(float(amount), 2) <= MAX_AMOUNT
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise PosError("Montant à encaisser invalide.", code="bad_amount")
        body: Dict[str, Any] = {"total_amount": {"currency": (currency or "EUR").upper(), "minor_unit": 2, "value": cents(amount)},
                                "description": (description or "FidClic")[:100],
                                "affiliate": {"app_id": self.app_id, "key": self.affiliate_key, "foreign_transaction_id": foreign_id}}
        if return_url and return_url.startswith("https://"):
            body["return_url"] = return_url
        d = (self._call("POST", f"/v0.1/merchants/{mc}/readers/{rid}/checkout", token=token, json=body) or {}).get("data") or {}
        if not d.get("client_transaction_id"):
            raise PosError("SumUp n'a pas confirmé l'envoi au terminal.", code="no_checkout")
        return {"checkout_id": str(d.get("checkout_id") or ""), "client_transaction_id": str(d["client_transaction_id"])}

    def terminate(self, token: str, mc: str, reader_id: str) -> bool:
        try:
            self._call("POST", f"/v0.1/merchants/{mc}/readers/{self._rid(reader_id)}/terminate", token=token, json={})
            return True
        except PosError:
            return False

    def checkout_state(self, token: str, mc: str, reader_id: str, checkout_id: str) -> Optional[Dict[str, str]]:
        if not checkout_id or not CHECKOUT_ID.match(checkout_id):
            return None
        try:
            d = (self._call("GET", f"/v0.1/merchants/{mc}/readers/{self._rid(reader_id)}/checkout/{checkout_id}",
                            token=token) or {}).get("data") or {}
        except PosError as e:
            if e.code == "not_found":
                return None
            raise
        return {"status": str(d.get("status") or "").lower(), "client_transaction_id": str(d.get("client_transaction_id") or ""),
                "reason": str(d.get("payment_failure_reason") or "")[:160]}
