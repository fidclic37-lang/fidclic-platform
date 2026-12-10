"""The Zelty plug (see base.py for what a plug gives the frame).

Environment (Vercel / local):
    ZELTY_WEBHOOK_SECRET   Zelty's signing secret for FidClic's partner integration, when Zelty
                           gives one (a Marketplace key may be signed with it); a connection's
                           own secret (set at connect) is used too
    ZELTY_WEBHOOK_URL      the exact door Zelty calls (default PUBLIC_APP_URL + /api/pos/zelty/webhook)
    ZELTY_API_BASE         a local stand-in for Zelty (tests, e2e); ignored in production

What Zelty gives (docs.zelty.fr 2.12, read 2026-12-02, sandbox restaurant 119):
- a key per restaurant (Marketplace › FidClic › Activer) — no OAuth. A brand key spans
  several restaurants: refused for now, one key = one restaurant = one connection.
- order.ended (webhook v2, HMAC-SHA256 hex of the raw body in X-Zelty-Hmac-Sha256):
  status 255 closed, 192 cancelled; the customer on the order with its remote_id —
  the card code FidClic gave it. Zelty NEVER retries a failed delivery, so the tick
  reads the last hours of orders again (catch-up) besides the night check.
- GET /orders?from&to (dates, ≤ 31 days, pages of 200), expand[]=customer/items.
- POST /customers upserts by remote_id; no delete endpoint (a card that goes is
  anonymised). 429 comes quickly: a push stops there and the tick goes on later.
Amounts are cents (1250 = 12,50 €).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from services.pos.base import PosError, parse_time

API = "https://api.zelty.fr/2.12"
TIMEOUT_S = 10
PAGE = 200                     # Zelty's maximum page
MAX_PAGES = 25                 # a window reads at most 5 000 orders
WINDOW_DAYS = 31
EXPAND = [("expand[]", "customer"), ("expand[]", "items")]
CLOSED, CANCELLED = 255, 192
_CODE = re.compile(r"FT-[A-Z0-9]{4,}", re.I)
_LAST: Dict[str, float] = {}   # last call per key (hashed), this process


def _env(k: str) -> str:
    return (os.environ.get(k) or "").strip()


def _cents(v: Any) -> Optional[float]:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if n != n or n in (float("inf"), float("-inf")):
        return None
    return round(n / 100.0, 2)


def _lines(items: Any) -> List[Dict[str, Any]]:
    """Products as FidClic keeps them: one line per name, quantities added, amounts in euros."""
    out: Dict[str, Dict[str, Any]] = {}
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        name = " ".join(str(it.get("name") or "").split())[:120]
        if not name:
            continue
        try:
            qty = max(1, int(it.get("quantity") or it.get("qty") or 1))
        except (TypeError, ValueError):
            qty = 1
        price = it.get("price") if isinstance(it.get("price"), dict) else {}
        amt = _cents(price.get("final_amount_inc_tax", price.get("amount_inc_tax"))) or 0.0
        row = out.setdefault(name.casefold(), {"name": name, "qty": 0, "amount": 0.0})
        row["qty"] += qty
        row["amount"] = round(row["amount"] + amt, 2)
    return list(out.values())


def _who(c: Any) -> Tuple[Optional[str], Optional[str]]:
    """(Zelty's customer id, the card code it carries) — nothing personal."""
    if not isinstance(c, dict) or c.get("id") in (None, ""):
        return None, None
    ref = c.get("remote_id")
    return str(c["id"]), (str(ref)[:300] if ref not in (None, "") else None)


class ZeltyAdapter:
    name = "zelty"
    label = "Zelty"
    key_connect = True            # the owner pastes the key Zelty's Marketplace gives
    oauth = False                 # no « Connecter » link: the key is the only way in
    customers = True              # FidClic's cards become Zelty customers (remote_id = card code)
    till_page = True              # FidClic's page opens inside Zelty (« Fidélité »): features/pos_till.py
    timeout = TIMEOUT_S
    signs_per_connection = True   # each connection's own webhook secret
    sig_header = "X-Zelty-Hmac-Sha256"
    catchup_hours = 3             # Zelty never retries a webhook: the tick reads the last 3 hours again
    key_hint = "Zelty › Marketplace › FidClic › Activer"
    scopes: List[str] = []
    push_batch = 5                # one upsert a card at ~1 s: the frame's time budget is checked every 5 cards
    retry_wait = 5.0              # Zelty's own advice: ≥ 5 s before retrying a 429
    pace = float(os.environ.get("ZELTY_PACE_S") or 1.1)   # seconds between two calls with one key

    def __init__(self):
        self.base = API
        override = _env("ZELTY_API_BASE")
        if override and _env("VERCEL_ENV").lower() != "production":
            self.base = override.rstrip("/")

    def configured(self) -> bool:
        return True

    # ------------------------------------------------------------------ HTTP
    def http(self, method: str, path: str, token: Optional[str] = None, json: Optional[dict] = None,
             params: Optional[list] = None):
        """One call to Zelty → (status, body). Replaced by a fake in tests."""
        import httpx
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        try:
            r = httpx.request(method, self.base + path, headers=headers, json=json, params=params, timeout=self.timeout,
                              follow_redirects=False)
        except Exception as e:
            raise PosError(f"Zelty injoignable : {type(e).__name__}", code="unreachable")
        try:
            body = r.json() if r.content else {}
        except Exception:
            body = {}
        return r.status_code, body if isinstance(body, (dict, list)) else {}

    def _pace(self, token: Optional[str]) -> None:
        """Zelty's key limit: 5 requests per 5 s, all endpoints (docs « Rate limits »): this process
        keeps ~1 request a second per key."""
        if not self.pace or not token:
            return
        k = hashlib.sha256(token.encode()).hexdigest()[:16]
        wait = _LAST.get(k, 0.0) + self.pace - time.monotonic()
        if wait > 0:
            time.sleep(min(wait, self.pace))
        _LAST[k] = time.monotonic()

    def _call(self, method: str, path: str, **kw) -> Dict[str, Any]:
        self._pace(kw.get("token"))
        status, body = self.http(method, path, **kw)
        if status == 429 and self.retry_wait:
            # Zelty: pause the queue ≥ 5 s, a little jitter, one more try; the tick does the rest later
            time.sleep(self.retry_wait + secrets.randbelow(250) / 1000.0)
            self._pace(kw.get("token"))
            status, body = self.http(method, path, **kw)
        if status == 429:
            raise PosError("Zelty demande d'attendre un instant (trop de requêtes).", code="rate_limited", status=status)
        if status in (401, 403):
            raise PosError("Zelty refuse cette clé.", code="unauthorized", status=status)
        if status == 404:
            raise PosError("Introuvable chez Zelty.", code="not_found", status=status)
        if status >= 500:
            raise PosError(f"Zelty ne répond pas (HTTP {status}).", code="unreachable", status=status)
        if status >= 400:
            raise PosError(f"Zelty a refusé la demande (HTTP {status}).", code="zelty_error", status=status)
        return body if isinstance(body, dict) else {}

    # ------------------------------------------------- no OAuth: a key per restaurant
    def authorize_url(self, state: str) -> str:
        raise PosError("Zelty se connecte avec une clé, pas avec un lien.", code="key_only")

    def exchange_code(self, code: str) -> Dict[str, Any]:
        raise PosError("Zelty se connecte avec une clé, pas avec un lien.", code="key_only")

    def refresh(self, refresh_token: str) -> Dict[str, Any]:
        raise PosError("Une clé Zelty ne se renouvelle pas.", code="no_token")

    def revoke(self, access_token: str) -> bool:
        """We cannot revoke a key (the restaurant deletes it in Zelty): FidClic's webhook goes."""
        try:
            self._call("POST", "/webhooks", token=access_token, json={"webhooks": {"order.ended": None}})
            return True
        except PosError:
            return False

    def whoami(self, token: str) -> Dict[str, str]:
        info = self._call("GET", "/info", token=token)
        rid = info.get("restaurant_id")
        if rid in (None, ""):
            raise PosError("Clé de marque : créez la clé au niveau du restaurant (Marketplace › FidClic).", code="brand_key")
        return {"merchant_code": str(rid), "name": self._name(token, rid)}

    def _name(self, token: str, rid: Any) -> str:
        try:
            rows = self._call("GET", "/restaurants", token=token).get("restaurants") or []
        except PosError:
            rows = []
        hit = next((r for r in rows if isinstance(r, dict) and str(r.get("id")) == str(rid)), None)
        return str((hit or {}).get("name") or "Zelty")[:120]

    def merchant_name(self, token: str) -> str:
        return self.whoami(token)["name"]

    def list_locations(self, token: str) -> List[Dict[str, Any]]:
        me = self.whoami(token)
        return [{"id": me["merchant_code"], "name": me["name"], "currency": "EUR", "status": "ACTIVE"}]

    # --------------------------------------------------------------- webhooks
    def verify_webhook(self, signature: str, raw_body: bytes, url: str, secret: Optional[str] = None) -> bool:
        sig = (signature or "").strip().lower()
        if not sig:
            return False
        for key in (secret, _env("ZELTY_WEBHOOK_SECRET")):
            if key:
                want = hmac.new(key.encode("utf-8"), raw_body or b"", hashlib.sha256).hexdigest()
                if hmac.compare_digest(want, sig):
                    return True
        return False

    def merchant_of(self, payload: Any) -> Optional[str]:
        if not isinstance(payload, dict):
            return None
        rid = payload.get("restaurant_id")
        if rid in (None, "") and isinstance(payload.get("data"), dict):
            rid = payload["data"].get("id_restaurant", payload["data"].get("restaurant_id"))
        return str(rid) if rid not in (None, "") else None

    def on_connect(self, token: str, door: str) -> Dict[str, str]:
        """order.ended → FidClic's door, signed with a secret of this connection's own.
        No https door (a laptop) or Zelty says no → {}: the catch-up reads every order anyway."""
        if not (door or "").startswith("https://"):
            return {}
        key = secrets.token_urlsafe(36)
        hooks = {"order.ended": {"target": door[:255], "version": "v2"}}
        try:
            self._call("POST", "/webhooks", token=token, json={"webhooks": hooks, "secret_key": key})
            return {"webhook_secret": key}
        except PosError as e:
            if e.code != "zelty_error":
                return {}
        # a Marketplace key (sandbox 2026-12-02: « linked to a Marketplace integration so you cannot
        # edit its secret key »): Zelty signs with FidClic's integration secret (ZELTY_WEBHOOK_SECRET)
        try:
            self._call("POST", "/webhooks", token=token, json={"webhooks": hooks})
        except PosError:
            return {}
        return {}

    def _ticket(self, oid: Any, status: Any, cents: Any, rid: Any, cust: Any, items: Any, at: Any) -> Optional[Dict[str, Any]]:
        if oid in (None, ""):
            return None
        amount = _cents(cents)
        if amount is None or amount < 0:
            return None
        cid, ref = _who(cust)
        base = {"provider": self.name, "amount": amount, "currency": "EUR",
                "location_id": str(rid) if rid not in (None, "") else None,
                "at": (parse_time(at) or datetime.now(timezone.utc))}
        if status in (CLOSED, "closed"):
            return {**base, "ticket_id": str(oid), "kind": "sale", "customer_id": cid, "customer_ref": ref,
                    "refund_of": None, "lines": _lines(items)}
        if status in (CANCELLED, "cancelled"):
            return {**base, "ticket_id": f"{oid}:cancelled", "kind": "refund", "customer_id": None, "customer_ref": None,
                    "refund_of": str(oid), "lines": []}
        return None

    def parse_event(self, payload: Any) -> Dict[str, Any]:
        empty = {"event_id": None, "merchant_id": None, "type": None, "ticket": None, "revoked": False}
        if not isinstance(payload, dict):
            return empty
        kind = str(payload.get("event_name") or "")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        ticket = None
        if kind == "order.ended" and data:
            ticket = self._ticket(data.get("id"), data.get("status"), data.get("price"), data.get("id_restaurant"),
                                  data.get("customer"), data.get("contents"), payload.get("created_at") or data.get("created_at"))
        return {"event_id": payload.get("event_id"), "merchant_id": self.merchant_of(payload), "type": kind or None,
                "ticket": ticket, "revoked": False}

    # -------------------------------------------------- catch-up and night check
    def _rest(self, o: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        price = o.get("price") if isinstance(o.get("price"), dict) else {}
        return self._ticket(o.get("id"), o.get("status"), price.get("final_amount_inc_tax"), o.get("id_restaurant"),
                            o.get("customer"), o.get("items"), o.get("closed_at") or o.get("created_at"))

    def list_tickets(self, token: str, location_ids: List[str], begin: datetime, end: datetime) -> List[Dict[str, Any]]:
        """Every order closed (or cancelled) between begin and end. Zelty's from/to read the fiscal
        day of a Z closure: an order closed today, before the restaurant's Z, is only in noz=1
        (sandbox 2026-12-05: 5 orders of the day, 0 by from/to, 5 by noz) — both are read."""
        found: Dict[str, Dict[str, Any]] = {}
        lo, hi = begin - timedelta(minutes=5), end + timedelta(minutes=5)

        def pages(base: List[Tuple[str, str]]) -> None:
            for n in range(MAX_PAGES):
                q = [*base, ("include_cancelled", "1"), *EXPAND, ("limit", str(PAGE)), ("offset", str(n * PAGE))]
                rows = self._call("GET", "/orders", token=token, params=q).get("orders") or []
                for o in rows:
                    t = self._rest(o) if isinstance(o, dict) else None
                    if t and lo <= t["at"] <= hi:
                        found.setdefault(t["ticket_id"], t)
                if len(rows) < PAGE:
                    return

        day, last = begin.astimezone(timezone.utc).date(), end.astimezone(timezone.utc).date()
        while day <= last:
            stop = min(last, day + timedelta(days=WINDOW_DAYS - 1))
            pages([("from", day.isoformat()), ("to", stop.isoformat())])
            day = stop + timedelta(days=1)
        pages([("noz", "1")])
        return list(found.values())

    def get_sale(self, token: str, ticket_id: str) -> Optional[Dict[str, Any]]:
        try:
            o = self._call("GET", f"/orders/{ticket_id}", token=token, params=list(EXPAND)).get("order") or {}
        except PosError as e:
            if e.code == "not_found":
                return None
            raise
        t = self._rest(o)
        return t if t and t["kind"] == "sale" else None

    # ---------------------------------------------------------------- customers
    def customer_reference(self, token: str, customer_id: Optional[str]) -> Optional[str]:
        if not customer_id:
            return None
        try:
            c = self._call("GET", f"/customers/{customer_id}", token=token).get("customer") or {}
        except PosError as e:
            if e.code == "not_found":
                return None
            raise
        return _who(c)[1]

    def push_customers(self, token: str, rows: List[Dict[str, Any]]) -> Dict[str, str]:
        """One upsert per card (Zelty has no bulk): remote_id = the card code, a first name, a name.
        Zelty's 429 stops the batch — what is made is kept, the tick does the rest."""
        out: Dict[str, str] = {}
        for r in rows or []:
            ref = str(r.get("reference_id") or "")
            m = _CODE.search(ref)                        # the card's QR is its URL: Zelty keeps the bare code
            body = {"remote_id": (m.group(0).upper() if m else ref)[:120], "fname": (r.get("given_name") or "Client")[:60],
                    "name": (r.get("family_name") or "").strip()[:60] or "Client FidClic", "check_existing": True}
            try:
                c = self._call("POST", "/customers", token=token, json=body).get("customer") or {}
            except PosError as e:
                if e.code in ("rate_limited", "unreachable"):
                    break
                raise
            if c.get("id") not in (None, ""):
                out[r["fidclic_id"]] = str(c["id"])
        return out

    def delete_customers(self, token: str, customer_ids: List[str]) -> int:
        """Zelty has no delete: the customer FidClic made keeps no name and no card code."""
        n = 0
        for cid in [i for i in (customer_ids or []) if i]:
            self._call("POST", f"/customers/{cid}", token=token,
                       json={"fname": "Carte", "name": "supprimée", "remote_id": f"fidclic-supprime-{cid}"})
            n += 1
        return n
