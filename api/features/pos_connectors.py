"""
Caisse connectors — the common frame, written once; each caisse brand is a
plug in services/pos/ (Square first).

WHAT IT DOES
    1. Connect     the owner clicks « Connecter Square » (Paramètres › API &
                   Intégrations › Caisse), logs in to their own Square, says
                   yes; Square sends them back with a code; we keep the tokens
                   SEALED (Fernet). One-use state, 10 minutes. One Square shop
                   belongs to one FidClic business.
    2. Cards out   every live card becomes a Square customer: name + the
                   card's own code (reference_id). Nothing else leaves —
                   no phone, no e-mail, no birthday. Square's till scans the
                   card's QR and puts that customer on the sale.
    3. Tickets in  Square rings our door (webhook, signed) when a payment or
                   a refund is finished. EVERY ticket is kept (pos_tickets),
                   scanned or not. A sale with a FidClic card becomes a visit
                   through the API's own path (merchant_api.create_visit: the
                   counter's rules, idempotent on « square:<payment id> »).
                   A full refund cancels the visit (merchant_api.cancel_visit);
                   a partial one is kept and shown.
    4. Never lost  each event is written before any work; a failure leaves it
                   pending and the 15-minute tick tries again (5 times, then
                   « failed », counted on the page). Past INLINE_PER_15MIN
                   events a connection waits for the tick: a till flooding us
                   never floods the database (wallet storm, 2026-11-12).
    5. Night check once per Paris day, after 03:00, the day's tickets are
                   fetched from the caisse and any the door missed are applied
                   (same ids → never twice).
    6. Status      the page shows connected / à reconnecter, the shop, the
                   store map (caisse location → FidClic store), today's
                   tickets, the failed ones. Never a token.

Rewards applied at the till (Square customer group + pricing rule) are the
next PR; this one earns.

Who: owner connects, maps, checks now and disconnects; owner + administrateur
read (the same as API & Intégrations). Plan: « API & Intégrations » (and
« Cartes »), checked on every ticket — a plan that loses it keeps its
tickets (status not_applied) but nothing touches the cards.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from auth import TokenData, require_role
from services import pos as POS
from services.pos.base import PosError

router = APIRouter(tags=["caisse"])
_db = None

OWNER = ["business_owner"]
READERS = ["business_owner", "administrateur"]
PARIS = ZoneInfo("Europe/Paris")

STATE_TTL_MIN = 10
INLINE_PER_15MIN = 3000         # events a connection may have applied at once in 15 min; past it, the tick does it
MAX_ATTEMPTS = 5
TICK_EVENTS = 2000              # pending events the tick handles per run, all connections
TICK_PER_CONN = 600             # …and per connection, so one shop's queue never starves the others
SYNC_PER_TICK = 2000            # cards pushed per connection per tick (20 calls of 100)
SYNC_TOTAL_PER_TICK = 5000
CONNECT_PUSH = 500              # pushed at once when the owner connects (regulars first)
CLEANUP_PER_TICK = 1000         # Square customers removed per tick (deleted cards, a disconnected caisse)
RECONCILE_MAX_APPLY = 400       # missed tickets the night check applies per tick; the rest on the next ticks
RECONCILE_LEASE = timedelta(minutes=10)
WAITING_REFUND_DAYS = 7         # a refund whose sale never came is looked at again for 7 days
REWARD_SYNC_PER_TICK = 300      # group memberships put right per connection per tick
REWARD_SYNC_EVERY = timedelta(minutes=10)
MAX_REWARD_EUR = 1000.0         # what one till reward may be worth
TICK_BUDGET_S = 200             # the function may run 360 s and the tick does other work too
COOKIE = "fc_pos_nonce"
MAX_AMOUNT = 100000.0           # the API's own ceiling for one visit
RECONCILE_HOUR = 3              # Paris
REFRESH_BEFORE = timedelta(days=7)
MANUAL_COOLDOWN_S = 300
MAX_BODY = 256 * 1024
CLAIM_STALE_S = 60
CATCHUP_EVERY = timedelta(minutes=15)   # a caisse without webhook retries (Zelty): its last hours read again


def init(db):
    global _db
    _db = db
    for coll, keys, kw in (
            ("pos_connections", "id", {"unique": True}),
            ("pos_connections", [("provider", 1), ("merchant_id", 1)], {}),
            ("pos_connections", "tenant_id", {}),
            ("pos_oauth_states", "state_hash", {"unique": True}),
            ("pos_oauth_states", "expires_at", {"expireAfterSeconds": 0, "name": "exp_ttl"}),
            ("pos_events", [("provider", 1), ("id", 1)], {"unique": True}),
            ("pos_events", [("state", 1), ("at", 1)], {}),
            ("pos_events", [("conn_id", 1), ("at", -1)], {}),
            ("pos_events", "at", {"expireAfterSeconds": 90 * 86400, "name": "at_ttl"}),
            ("pos_tickets", [("tenant_id", 1), ("provider", 1), ("ticket_id", 1)], {"unique": True}),   # a ticket is one shop's
            ("pos_tickets", [("tenant_id", 1), ("at", -1)], {}),
            ("pos_customer_links", [("conn_id", 1), ("customer_id", 1)], {"unique": True}),
            ("pos_customer_links", [("conn_id", 1), ("provider_customer_id", 1)], {})):
        try:
            db[coll].create_index(keys, **kw)
        except Exception as e:
            print(f"pos_connectors: index {coll} {keys} skipped: {e}")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return None


def _iso(v: Any) -> Optional[str]:
    d = _aware(v)
    return d.isoformat() if d else None


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


# ---------------------------------------------------------------------------
# Sealed tokens
# ---------------------------------------------------------------------------
def _on_vercel() -> bool:
    return bool(os.environ.get("VERCEL"))


def key_ok() -> bool:
    """The caisse tokens have their own key on Vercel (pentest 2026-11-28): never the login key,
    so a JWT_SECRET leak does not open the Square tokens and rotating it does not cut the caisses."""
    return bool((os.environ.get("POS_TOKENS_SECRET") or "").strip()) or not _on_vercel()


def _fernet():
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    own = (os.environ.get("POS_TOKENS_SECRET") or "").strip()
    if not own and _on_vercel():
        raise PosError("POS_TOKENS_SECRET manquant.", code="not_configured")
    secret = (own or os.environ.get("JWT_SECRET") or "fidclic-dev-secret").encode()
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"fidclic-pos", info=b"caisse-tokens").derive(secret)
    return Fernet(base64.urlsafe_b64encode(key))


def _seal(tokens: Dict[str, Any]) -> str:
    d = {"a": tokens.get("access_token"), "r": tokens.get("refresh_token")}
    if tokens.get("webhook_secret"):                 # Zelty: the connection's own webhook secret, sealed with its key
        d["w"] = tokens["webhook_secret"]
    return _fernet().encrypt(json.dumps(d).encode()).decode()


def _open(conn: Dict[str, Any]) -> Dict[str, str]:
    try:
        d = json.loads(_fernet().decrypt((conn.get("tokens_sealed") or "").encode()))
        return {"access_token": d.get("a") or "", "refresh_token": d.get("r") or "", "webhook_secret": d.get("w") or ""}
    except Exception:
        return {"access_token": "", "refresh_token": "", "webhook_secret": ""}


def _token(conn: Dict[str, Any]) -> str:
    t = _open(conn).get("access_token")
    if not t:
        raise PosError("Connexion à la caisse perdue : reconnectez-la.", code="reconnect")
    return t


# ---------------------------------------------------------------------------
# The business
# ---------------------------------------------------------------------------
def _tenant_ok(tid: str) -> bool:
    from features import merchant_api as M
    from features import plan_limits
    t = _db.tenants.find_one({"id": tid}, {"_id": 0, "id": 1, "suspended_at": 1, "is_active": 1})
    if not t or t.get("suspended_at") or t.get("is_active") is False:
        return False
    return M._plan_ok(tid) and plan_limits.allows_tenant(tid, "cards")


def _need_plan(token_data: TokenData) -> None:
    from features import merchant_api as M
    M._need_plan(token_data)


def _stores(tid: str) -> List[Dict[str, str]]:
    t = _db.tenants.find_one({"id": tid}, {"_id": 0, "branches": 1}) or {}
    return [{"id": str(b["id"]), "name": str(b.get("name") or b["id"])} for b in (t.get("branches") or [])
            if isinstance(b, dict) and b.get("id") and b.get("status") != "closed"]


def _caller(conn: Dict[str, Any]):
    from features import merchant_api as M
    return M.ApiCaller(tenant_id=conn["tenant_id"], key_id=conn["id"], key_name=conn.get("label") or conn["provider"],
                       scopes=["read", "write"])


def _scan_code(tid: str, barcode: str) -> str:
    """What the card's QR says — the reference id the caisse's scanner reads."""
    from features import wallet_passes as WP
    tpl = _db.card_templates.find_one({"tenant_id": tid}, {"_id": 0, "code_type": 1}) or {}
    fmt = {"barcode": "PKBarcodeFormatCode128", "pdf417": "PKBarcodeFormatPDF417",
           "aztec": "PKBarcodeFormatAztec"}.get(tpl.get("code_type"), tpl.get("code_type"))
    if fmt not in getattr(WP, "BARCODE_FORMATS", ()):
        fmt = "PKBarcodeFormatQR"
    return WP.barcode_message(fmt, barcode) or WP.barcode_message("PKBarcodeFormatQR", barcode)


def _live():
    from features import merchant_api as M
    return dict(M.LIVE)


# ---------------------------------------------------------------------------
# Applying one ticket (the heart)
# ---------------------------------------------------------------------------
def _claim(t: Dict[str, Any], conn: Dict[str, Any], extra: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The ticket's row, taken for this worker — None when it is done or being done."""
    now = _now()
    key = {"tenant_id": conn["tenant_id"], "provider": t["provider"], "ticket_id": t["ticket_id"]}
    _db.pos_tickets.update_one(key, {"$setOnInsert": {
        **key, "conn_id": conn["id"], "kind": t["kind"], "amount": float(t.get("amount") or 0),
        "currency": t.get("currency"), "location_id": t.get("location_id"), "provider_customer_id": t.get("customer_id"),
        "refund_of": t.get("refund_of"), "at": _aware(t.get("at")) or now, "created_at": now, "status": "new",
        **({"lines": t["lines"][:60]} if t.get("lines") else {}), **extra}}, upsert=True)
    return _db.pos_tickets.find_one_and_update(
        {**key,
         "$or": [{"status": "new"}, {"status": "processing", "claimed_at": {"$lt": now - timedelta(seconds=CLAIM_STALE_S)}}]},
        {"$set": {"status": "processing", "claimed_at": now}}, return_document=True)


def _release(t: Dict[str, Any]) -> None:
    _db.pos_tickets.update_one({"tenant_id": t["tenant_id"], "provider": t["provider"], "ticket_id": t["ticket_id"], "status": "processing"}, {"$set": {"status": "new"}})


def _finish(t: Dict[str, Any], status: str, **fields) -> str:
    _db.pos_tickets.update_one({"tenant_id": t["tenant_id"], "provider": t["provider"], "ticket_id": t["ticket_id"]},
                               {"$set": {"status": status, "done_at": _now(), **fields}, "$unset": {"claimed_at": ""}})
    return status


def _find_card(conn: Dict[str, Any], adapter, provider_customer_id: Optional[str],
               ref: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The FidClic card of a caisse customer: the link FidClic made, else the card code the
    caisse keeps on it — given with the ticket (Zelty's remote_id) or asked for (Square)."""
    if not provider_customer_id and not ref:
        return None
    link = _db.pos_customer_links.find_one({"conn_id": conn["id"], "provider_customer_id": provider_customer_id}, {"_id": 0}) \
        if provider_customer_id else None
    if link:
        c = _db.customers.find_one({"id": link["customer_id"], "tenant_id": conn["tenant_id"], **_live()}, {"_id": 0})
        if c:
            return c
    import server as core
    if ref is None:
        ref = adapter.customer_reference(_token(conn), provider_customer_id)    # PosError → the event waits
    code = core.barcode_from(ref or "")
    if not code:
        return None
    c = _db.customers.find_one({"tenant_id": conn["tenant_id"], "barcode_id": code.upper(), **_live()}, {"_id": 0})
    if c and provider_customer_id:
        # a customer typed by hand in the caisse with a card's code: linked only when the card has no
        # link yet, and as « found » — never over the one FidClic pushed (that one is FidClic's to
        # remove; the shop's own customer is never deleted or anonymised: pentest 2026-12-02)
        try:
            _db.pos_customer_links.update_one({"conn_id": conn["id"], "customer_id": c["id"]}, {"$setOnInsert": {
                "tenant_id": conn["tenant_id"], "provider": conn["provider"], "provider_customer_id": provider_customer_id,
                "reference_id": (ref or "")[:300], "origin": "found", "at": _now()}}, upsert=True)
        except Exception as e:
            print(f"pos: link not kept (non-fatal): {e}")
    return c


def _refunded(tid: str, provider: str, sale_id: str) -> float:
    """Every refund seen for a sale, whatever came first (Square does not promise the order)."""
    return float(sum(float(r.get("amount") or 0) for r in _db.pos_tickets.find(
        {"tenant_id": tid, "provider": provider, "kind": "refund", "refund_of": sale_id}, {"_id": 0, "amount": 1})))


def _cancel(conn: Dict[str, Any], provider: str, sale_id: str, refund_id: str) -> str:
    from features import merchant_api as M
    try:
        M.cancel_visit(f"{provider}:{sale_id}", body=M.CancelIn(reason="Remboursement caisse", external_id=f"{provider}:refund:{refund_id}"),
                       c=_caller(conn))
        return "refunded"
    except HTTPException as e:
        if not 400 <= e.status_code < 500:
            raise
        return "refund_manual"


def _close_waiting(tid: str, provider: str, sale_id: str) -> None:
    _db.pos_tickets.update_many({"tenant_id": tid, "provider": provider, "kind": "refund", "refund_of": sale_id, "status": "refund_waiting"},
                                {"$set": {"status": "refund_done", "sale_ticket_id": sale_id, "done_at": _now()}})


def _norm(name: Any) -> str:
    return " ".join(str(name or "").split()).casefold()


def _items(tid: str, lines: Any) -> List[Dict[str, Any]]:
    """The caisse's products → the business's catalogue, by name (« Burger Lumière » = « burger
    lumière »). The caisse's amount stays the visit's: the catalogue only names what was bought."""
    if not isinstance(lines, list) or not lines:
        return []
    doc = _db.tenant_catalog.find_one({"tenant_id": tid}, {"_id": 0, "items": 1}) or {}
    by = {}
    for it in doc.get("items") or []:
        if isinstance(it, dict) and it.get("id") and _norm(it.get("name")):
            by.setdefault(_norm(it.get("name")), it["id"])
    out: Dict[str, int] = {}
    for ln in lines[:60]:
        iid = by.get(_norm((ln or {}).get("name"))) if isinstance(ln, dict) else None
        if iid:
            try:
                out[iid] = out.get(iid, 0) + max(1, min(int(ln.get("qty") or 1), 999))
            except (TypeError, ValueError):
                out[iid] = out.get(iid, 0) + 1
    return [{"item_id": k, "qty": q} for k, q in out.items()]


def _apply_sale(conn: Dict[str, Any], adapter, t: Dict[str, Any]) -> str:
    from features import merchant_api as M
    branch = (conn.get("location_map") or {}).get(t.get("location_id") or "") or conn.get("default_branch") or None
    row = _claim(t, conn, {"branch_id": branch})
    if row is None:
        return "duplicate"
    try:
        amount = float(t.get("amount") or 0)
        if amount < 0 or amount > MAX_AMOUNT:
            return _finish(t, "rejected", reason="amount")
        back = _refunded(conn["tenant_id"], t["provider"], t["ticket_id"])
        if back > 0 and back >= amount - 0.005:          # refunded before it reached us: never credited
            _close_waiting(conn["tenant_id"], t["provider"], t["ticket_id"])
            return _finish(t, "refunded", refunded_amount=back, customer_id=None)
        if not _tenant_ok(conn["tenant_id"]):
            return _finish(t, "not_applied", reason="plan")
        cust = _find_card(conn, adapter, t.get("customer_id"), t.get("customer_ref"))
        if not cust and getattr(adapter, "till_page", False):     # the card scanned on FidClic's page in the till
            from features import pos_till as _till
            cust = _till.card_of_order(conn, t)
        if not cust:
            return _finish(t, "unmatched", customer_id=None, refunded_amount=back or None)
        if getattr(adapter, "till_page", False):
            from features import pos_till as _till
            if _till.too_many_today(conn["tenant_id"], cust["id"]):     # one card on everybody's orders
                return _finish(t, "not_applied", reason="too_many_today", **_till.reward_of_order(conn, t))
        ext = f"{t['provider']}:{t['ticket_id']}"
        try:
            items = _items(conn["tenant_id"], t.get("lines"))
            res = M.create_visit(M.VisitIn(customer=cust["id"], amount=round(amount, 2), branch_id=branch, external_id=ext,
                                           items=items or None, amount_manual=bool(items)),
                                 c=_caller(conn))
        except HTTPException as e:
            if 400 <= e.status_code < 500:
                d = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
                return _finish(t, "refused", customer_id=cust["id"], reason=str(d.get("code") or d.get("message") or e.status_code)[:80])
            raise
        vid = ((res or {}).get("visit") or {}).get("id")
        if vid:
            _db.visits.update_one({"id": vid}, {"$set": {"source": "pos", "pos_provider": t["provider"], "pos_ticket_id": t["ticket_id"]}})
        _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"last_ticket_at": _now()}})
        if getattr(adapter, "till_page", False):
            from features import pos_till as _till
            reward_extra = _till.reward_of_order(conn, t)
        else:
            reward_extra = _reward_at_till(conn, adapter, t, cust)
        status = "matched"
        back = _refunded(conn["tenant_id"], t["provider"], t["ticket_id"])  # a refund that came while the visit was being made
        if back > 0:
            status = _cancel(conn, t["provider"], t["ticket_id"], "late") if back >= amount - 0.005 else "partial_refund"
            _close_waiting(conn["tenant_id"], t["provider"], t["ticket_id"])
        return _finish(t, status, customer_id=cust["id"], visit_id=vid, refunded_amount=back or None, **reward_extra)
    except BaseException:
        _release(t)
        raise


def _reward_programme(tid: str):
    """The shop's programme, the way server.redeem_reward reads it."""
    from features import loyalty_card as LC
    tpl = _db.card_templates.find_one({"tenant_id": tid}) or {}
    threshold = max(int(tpl.get("reward_threshold_stamps", 10) or 10) * int(tpl.get("visits_per_stamp", 1) or 1), 1)
    points_prog = LC._is_points(LC._programme(tpl))
    price = max(int(tpl.get("reward_points") or 0), 0)
    return threshold, price, points_prog


def _reward_wanted(tid: str, ids: Optional[List[str]] = None) -> set:
    """Who holds a reward a till may hand over: a banked one (even « à la
    prochaine visite » — the discount lands on that next sale), a card still
    full from before banking, or enough points on a points card."""
    threshold, price, points_prog = _reward_programme(tid)
    q: Dict[str, Any] = {"tenant_id": tid, "status": "pending"}
    cq: Dict[str, Any] = {"tenant_id": tid, **_live()}
    if ids is not None:
        q["customer_id"] = {"$in": list(ids)}
        cq["id"] = {"$in": list(ids)}
    wanted = {r["customer_id"] for r in _db.rewards_earned.find(q, {"_id": 0, "customer_id": 1})}
    if points_prog and price > 0:
        wanted |= {c["id"] for c in _db.customers.find({**cq, "points": {"$gte": price}}, {"_id": 0, "id": 1})}
    else:
        for c in _db.customers.find({**cq, "visits": {"$gte": threshold}},
                                    {"_id": 0, "id": 1, "visits": 1, "visits_at_last_redemption": 1}):
            if int(c.get("visits") or 0) - int(c.get("visits_at_last_redemption") or 0) >= threshold:
                wanted.add(c["id"])
    return wanted


def sync_reward_members(conn: Dict[str, Any], limit: int = REWARD_SYNC_PER_TICK, budget_s: float = 30.0) -> int:
    """Puts the Square reward group in line with who may redeem right now; the
    membership is remembered on the link so nothing is read back from Square."""
    conf = (conn or {}).get("reward") or {}
    gid = conf.get("group_id")
    if not gid:
        return 0
    adapter = POS.get(conn["provider"])
    t0 = _now()
    wanted = _reward_wanted(conn["tenant_id"]) if conf.get("on") else set()
    done = 0
    for l in _db.pos_customer_links.find({"conn_id": conn["id"], "provider_customer_id": {"$ne": None}},
                                         {"_id": 0, "customer_id": 1, "provider_customer_id": 1, "reward_in_group": 1}):
        if done >= limit or (_now() - t0).total_seconds() > budget_s:
            break
        want = l["customer_id"] in wanted
        if bool(l.get("reward_in_group")) == want:
            continue
        adapter.set_group_member(_token(conn), gid, l["provider_customer_id"], want)
        _db.pos_customer_links.update_one({"conn_id": conn["id"], "customer_id": l["customer_id"]},
                                          {"$set": {"reward_in_group": want}})
        done += 1
    _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"reward_synced_at": _now()}})
    return done


def _member_fix(conn: Dict[str, Any], adapter, customer_id: str) -> None:
    """One client's membership put right after their sale; a Square hiccup is
    left to the sweep."""
    conf = (conn or {}).get("reward") or {}
    gid = conf.get("group_id")
    if not gid:
        return
    l = _db.pos_customer_links.find_one({"conn_id": conn["id"], "customer_id": customer_id}, {"_id": 0})
    if not l or not l.get("provider_customer_id"):
        return
    want = bool(conf.get("on")) and customer_id in _reward_wanted(conn["tenant_id"], ids=[customer_id])
    if bool(l.get("reward_in_group")) == want:
        return
    try:
        adapter.set_group_member(_token(conn), gid, l["provider_customer_id"], want)
        _db.pos_customer_links.update_one({"conn_id": conn["id"], "customer_id": customer_id},
                                          {"$set": {"reward_in_group": want}})
    except PosError:
        pass


def _reward_at_till(conn: Dict[str, Any], adapter, t: Dict[str, Any], cust: Dict[str, Any]) -> Dict[str, Any]:
    """After the visit: did the till apply OUR discount on this order? Then
    the reward is handed over exactly once (idempotent on the ticket). The
    client's group membership is put right either way, so the NEXT sale is
    correct. A Square failure raises: the ticket is retried whole, and the
    visit, being idempotent, is never doubled."""
    from features import merchant_api as M
    conf = (conn or {}).get("reward") or {}
    out: Dict[str, Any] = {}
    if conf.get("on") and conf.get("discount_id") and t.get("order_id"):
        eur = adapter.order_discount_eur(_token(conn), t["order_id"], conf["discount_id"])
        if eur and eur > 0:
            try:
                M.redeem(M.RedeemIn(customer=cust["id"], reward_name=(conf.get("label") or "Récompense fidélité"),
                                    reward_value_eur=min(float(eur), MAX_REWARD_EUR),
                                    external_id=f"{t['provider']}:{t['ticket_id']}:reward"), c=_caller(conn))
                out = {"reward_state": "redeemed", "reward_eur": round(float(eur), 2)}
            except HTTPException as e:
                if not (400 <= e.status_code < 500):
                    raise
                d = e.detail if isinstance(e.detail, dict) else {}
                out = {"reward_state": "refused", "reward_eur": round(float(eur), 2),
                       "reward_reason": str(d.get("code") or e.detail)[:80]}
    _member_fix(conn, adapter, cust["id"])
    return out


def _apply_refund(conn: Dict[str, Any], adapter, t: Dict[str, Any]) -> str:
    row = _claim(t, conn, {})
    if row is None:
        return "duplicate"
    try:
        if getattr(adapter, "till_page", False):       # Zelty: a cancelled order frees the reward reserved for it
            from features import pos_till as _till
            _till.order_cancelled(conn, t.get("refund_of"))
        sale = _db.pos_tickets.find_one({"provider": t["provider"], "ticket_id": t.get("refund_of"), "tenant_id": conn["tenant_id"]}, {"_id": 0})
        if not sale or sale.get("status") in ("new", "processing"):
            # its sale is not here yet (or being applied): the sale counts this refund when it lands,
            # and the tick looks again (pentest 2026-11-28: the visit was kept)
            return _finish(t, "refund_waiting")
        back = _refunded(conn["tenant_id"], t["provider"], sale["ticket_id"])
        full = back >= float(sale.get("amount") or 0) - 0.005
        key = {"tenant_id": conn["tenant_id"], "provider": t["provider"], "ticket_id": sale["ticket_id"]}
        st = sale.get("status")
        if st == "matched" or (st == "partial_refund" and sale.get("visit_id")):
            new = _cancel(conn, t["provider"], sale["ticket_id"], t["ticket_id"]) if full else "partial_refund"
            _db.pos_tickets.update_one(key, {"$set": {"status": new, "refunded_amount": back}})
        elif st in ("unmatched", "not_applied", "rejected", "refused"):
            _db.pos_tickets.update_one(key, {"$set": {"refund_state": "full" if full else "partial", "refunded_amount": back}})
        else:
            _db.pos_tickets.update_one(key, {"$set": {"refunded_amount": back}})
        return _finish(t, "refund_done", sale_ticket_id=sale["ticket_id"])
    except BaseException:
        _release(t)
        raise


def apply_ticket(conn: Dict[str, Any], t: Dict[str, Any], adapter=None) -> str:
    adapter = adapter or POS.get(conn["provider"])
    t = {**t, "tenant_id": conn["tenant_id"]}           # a ticket is always one shop's (load lab 2026-11-28)
    if t.get("kind") == "refund":
        return _apply_refund(conn, adapter, t)
    return _apply_sale(conn, adapter, t)


# ---------------------------------------------------------------------------
# Events (the webhook door and the tick)
# ---------------------------------------------------------------------------
def _conn_for(provider: str, merchant_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not merchant_id:
        return None
    return _db.pos_connections.find_one({"provider": provider, "merchant_id": merchant_id, "status": {"$in": ["connected", "error"]}}, {"_id": 0})


def _ticket_out(t: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not t:
        return None
    return {**t, "at": _aware(t.get("at"))}


def _run_event(ev: Dict[str, Any]) -> None:
    conn = _db.pos_connections.find_one({"id": ev.get("conn_id"), "status": {"$in": ["connected", "error"]}}, {"_id": 0}) if ev.get("conn_id") else None
    if not conn:
        _db.pos_events.update_one({"provider": ev["provider"], "id": ev["id"]}, {"$set": {"state": "ignored", "reason": "no_connection", "done_at": _now()}})
        return
    try:
        status = apply_ticket(conn, ev["ticket"])
        _db.pos_events.update_one({"provider": ev["provider"], "id": ev["id"]},
                                  {"$set": {"state": "done", "result": status, "done_at": _now()}, "$inc": {"attempts": 1}})
    except Exception as e:
        n = int(ev.get("attempts") or 0) + 1
        state = "failed" if n >= MAX_ATTEMPTS else "pending"
        _db.pos_events.update_one({"provider": ev["provider"], "id": ev["id"]},
                                  {"$set": {"state": state, "attempts": n, "error": f"{type(e).__name__}: {str(e)[:160]}", "tried_at": _now()}})


def _revoked(provider: str, merchant_id: Optional[str]) -> bool:
    """The shop removed FidClic inside Square: « À reconnecter » at once (not days later at the token's
    refresh). Square keeps no access for us, so the tokens go; a caisse being disconnected is done."""
    conn = _db.pos_connections.find_one({"provider": provider, "merchant_id": merchant_id,
                                         "status": {"$in": ["connected", "error", "disconnecting"]}}, {"_id": 0}) if merchant_id else None
    if not conn:
        return False
    now = _now()
    if conn.get("status") == "disconnecting":
        _db.pos_customer_links.delete_many({"conn_id": conn["id"]})
        _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"status": "disconnected", "disconnected_at": now, "error": None},
                                                           "$unset": {"tokens_sealed": ""}})
        return True
    _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"status": "error", "error": {
        "code": "revoked", "message": "FidClic a été retiré de votre compte Square : reconnectez la caisse pour recevoir les ventes.",
        "at": now}}, "$unset": {"tokens_sealed": ""}})
    return True


@router.post("/api/pos/{provider}/webhook")
async def webhook(provider: str, request: Request):
    adapter = POS.get(provider)
    if adapter is None or not POS.offered(provider):
        raise HTTPException(status_code=404, detail="Caisse inconnue.")
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise HTTPException(status_code=413, detail="Trop gros.")
    sig = request.headers.get(getattr(adapter, "sig_header", "x-square-hmacsha256-signature")) or ""
    url = os.environ.get(f"{provider.upper()}_WEBHOOK_URL") or str(request.url)
    if getattr(adapter, "signs_per_connection", False):
        # Zelty: each connection's own secret — the restaurant named inside says which one; nothing
        # is written before the signature holds (an unknown restaurant has no secret: refused)
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = None
        mine = _conn_for(adapter.name, adapter.merchant_of(payload))
        secret = (_open(mine).get("webhook_secret") if mine and mine.get("tokens_sealed") else None)
        if not adapter.verify_webhook(sig, raw, url, secret=secret):
            raise HTTPException(status_code=401, detail="Signature invalide.")
        if payload is None:
            return {"ok": True, "ignored": "not_json"}
    else:
        if not adapter.verify_webhook(sig, raw, url):
            raise HTTPException(status_code=401, detail="Signature invalide.")
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            return {"ok": True, "ignored": "not_json"}
    ev = adapter.parse_event(payload)
    if not ev.get("event_id"):
        return {"ok": True, "ignored": "no_event_id"}
    if ev.get("revoked"):
        return {"ok": True, "revoked": _revoked(adapter.name, ev.get("merchant_id"))}
    if not ev.get("ticket"):
        # order.*, customer.*, catalog.* … are subscribed for the till rewards but not used yet: an order is
        # updated several times a sale, so nothing is written for them (the free database, 2026-11-30)
        return {"ok": True, "ignored": "not_a_ticket"}
    conn = _conn_for(adapter.name, ev.get("merchant_id"))
    if not conn:
        return {"ok": True, "ignored": "no_connection"}
    now = _now()
    doc = {"id": str(ev["event_id"])[:120], "provider": adapter.name, "merchant_id": ev.get("merchant_id"), "type": ev.get("type"),
           "conn_id": (conn or {}).get("id"), "tenant_id": (conn or {}).get("tenant_id"), "ticket": _ticket_out(ev.get("ticket")),
           "at": now, "attempts": 0, "inline": False,
           "state": "pending", "reason": None}
    try:
        _db.pos_events.insert_one(dict(doc))
    except Exception as e:
        if "duplicate" in str(e).lower() or "E11000" in str(e):
            return {"ok": True, "duplicate": True}
        raise
    _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"last_event_at": now}})
    busy = _db.pos_events.count_documents({"conn_id": conn["id"], "inline": True, "at": {"$gte": now - timedelta(minutes=15)}})
    if busy >= INLINE_PER_15MIN:
        return {"ok": True, "queued": True}
    _db.pos_events.update_one({"provider": adapter.name, "id": doc["id"]}, {"$set": {"inline": True}})
    _run_event(doc)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Cards out
# ---------------------------------------------------------------------------
def _split(name: str):
    parts = (name or "").strip().split()
    return (parts[0] if parts else "Client"), " ".join(parts[1:])


def sync_customers(conn_id: str, limit: int = SYNC_PER_TICK, budget_s: float = 60.0) -> int:
    """Live cards → Square customers, regulars first (load 2026-11-28: the newest
    shop waited hours). Only name + the card's code leave."""
    conn = _db.pos_connections.find_one({"id": conn_id, "status": "connected"}, {"_id": 0})
    if not conn or not _tenant_ok(conn["tenant_id"]):
        return 0
    adapter = POS.get(conn["provider"])
    if not getattr(adapter, "customers", True):          # a caisse without customers: nothing to push
        return 0
    t0 = _now()
    linked = {l["customer_id"] for l in _db.pos_customer_links.find({"conn_id": conn_id}, {"_id": 0, "customer_id": 1})}
    rows = []
    for c in _db.customers.find({"tenant_id": conn["tenant_id"], "barcode_id": {"$exists": True, "$ne": None}, **_live()},
                                {"_id": 0, "id": 1, "name": 1, "barcode_id": 1}).sort([("last_visit_date", -1), ("created_at", -1)]):
        if c["id"] in linked or not c.get("barcode_id"):
            continue
        given, family = _split(c.get("name") or "")
        rows.append({"fidclic_id": c["id"], "reference_id": _scan_code(conn["tenant_id"], c["barcode_id"]),
                     "given_name": given, "family_name": family})
        if len(rows) >= limit:
            break
    if not rows:
        return 0
    done = 0
    refs = {r["fidclic_id"]: r["reference_id"] for r in rows}
    batch = max(1, int(getattr(adapter, "push_batch", 100)))   # Zelty: one call a card, ~1 s each → small batches keep the budget
    for n in range(0, len(rows), batch):
        if (_now() - t0).total_seconds() > budget_s:
            break
        made = adapter.push_customers(_token(conn), rows[n:n + batch])
        for fid, pcid in made.items():
            _db.pos_customer_links.update_one({"conn_id": conn_id, "customer_id": fid}, {"$set": {
                "tenant_id": conn["tenant_id"], "provider": conn["provider"], "provider_customer_id": pcid,
                "reference_id": refs.get(fid), "origin": "pushed", "at": _now()}}, upsert=True)
        done += len(made)
    _db.pos_connections.update_one({"id": conn_id}, {"$set": {"customers_synced_at": _now()}})
    return done


def _gone_cards(conn: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
    """Links whose FidClic card is deleted (or gone): what Square must forget."""
    out: List[Dict[str, Any]] = []
    links = list(_db.pos_customer_links.find({"conn_id": conn["id"]}, {"_id": 0, "customer_id": 1, "provider_customer_id": 1, "origin": 1}))
    for n in range(0, len(links), 500):
        chunk = links[n:n + 500]
        ids = [l["customer_id"] for l in chunk]
        alive = {c["id"] for c in _db.customers.find({"id": {"$in": ids}, "tenant_id": conn["tenant_id"], **_live()}, {"_id": 0, "id": 1})}
        out += [l for l in chunk if l["customer_id"] not in alive]
        if len(out) >= limit:
            break
    return out[:limit]


def _forget(conn: Dict[str, Any], links: List[Dict[str, Any]]) -> int:
    """Square forgets the customers FidClic made; a customer the shop typed by hand is only unlinked."""
    mine = [l["provider_customer_id"] for l in links if l.get("origin") == "pushed" and l.get("provider_customer_id")]
    if mine:
        POS.get(conn["provider"]).delete_customers(_token(conn), mine)
    if links:
        _db.pos_customer_links.delete_many({"conn_id": conn["id"], "customer_id": {"$in": [l["customer_id"] for l in links]}})
    return len(links)


def cleanup_customers(conn: Dict[str, Any], limit: int = CLEANUP_PER_TICK) -> int:
    return _forget(conn, _gone_cards(conn, limit))


def _finish_disconnect(conn: Dict[str, Any], now: datetime) -> bool:
    """« Déconnecter », the tick's part: Square forgets FidClic's customers (in pieces), then the tokens go."""
    links = list(_db.pos_customer_links.find({"conn_id": conn["id"]}, {"_id": 0}).limit(CLEANUP_PER_TICK))
    if links:
        try:
            _forget(conn, links)
        except PosError as e:
            if e.code not in ("unauthorized", "reconnect"):
                raise
            _db.pos_customer_links.delete_many({"conn_id": conn["id"]})   # Square no longer lets us in: nothing more we can delete
        if _db.pos_customer_links.count_documents({"conn_id": conn["id"]}):
            return False
    tok = _open(conn).get("access_token")
    if tok:
        POS.get(conn["provider"]).revoke(tok)
    _db.pos_connections.update_one({"id": conn["id"], "status": "disconnecting"},
                                   {"$set": {"status": "disconnected", "disconnected_at": now, "error": None}, "$unset": {"tokens_sealed": ""}})
    return True


# ---------------------------------------------------------------------------
# Night check and tokens
# ---------------------------------------------------------------------------
def reconcile(conn: Dict[str, Any], now: Optional[datetime] = None, begin: Optional[datetime] = None,
              max_apply: Optional[int] = None) -> Dict[str, Any]:
    """The caisse's own list of tickets, and whatever we missed — at most max_apply now (load
    2026-11-28: 3 000 missed took 227 s in one tick). {applied, left}."""
    now = now or _now()
    max_apply = RECONCILE_MAX_APPLY if max_apply is None else max_apply
    adapter = POS.get(conn["provider"])
    start = begin or ((_aware(conn.get("last_reconcile_at")) or _aware(conn.get("created_at")) or now) - timedelta(hours=2))
    locs = [l["id"] for l in conn.get("locations") or [] if l.get("id")]
    tickets = adapter.list_tickets(_token(conn), locs, start, now)
    ids = [t["ticket_id"] for t in tickets]
    known = set()
    for n in range(0, len(ids), 500):
        known |= {r["ticket_id"] for r in _db.pos_tickets.find(
            {"tenant_id": conn["tenant_id"], "provider": conn["provider"], "ticket_id": {"$in": ids[n:n + 500]}, "status": {"$nin": ["new", "processing"]}},
            {"_id": 0, "ticket_id": 1})}
    todo = [t for t in tickets if t["ticket_id"] not in known]
    todo.sort(key=lambda x: (x["kind"] == "refund", _aware(x.get("at")) or now))
    applied = 0
    for t in todo[:max_apply]:
        if apply_ticket(conn, t, adapter) != "duplicate":
            applied += 1
    return {"applied": applied, "left": max(0, len(todo) - max_apply)}


def _refresh(conn: Dict[str, Any], now: datetime) -> None:
    adapter = POS.get(conn["provider"])
    try:
        tok = adapter.refresh(_open(conn).get("refresh_token") or "")
    except PosError as e:
        if e.code in ("unauthorized", "reconnect", "no_token") or (e.status and 400 <= e.status < 500):
            _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"status": "error", "error": {
                "code": "reconnect", "message": f"{adapter.label} ne nous laisse plus lire vos ventes : reconnectez la caisse.", "at": now}}})
        else:
            _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"error": {"code": "refresh_later", "message": str(e)[:160], "at": now}}})
        return
    _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"tokens_sealed": _seal(tok), "expires_at": tok["expires_at"],
                                                                "status": "connected", "error": None}})


def _night(conn: Dict[str, Any], now: datetime, today: str) -> int:
    """Once per Paris day after 03:00; a big night goes on over the next ticks. A lease, not the
    day, keeps two ticks apart, so a cut tick never loses the night."""
    if not (conn.get("last_reconcile_day") != today or conn.get("reconcile_open")):
        return 0
    took = _db.pos_connections.update_one(
        {"id": conn["id"], "$or": [{"reconcile_lease": {"$exists": False}}, {"reconcile_lease": None}, {"reconcile_lease": {"$lt": now}}]},
        {"$set": {"reconcile_lease": now + RECONCILE_LEASE}})
    if not getattr(took, "modified_count", 0):
        return 0
    try:
        begin = _aware(conn.get("reconcile_begin")) if conn.get("reconcile_open") else None
        if begin is None:
            begin = (_aware(conn.get("last_reconcile_at")) or _aware(conn.get("created_at")) or now) - timedelta(hours=2)
        try:                                           # a store added in Square since: on the map, and its tickets tonight
            locs = POS.get(conn["provider"]).list_locations(_token(conn))
            if locs:
                ids = {l["id"] for l in locs}
                keep = {k: v for k, v in (conn.get("location_map") or {}).items() if k in ids}
                _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"locations": locs, "location_map": keep}})
                conn = {**conn, "locations": locs, "location_map": keep}
        except PosError as e:
            print(f"pos: locations not read tonight: {e}")
        res = reconcile(conn, now, begin=begin)
        if res["left"]:
            _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"reconcile_open": True, "reconcile_begin": begin}})
        else:
            _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"last_reconcile_day": today, "last_reconcile_at": now,
                                                                        "reconcile_open": False, "reconcile_begin": None}})
        return res["applied"]
    finally:
        _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"reconcile_lease": None}})


def _catchup(conn: Dict[str, Any], now: datetime) -> int:
    """Zelty never sends a failed webhook again: every CATCHUP_EVERY the last hours are read
    again, and what never came is applied (once: the tickets are claimed)."""
    hours = getattr(POS.get(conn["provider"]), "catchup_hours", 0)
    if not hours:
        return 0
    took = _db.pos_connections.update_one(
        {"id": conn["id"], "$or": [{"catchup_at": {"$exists": False}}, {"catchup_at": None}, {"catchup_at": {"$lte": now - CATCHUP_EVERY}}]},
        {"$set": {"catchup_at": now}})
    if not getattr(took, "modified_count", 0):
        return 0
    return reconcile(conn, now, begin=now - timedelta(hours=hours))["applied"]


def _drain_events(now: datetime, t0: datetime) -> int:
    """Waiting events, oldest first, a fair share per connection (load 2026-11-28)."""
    n = 0
    for cid in _db.pos_events.distinct("conn_id", {"state": "pending"}):
        if n >= TICK_EVENTS or (_now() - t0).total_seconds() > TICK_BUDGET_S:
            break
        for ev in list(_db.pos_events.find({"state": "pending", "conn_id": cid}, {"_id": 0}).sort("at", 1)
                       .limit(min(TICK_PER_CONN, TICK_EVENTS - n))):
            _run_event(ev)
            n += 1
    return n


def _settle_waiting_refunds(now: datetime) -> int:
    n = 0
    for t in list(_db.pos_tickets.find({"status": "refund_waiting", "at": {"$gte": now - timedelta(days=WAITING_REFUND_DAYS)}},
                                       {"_id": 0}).limit(500)):
        conn = _db.pos_connections.find_one({"id": t.get("conn_id"), "status": {"$in": ["connected", "error"]}}, {"_id": 0})
        if not conn:
            continue
        sale = _db.pos_tickets.find_one({"tenant_id": t["tenant_id"], "provider": t["provider"], "ticket_id": t.get("refund_of")}, {"_id": 0, "status": 1})
        if not sale or sale.get("status") in ("new", "processing"):
            continue
        _db.pos_tickets.update_one({"tenant_id": t["tenant_id"], "provider": t["provider"], "ticket_id": t["ticket_id"], "status": "refund_waiting"},
                                   {"$set": {"status": "new"}})
        apply_ticket(conn, {**t, "at": _aware(t.get("at"))})
        n += 1
    return n


def run_due(now: Optional[datetime] = None) -> Dict[str, Any]:
    """The 15-minute tick: retries, waiting refunds, tokens, cards out and back, the night check,
    disconnections. Idempotent; stops starting new work past TICK_BUDGET_S."""
    now = now or _now()
    t0 = _now()
    out = {"events": 0, "refunds": 0, "refreshed": 0, "synced": 0, "forgotten": 0, "reconciled": 0, "disconnected": 0, "errors": 0}
    if _db is None:
        return out
    late = lambda: (_now() - t0).total_seconds() > TICK_BUDGET_S  # noqa: E731
    out["events"] = _drain_events(now, t0)
    try:
        out["refunds"] = _settle_waiting_refunds(now)
    except Exception as e:
        out["errors"] += 1
        print(f"pos: waiting refunds: {e}")
    paris = now.astimezone(PARIS)
    today = paris.strftime("%Y-%m-%d")
    synced = 0
    for conn in list(_db.pos_connections.find({"status": {"$in": ["connected", "error", "disconnecting"]}}, {"_id": 0})):
        if late():
            break
        if not POS.offered(conn.get("provider")):      # its switch is off on Vercel (services/pos.SWITCHES)
            continue
        try:
            if conn.get("status") == "disconnecting":
                out["disconnected"] += int(_finish_disconnect(conn, now))
                continue
            if not conn.get("tokens_sealed"):              # taken away inside Square: nothing to ask until reconnected
                continue
            exp = _aware(conn.get("expires_at"))
            if exp and exp < now + REFRESH_BEFORE and _open(conn).get("refresh_token"):
                _refresh(conn, now)
                out["refreshed"] += 1
                conn = _db.pos_connections.find_one({"id": conn["id"]}, {"_id": 0}) or conn
            if conn.get("status") != "connected" or not _tenant_ok(conn["tenant_id"]):
                continue
            out["forgotten"] += cleanup_customers(conn)
            if synced < SYNC_TOTAL_PER_TICK:
                k = sync_customers(conn["id"], limit=min(SYNC_PER_TICK, SYNC_TOTAL_PER_TICK - synced))
                synced += k
                out["synced"] += k
            out["reconciled"] += _catchup(conn, now)
            conf_r = conn.get("reward") or {}
            if conf_r.get("group_id"):
                rs = _aware(conn.get("reward_synced_at"))
                dirty = bool(conf_r.get("on")) or _db.pos_customer_links.count_documents(
                    {"conn_id": conn["id"], "reward_in_group": True}) > 0
                if dirty and (not rs or now - rs > REWARD_SYNC_EVERY):
                    sync_reward_members(conn)
            if paris.hour >= RECONCILE_HOUR:
                out["reconciled"] += _night(conn, now, today)
        except Exception as e:
            out["errors"] += 1
            _db.pos_connections.update_one({"id": conn["id"]}, {"$set": {"error": {"code": "tick", "message": str(e)[:160], "at": now}}})
    return out


# ---------------------------------------------------------------------------
# Owner endpoints
# ---------------------------------------------------------------------------
def _adapter_or_404(provider: str):
    a = POS.get(provider)
    if a is None or not POS.offered(provider):
        raise _err(404, "unknown_caisse", "Caisse inconnue.")
    return a


def _mine(conn_id: str, tid: str) -> Dict[str, Any]:
    c = _db.pos_connections.find_one({"id": conn_id, "tenant_id": tid}, {"_id": 0})
    if not c:
        raise _err(404, "not_found", "Connexion introuvable.")
    return c


def _conn_out(c: Dict[str, Any]) -> Dict[str, Any]:
    start = datetime.now(PARIS).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    tick = {"tenant_id": c["tenant_id"], "conn_id": c["id"], "kind": "sale", "at": {"$gte": start}}
    return {"id": c["id"], "provider": c["provider"], "label": c.get("label"), "status": c.get("status"),
            "error": ({"code": c["error"].get("code"), "message": c["error"].get("message"), "at": _iso(c["error"].get("at"))}
                      if isinstance(c.get("error"), dict) else None),
            "merchant_name": c.get("merchant_name"), "locations": c.get("locations") or [], "location_map": c.get("location_map") or {},
            "connected_at": _iso(c.get("created_at")), "last_event_at": _iso(c.get("last_event_at")),
            "last_ticket_at": _iso(c.get("last_ticket_at")), "last_reconcile_day": c.get("last_reconcile_day"),
            "customers_linked": _db.pos_customer_links.count_documents({"conn_id": c["id"]}),
            "today": {"tickets": _db.pos_tickets.count_documents(tick),
                      "matched": _db.pos_tickets.count_documents({**tick, "status": "matched"})},
            "till_page": bool(getattr(POS.get(c["provider"]), "till_page", False)),
            "reward": {"on": bool((c.get("reward") or {}).get("on")),
                       "value_eur": (c.get("reward") or {}).get("value_eur"),
                       "label": (c.get("reward") or {}).get("label"),
                       "members": _db.pos_customer_links.count_documents({"conn_id": c["id"], "reward_in_group": True}),
                       "redeemed_today": _db.pos_tickets.count_documents({**tick, "reward_state": "redeemed"}),
                       "refused_today": _db.pos_tickets.count_documents({**tick, "reward_state": "refused"})},
            "failed_events": _db.pos_events.count_documents({"conn_id": c["id"], "state": "failed"}),
            "via": "key" if c.get("via") == "key" else "oauth"}


@router.get("/api/owner/pos")
def page(token_data: TokenData = Depends(require_role(READERS))):
    _need_plan(token_data)
    tid = token_data.tenant_id
    providers = []
    for n, cls in POS.adapters().items():
        if not POS.offered(n):
            continue
        a = cls()
        providers.append({"name": n, "label": cls.label, "configured": a.configured() and key_ok(),
                          "key_connect": bool(getattr(cls, "key_connect", False)) and key_ok(),
                          "oauth": bool(getattr(cls, "oauth", True)),
                          "key_hint": getattr(cls, "key_hint", "Développeurs › Clés API")})
    conns = [_conn_out(c) for c in _db.pos_connections.find({"tenant_id": tid, "status": {"$in": ["connected", "error"]}}, {"_id": 0})]
    return {"providers": providers, "connections": conns, "stores": _stores(tid)}


def _https(request: Request) -> bool:
    return request.url.scheme == "https" or (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip() == "https"


def _h(v: str) -> str:
    return hashlib.sha256((v or "").encode()).hexdigest()


@router.post("/api/owner/pos/{provider}/connect")
def connect(provider: str, request: Request, token_data: TokenData = Depends(require_role(OWNER))):
    a = _adapter_or_404(provider)
    _need_plan(token_data)
    if not getattr(a, "oauth", True):
        raise _err(409, "key_only", f"{a.label} se connecte avec une clé API.")
    if not a.configured() or not key_ok():
        raise _err(409, "not_configured", f"La connexion {a.label} n'est pas encore ouverte.")
    state = secrets.token_urlsafe(32)
    # the browser that clicked keeps a cookie; only that browser can finish (OAuth CSRF, pentest 2026-11-28:
    # an owner approving someone else's link on Square linked their caisse to that someone)
    nonce = secrets.token_urlsafe(32)
    _db.pos_oauth_states.insert_one({"state_hash": _h(state), "nonce_hash": _h(nonce), "provider": a.name,
                                     "tenant_id": token_data.tenant_id, "by": token_data.email, "at": _now(),
                                     "expires_at": _now() + timedelta(minutes=STATE_TTL_MIN)})
    resp = JSONResponse({"url": a.authorize_url(state)})
    resp.set_cookie(COOKIE, nonce, max_age=STATE_TTL_MIN * 60, httponly=True, samesite="lax", path="/api/pos", secure=_https(request))
    return resp


def _back(ok: bool, why: str = "") -> RedirectResponse:
    q = "caisse=ok" if ok else f"caisse=erreur&raison={why or 'inconnue'}"
    resp = RedirectResponse(f"/dashboard/parametres/api?{q}", status_code=303)
    resp.delete_cookie(COOKIE, path="/api/pos")
    return resp


def _door(provider: str) -> str:
    """The exact https address the caisse calls (env) — else the public app's."""
    exact = (os.environ.get(f"{provider.upper()}_WEBHOOK_URL") or "").strip()
    if exact:
        return exact
    base = (os.environ.get("PUBLIC_APP_URL") or "").strip().rstrip("/")
    return f"{base}/api/pos/{provider}/webhook" if base else ""


def _link(a, tid: str, tok: Dict[str, Any], by: Optional[str], via: str) -> Optional[str]:
    """The caisse account → this business (OAuth or a key). None when linked, else why not."""
    mid = tok.get("merchant_id")
    other = _db.pos_connections.find_one({"provider": a.name, "merchant_id": mid, "status": {"$ne": "disconnected"},
                                          "tenant_id": {"$ne": tid}}, {"_id": 0, "id": 1})
    if not mid or other:
        if via == "oauth":
            a.revoke(tok["access_token"])
        return "deja_liee"
    try:
        name = a.merchant_name(tok["access_token"])
        locs = a.list_locations(tok["access_token"])
    except PosError:
        name, locs = a.label, []
    if hasattr(a, "on_connect"):                     # Zelty: order.ended → our door, with this connection's secret
        try:
            tok = {**tok, **(a.on_connect(tok["access_token"], _door(a.name)) or {})}
        except PosError as e:
            print(f"pos: webhook not subscribed, the catch-up reads the orders: {e}")
    stores = _stores(tid)
    now = _now()
    mine = _db.pos_connections.find_one({"tenant_id": tid, "provider": a.name}, {"_id": 0})
    fields = {"tenant_id": tid, "provider": a.name, "label": a.label, "merchant_id": mid, "merchant_name": name, "locations": locs,
              "default_branch": stores[0]["id"] if stores else None, "tokens_sealed": _seal(tok), "expires_at": tok.get("expires_at"),
              "status": "connected", "error": None, "connected_by": by, "updated_at": now, "via": via,
              "scopes": list(getattr(a, "scopes", []) or [])}
    if mine:
        keep = {k: v for k, v in (mine.get("location_map") or {}).items() if any(l["id"] == k for l in locs)}
        _db.pos_connections.update_one({"id": mine["id"]}, {"$set": {**fields, "location_map": keep}})
        cid = mine["id"]
    else:
        cid = "pos_" + uuid.uuid4().hex[:16]
        _db.pos_connections.insert_one({"id": cid, "created_at": now, "location_map": {}, **fields})
    try:                                             # the regulars go to the caisse now, the rest with the tick
        sync_customers(cid, limit=CONNECT_PUSH, budget_s=8)
    except Exception as e:
        print(f"pos: first push left to the tick: {e}")
    try:
        import server as core
        core.log_audit("pos.connect", actor=by, actor_type="user", tenant_id=tid, target=cid, meta={"provider": a.name, "via": via})
    except Exception:
        pass
    return None


class KeyIn(BaseModel):
    api_key: str = Field(..., min_length=8, max_length=300)


@router.post("/api/owner/pos/{provider}/connect-key")
def connect_key(provider: str, body: KeyIn, token_data: TokenData = Depends(require_role(OWNER))):
    """A caisse that connects with a key the owner pastes (Zelty: Marketplace › FidClic › Activer)."""
    a = _adapter_or_404(provider)
    _need_plan(token_data)
    if not getattr(a, "key_connect", False) or not key_ok():
        raise _err(409, "not_configured", f"{a.label} ne se connecte pas avec une clé.")
    key = body.api_key.strip()
    # keys are base64-like: Zelty's carry « = » padding (sandbox key, 2026-12-05), « + » and « / » too
    if not re.fullmatch(r"[A-Za-z0-9_\-\.=+/]{8,300}", key):
        raise _err(400, "bad_key", "Clé API invalide : copiez-la telle quelle depuis votre compte " + a.label + ".")
    try:
        me = a.whoami(key)
    except PosError as e:
        if e.code == "brand_key":
            raise _err(400, "brand_key", str(e))
        if e.code in ("rate_limited", "unreachable"):
            raise _err(502, "unreachable", f"{a.label} ne répond pas : réessayez dans un instant.")
        if e.code in ("unauthorized", "not_found", "no_merchant") or (e.status and 400 <= e.status < 500):
            raise _err(400, "bad_key", f"{a.label} ne reconnaît pas cette clé.")
        raise _err(502, "unreachable", f"{a.label} ne répond pas : réessayez dans un instant.")
    why = _link(a, token_data.tenant_id, {"access_token": key, "refresh_token": "", "expires_at": None,
                                          "merchant_id": me["merchant_code"]}, token_data.email, via="key")
    if why == "deja_liee":
        raise _err(409, "already_linked", "Ce compte " + a.label + " est déjà relié à un autre commerce FidClic.")
    return {"ok": True}


@router.get("/api/pos/{provider}/callback")
def callback(provider: str, request: Request, code: str = "", state: str = "", error: str = ""):
    a = POS.get(provider)
    if a is None or not POS.offered(provider):
        return _back(False, "caisse")
    st = _db.pos_oauth_states.find_one_and_delete({"state_hash": _h(state), "provider": a.name}) if state else None
    if not st or (_aware(st.get("expires_at")) or _now()) <= _now():
        return _back(False, "lien")
    nonce = request.cookies.get(COOKIE) or ""
    if not nonce or not hmac.compare_digest(_h(nonce), st.get("nonce_hash") or ""):
        return _back(False, "lien")                  # not the browser that clicked « Connecter »
    if error or not code:
        return _back(False, "refus")
    tid = st["tenant_id"]
    if not _tenant_ok(tid):
        return _back(False, "plan")
    try:
        tok = a.exchange_code(code)
    except PosError:
        return _back(False, "code")
    why = _link(a, tid, tok, st.get("by"), via="oauth")
    if why:
        return _back(False, why)
    return _back(True)


@router.put("/api/owner/pos/connections/{conn_id}/locations")
def set_locations(conn_id: str, body: Dict[str, Any] = Body(...), token_data: TokenData = Depends(require_role(OWNER))):
    c = _mine(conn_id, token_data.tenant_id)
    m = body.get("map") if isinstance(body, dict) else None
    if not isinstance(m, dict):
        raise _err(400, "bad_map", "Carte des magasins attendue.")
    locs = {l["id"] for l in c.get("locations") or []}
    stores = {s["id"] for s in _stores(token_data.tenant_id)}
    clean = {}
    for k, v in m.items():
        if k not in locs:
            raise _err(400, "unknown_location", "Cet emplacement n'est pas celui de votre caisse.")
        if v in (None, ""):
            continue
        if v not in stores:
            raise _err(400, "unknown_store", "Établissement inconnu.")
        clean[k] = v
    _db.pos_connections.update_one({"id": conn_id}, {"$set": {"location_map": clean, "updated_at": _now()}})
    return {"ok": True, "location_map": clean}


@router.put("/api/owner/pos/connections/{conn_id}/reward")
def set_reward(conn_id: str, body: Dict[str, Any] = Body(...), token_data: TokenData = Depends(require_role(OWNER))):
    """« Récompense à la caisse » : on/off and what it is worth. On = Square
    gets a customer group, a fixed discount and the automatic pricing rule
    that ties them; off = the rule is removed, the clients leave the group."""
    _need_plan(token_data)
    conn = _mine(conn_id, token_data.tenant_id)
    if conn.get("status") != "connected":
        raise _err(409, "not_connected", "La caisse n'est pas connectée.")
    adapter = POS.get(conn["provider"])
    page = getattr(adapter, "till_page", False)          # Zelty: FidClic's own page takes it off the order
    if not page and not getattr(adapter, "till_rewards", False):
        raise _err(409, "no_till_rewards", "Cette caisse ne sait pas appliquer la récompense automatiquement.")
    if not isinstance(body, dict) or not isinstance(body.get("on"), bool):
        raise _err(400, "bad_body", "Précisez on: true/false.")
    conf = dict(conn.get("reward") or {})
    try:
        if body["on"]:
            raw = body.get("value_eur", conf.get("value_eur"))
            try:
                value = float(raw)
            except (TypeError, ValueError):
                raise _err(400, "reward_value", "Indiquez ce que vaut la récompense, en euros.")
            if not (0 < value <= MAX_REWARD_EUR) or value != value:
                raise _err(400, "reward_value", f"La valeur doit être entre 0,01 et {MAX_REWARD_EUR:.0f} €.")
            label = str(body.get("label") or conf.get("label") or "Récompense fidélité").strip()[:60] or "Récompense fidélité"
            if not page:
                token = _token(conn)
                if not conf.get("group_id"):
                    conf["group_id"] = adapter.create_group(token, f"FidClic — Récompense disponible")
                conf.update(adapter.ensure_reward_catalog(token, conf, label=label, amount_eur=value))
            conf.update({"on": True, "value_eur": round(value, 2), "label": label, "updated_at": _now()})
        else:
            if conf.get("rule_id"):
                adapter.drop_reward_rule(_token(conn), conf["rule_id"])
                conf.pop("rule_id", None)
            conf.update({"on": False, "updated_at": _now()})
    except PosError as e:
        return JSONResponse(status_code=502, content={"detail": {"code": e.code, "message": str(e)}})
    _db.pos_connections.update_one({"id": conn_id}, {"$set": {"reward": conf}, "$unset": {"reward_synced_at": ""}})
    try:
        sync_reward_members({**conn, "reward": conf})       # the owner sees it live, the tick finishes a long list
    except PosError:
        pass
    return {"ok": True, "reward": _conn_out(_mine(conn_id, token_data.tenant_id))["reward"]}


@router.post("/api/owner/pos/connections/{conn_id}/sync")
def sync_now(conn_id: str, token_data: TokenData = Depends(require_role(OWNER))):
    _need_plan(token_data)
    c = _mine(conn_id, token_data.tenant_id)
    if not POS.offered(c.get("provider")):
        raise _err(404, "unknown_caisse", "Caisse inconnue.")
    now = _now()
    took = _db.pos_connections.update_one(
        {"id": conn_id, "status": "connected",
         "$or": [{"manual_sync_at": {"$exists": False}}, {"manual_sync_at": None},
                 {"manual_sync_at": {"$lt": now - timedelta(seconds=MANUAL_COOLDOWN_S)}}]},
        {"$set": {"manual_sync_at": now}})
    if not getattr(took, "modified_count", 0):
        if c.get("status") != "connected":
            raise _err(409, "not_connected", "La caisse n'est pas connectée.")
        raise _err(429, "too_soon", "Une vérification vient d'être faite : réessayez dans 5 minutes.")
    try:
        pushed = sync_customers(conn_id, limit=SYNC_PER_TICK, budget_s=20)
        res = reconcile(c, now, begin=now - timedelta(days=2))
    except PosError as e:
        return JSONResponse(status_code=502, content={"detail": {"code": e.code, "message": str(e)}})
    return {"ok": True, "customers_pushed": pushed, "tickets_applied": res["applied"], "tickets_left": res["left"]}


@router.delete("/api/owner/pos/connections/{conn_id}")
def disconnect(conn_id: str, token_data: TokenData = Depends(require_role(OWNER))):
    """Stops at once (no sale is applied any more); the tick then removes FidClic's customers from
    the caisse and only then lets go of the tokens (pentest 2026-11-28: names stayed at Square)."""
    c = _mine(conn_id, token_data.tenant_id)
    if c.get("status") == "disconnected":
        return {"ok": True}
    _db.pos_connections.update_one({"id": conn_id}, {"$set": {"status": "disconnecting", "disconnect_requested_at": _now(), "error": None}})
    from features import pos_till
    pos_till.unpair_all(conn_id)
    try:
        import server as core
        core.log_audit("pos.disconnect", actor=token_data.email, actor_type="user", tenant_id=token_data.tenant_id, target=conn_id,
                       meta={"provider": c["provider"]})
    except Exception:
        pass
    return {"ok": True}
