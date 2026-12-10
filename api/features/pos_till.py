"""
The till page — FidClic inside the caisse's own screen (Zelty first).

Zelty opens https://app.fidclic.com/zelty/caisse in its « Fidélité » window
(Loyalty SDK). That page reads the open order from the till, the cashier scans
the client's card, and the reward comes off the order by itself.

WHAT THIS MODULE GIVES THE PAGE
    1. Pairing   one URL for every restaurant, so the page must prove which
                 shop it stands in. The owner gets a one-use code (Paramètres ›
                 Caisse, 10 minutes) and types it once on the iPad, which keeps
                 a token of its own (hashed here). The restaurant number the
                 till announces is never enough: anybody can open the URL.
    2. Scan      card code + order → the client's first name and tampons, the
                 Zelty customer to put on the order, the reward that waits. The
                 order remembers its card, so the visit is counted even when
                 Zelty does not know the client yet.
    3. Reward    « applied » or « kept ». Nothing is taken here: the reward is
                 reserved until the order ENDS (6 h at most: a long meal), and
                 handed over then — the signed webhook or the catch-up
                 (pos_connectors._apply_sale). A cancelled order frees it.

AGAINST CHEATING (pentest 2026-12-10)
    One reward, one discount: it stays reserved as long as its order is open.
    The discount given is the reward used: it is taken from the client it came
    from, even when the till names somebody else at the end. Another card on
    that order first takes the discount off (reward_on_order).
    One card on everybody's orders: 2 open orders at once, 5 visits a day (user, 2026-12-10).

An iPad's token reads a card of its own shop and says what became of the
reward. It opens nothing else. The amount is always FidClic's, never the
page's.
"""
from __future__ import annotations

import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StrictBool

from auth import TokenData, require_role
from features import pos_connectors as P
from services import pos as POS
from services.pos.base import PosError

router = APIRouter(tags=["caisse"])
_db = None

CODE_SIGNS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"     # no O/0, no I/1/L
CODE_TTL = timedelta(minutes=10)
HOLD = timedelta(hours=6)                         # a long meal: the reward stays with its order until it ends
OPEN_MAX = 2                                      # one card: orders open at once on the caisse
PER_DAY_MAX = 5                                  # one card: visits counted by the caisse in a day
WRONG_PER_15MIN = 10
MAX_TILLS = 50
ORDER_KEEP_S = 4 * 86400
ZELTY_WAIT_S = 4                                  # the client is at the counter


def init(db):
    global _db
    _db = db
    for coll, keys, kw in (
            ("pos_devices", "token_hash", {"unique": True}),
            ("pos_devices", "conn_id", {}),
            ("pos_pair_codes", "code_hash", {"unique": True}),
            ("pos_pair_codes", "conn_id", {}),
            ("pos_pair_codes", "expires_at", {"expireAfterSeconds": 0, "name": "exp_ttl"}),
            ("pos_pair_tries", [("who", 1), ("at", 1)], {}),
            ("pos_pair_tries", "at", {"expireAfterSeconds": 3600, "name": "at_ttl"}),
            ("pos_order_cards", [("tenant_id", 1), ("provider", 1), ("order_id", 1)], {"unique": True}),
            ("pos_order_cards", [("tenant_id", 1), ("customer_id", 1), ("at", -1)], {}),
            ("pos_tickets", [("tenant_id", 1), ("customer_id", 1), ("at", -1)], {}),
            ("pos_order_cards", "at", {"expireAfterSeconds": ORDER_KEEP_S, "name": "at_ttl"})):
        try:
            db[coll].create_index(keys, **kw)
        except Exception as e:
            print(f"pos_till: index {coll} {keys} skipped: {e}")


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------
def reward_cents(value_eur: Any, total_cents: Any) -> int:
    """What comes off the order: the owner's value, never more than the order."""
    try:
        v, total = float(value_eur), int(total_cents or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    if v != v or v <= 0 or v > P.MAX_REWARD_EUR or total <= 0:
        return 0
    return min(int(round(v * 100)), total)


def order_ref(body: Dict[str, Any]) -> str:
    """The till's order number, as the order's ticket will carry it."""
    v = body.get("order_id")
    if isinstance(v, int) and not isinstance(v, bool) and v > 0:
        return str(v)
    if isinstance(v, str) and re.fullmatch(r"[1-9][0-9]{0,17}", v):
        return v
    raise P._err(400, "no_order", "Aucune commande ouverte sur la caisse.")


def _norm_code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def _page_adapter(provider: str):
    a = P._adapter_or_404(provider)
    if not getattr(a, "till_page", False):
        raise P._err(404, "unknown_caisse", "Caisse inconnue.")
    return a


# ---------------------------------------------------------------------------
# The owner: a code for an iPad, the iPads paired
# ---------------------------------------------------------------------------
@router.post("/api/owner/pos/connections/{conn_id}/till-code")
def till_code(conn_id: str, token_data: TokenData = Depends(require_role(P.OWNER))):
    P._need_plan(token_data)
    conn = P._mine(conn_id, token_data.tenant_id)
    _page_adapter(conn["provider"])
    if conn.get("status") != "connected":
        raise P._err(409, "not_connected", "La caisse n'est pas connectée.")
    code = "".join(secrets.choice(CODE_SIGNS) for _ in range(8))
    until = P._now() + CODE_TTL
    _db.pos_pair_codes.delete_many({"conn_id": conn_id})                  # one code at a time
    _db.pos_pair_codes.insert_one({"code_hash": P._h(code), "conn_id": conn_id, "tenant_id": token_data.tenant_id,
                                   "provider": conn["provider"], "by": token_data.email, "expires_at": until})
    return {"code": f"{code[:4]}-{code[4:]}", "expires_at": P._iso(until)}


@router.get("/api/owner/pos/connections/{conn_id}/tills")
def tills(conn_id: str, token_data: TokenData = Depends(require_role(P.READERS))):
    P._need_plan(token_data)
    P._mine(conn_id, token_data.tenant_id)
    return {"tills": [{"id": d["id"], "name": d.get("name"), "paired_at": P._iso(d.get("created_at")), "last_seen_at": P._iso(d.get("last_seen_at"))}
                      for d in _db.pos_devices.find({"conn_id": conn_id, "tenant_id": token_data.tenant_id, "revoked_at": None}, {"_id": 0})
                      .sort("created_at", 1)]}


@router.delete("/api/owner/pos/connections/{conn_id}/tills/{till_id}")
def remove_till(conn_id: str, till_id: str, token_data: TokenData = Depends(require_role(P.OWNER))):
    P._mine(conn_id, token_data.tenant_id)
    _db.pos_devices.update_one({"id": till_id, "conn_id": conn_id, "tenant_id": token_data.tenant_id, "revoked_at": None},
                               {"$set": {"revoked_at": P._now()}})
    _audit("pos.till_removed", token_data.email, token_data.tenant_id, till_id)
    return {"ok": True}


def unpair_all(conn_id: str) -> None:
    """The caisse is disconnected: its iPads are out, its code dies."""
    _db.pos_devices.update_many({"conn_id": conn_id, "revoked_at": None}, {"$set": {"revoked_at": P._now()}})
    _db.pos_pair_codes.delete_many({"conn_id": conn_id})


def _audit(action: str, actor: Optional[str], tid: str, target: str) -> None:
    try:
        import server as core
        core.log_audit(action, actor=actor or "", actor_type="user", tenant_id=tid, target=target)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# The iPad
# ---------------------------------------------------------------------------
class PairIn(BaseModel):
    code: str = Field(..., min_length=1, max_length=40)
    name: str = Field("", max_length=80)


@router.post("/api/pos/{provider}/till/pair")
def pair(provider: str, body: PairIn, request: Request):
    import server as core
    a = _page_adapter(provider)
    who = P._h("pair:" + core._client_ip(request))[:32]
    now = P._now()
    if _db.pos_pair_tries.count_documents({"who": who, "at": {"$gte": now - timedelta(minutes=15)}}) >= WRONG_PER_15MIN:
        raise P._err(429, "too_many", "Trop d'essais : réessayez dans 15 minutes.")
    row = _db.pos_pair_codes.find_one_and_delete({"code_hash": P._h(_norm_code(body.code)), "provider": a.name})
    conn = None
    if row and (P._aware(row.get("expires_at")) or now) > now:
        conn = _db.pos_connections.find_one({"id": row["conn_id"], "status": "connected"}, {"_id": 0})
    if not conn:
        _db.pos_pair_tries.insert_one({"who": who, "at": now})
        raise P._err(400, "bad_code", "Code incorrect ou expiré : redemandez un code dans FidClic › Paramètres › Caisse.")
    if _db.pos_devices.count_documents({"conn_id": conn["id"], "revoked_at": None}) >= MAX_TILLS:
        raise P._err(409, "too_many_tills", f"{MAX_TILLS} appareils au maximum : retirez-en un dans FidClic.")
    token = secrets.token_urlsafe(36)
    name = " ".join(re.sub(r"[<>]", "", body.name or "").split())[:60] or f"Caisse {a.label}"
    did = "till_" + uuid.uuid4().hex[:16]
    _db.pos_devices.insert_one({"id": did, "conn_id": conn["id"], "tenant_id": conn["tenant_id"], "provider": a.name, "name": name,
                                "token_hash": P._h(token), "created_at": now, "last_seen_at": now, "revoked_at": None, "by": row.get("by")})
    _audit("pos.till_paired", row.get("by"), conn["tenant_id"], did)
    return {"token": token, "shop": _shop(conn["tenant_id"])}


def _shop(tid: str) -> str:
    return (_db.tenants.find_one({"id": tid}, {"_id": 0, "name": 1}) or {}).get("name") or "FidClic"


def till_conn(provider: str, request: Request) -> Dict[str, Any]:
    """The connection this iPad belongs to."""
    _page_adapter(provider)
    tok = (request.headers.get("x-fidclic-till") or "").strip()
    d = _db.pos_devices.find_one({"token_hash": P._h(tok), "provider": provider, "revoked_at": None}, {"_id": 0}) if 20 <= len(tok) <= 100 else None
    conn = _db.pos_connections.find_one({"id": d["conn_id"], "tenant_id": d["tenant_id"], "status": {"$in": ["connected", "error"]}}, {"_id": 0}) if d else None
    if not conn:
        raise P._err(401, "not_paired", "Cet appareil n'est pas relié à FidClic.")
    if not P._tenant_ok(conn["tenant_id"]):
        raise P._err(403, "plan", "FidClic n'est pas actif pour ce commerce.")
    now = P._now()
    if now - (P._aware(d.get("last_seen_at")) or now - timedelta(days=1)) > timedelta(minutes=10):
        _db.pos_devices.update_one({"id": d["id"]}, {"$set": {"last_seen_at": now}})
    return conn


@router.get("/api/pos/{provider}/till/me")
def me(provider: str, request: Request):
    return {"shop": _shop(till_conn(provider, request)["tenant_id"])}


class ScanIn(BaseModel):
    code: str = Field(..., min_length=1, max_length=500)
    order_id: Any = None
    restaurant_id: Any = None
    total_cents: int = Field(0, ge=0, le=10_000_000)


class RewardIn(BaseModel):
    order_id: Any = None
    applied: StrictBool
    total_cents: int = Field(0, ge=0, le=10_000_000)


def _key(conn: Dict[str, Any], oid: str) -> Dict[str, Any]:
    return {"tenant_id": conn["tenant_id"], "provider": conn["provider"], "order_id": oid}


def _open_order(conn: Dict[str, Any], oid: str) -> None:
    if _db.pos_tickets.find_one({"tenant_id": conn["tenant_id"], "provider": conn["provider"], "ticket_id": oid}, {"_id": 0, "ticket_id": 1}):
        raise P._err(409, "order_done", "Cette commande est déjà terminée.")


@router.post("/api/pos/{provider}/till/scan")
def scan(provider: str, body: ScanIn, request: Request):
    import server as core
    conn = till_conn(provider, request)
    oid = order_ref({"order_id": body.order_id})
    if str(body.restaurant_id) != str(conn.get("merchant_id")):
        raise P._err(409, "wrong_restaurant", "Cette caisse n'est pas celle du commerce relié à FidClic.")
    _open_order(conn, oid)
    code = core.barcode_from(body.code)
    cust = _db.customers.find_one({"tenant_id": conn["tenant_id"], "barcode_id": code, **P._live()}, {"_id": 0}) if code else None
    if not cust:
        raise P._err(404, "unknown_card", "Carte inconnue dans ce commerce.")
    key = _key(conn, oid)
    was = _db.pos_order_cards.find_one(key, {"_id": 0}) or {}
    if was.get("customer_id") != cust["id"]:
        if (was.get("reward") or {}).get("state") == "applied":    # its discount is on the order: off first
            raise P._err(409, "reward_on_order", "La récompense d'un autre client est déjà sur cette commande : retirez-la d'abord.")
        if too_many_today(conn["tenant_id"], cust["id"]):
            raise P._err(409, "too_many_today", f"Cette carte a déjà {PER_DAY_MAX} passages aujourd'hui.")
        if _open_orders(conn, cust["id"]) >= OPEN_MAX:
            raise P._err(409, "too_many_open", f"Cette carte est déjà sur {OPEN_MAX} commandes en cours : terminez-les d'abord.")
        _db.pos_order_cards.update_one(key, {"$set": {"customer_id": cust["id"], "conn_id": conn["id"], "at": P._now()},
                                             "$unset": {"reward": ""}}, upsert=True)
        was = {"customer_id": cust["id"]}
    from features import merchant_api as M
    from features import store_cards as SC
    SC.set_for_customer(cust)                              # the reward of the client's home store
    out = M.customer_out(cust, M._threshold(conn["tenant_id"]))
    _t, _p, points = P._reward_programme(conn["tenant_id"])
    return {"customer": {"first_name": out["first_name"], "stamps": out["stamps"], "threshold": out["reward_threshold"],
                         "points": out["points"], "programme": "points" if points else "stamps"},
            "zelty_customer_id": _caisse_customer(conn, cust), "reward": _reward(conn, cust, was, body.total_cents)}


def _open_orders(conn: Dict[str, Any], customer_id: str) -> int:
    return _db.pos_order_cards.count_documents({"tenant_id": conn["tenant_id"], "provider": conn["provider"], "customer_id": customer_id,
                                                "done_at": None, "at": {"$gte": P._now() - HOLD}})


def too_many_today(tid: str, customer_id: str) -> bool:
    """One card on everybody's orders. No gap is asked between two visits (several a day are
    real), only a limit on their number (user, 2026-12-10)."""
    start = datetime.now(P.PARIS).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return _db.pos_tickets.count_documents({"tenant_id": tid, "customer_id": customer_id, "at": {"$gte": start},
                                            "kind": "sale", "status": "matched"}) >= PER_DAY_MAX


def _caisse_customer(conn: Dict[str, Any], cust: Dict[str, Any]) -> Optional[int]:
    """The caisse's customer of this card — made now when it is not there yet. The
    caisse slow or busy: None, the order's own note is enough (_till_card)."""
    link = _db.pos_customer_links.find_one({"conn_id": conn["id"], "customer_id": cust["id"]}, {"_id": 0, "provider_customer_id": 1}) or {}
    pid = link.get("provider_customer_id")
    if not pid:
        try:
            a = POS.get(conn["provider"])
            a.retry_wait, a.timeout = 0, ZELTY_WAIT_S
            given, family = P._split(cust.get("name") or "")
            ref = P._scan_code(conn["tenant_id"], cust["barcode_id"])
            pid = a.push_customers(P._token(conn), [{"fidclic_id": cust["id"], "reference_id": ref, "given_name": given, "family_name": family}]).get(cust["id"])
        except PosError:
            pid = None
        if pid:
            _db.pos_customer_links.update_one({"conn_id": conn["id"], "customer_id": cust["id"]}, {"$set": {
                "tenant_id": conn["tenant_id"], "provider": conn["provider"], "provider_customer_id": pid,
                "reference_id": ref, "origin": "pushed", "at": P._now()}}, upsert=True)
    return int(pid) if pid and str(pid).isdigit() else None


# ---------------------------------------------------------------------------
# The reward of this order
# ---------------------------------------------------------------------------
def _hold_of(customer_id: str) -> Optional[str]:
    """The reservation in force on this client's reward (any till, borne or site)."""
    h = (_db.customers.find_one({"id": customer_id}, {"_id": 0, "reward_hold": 1}) or {}).get("reward_hold") or {}
    until = P._aware(h.get("until"))
    return h.get("id") if h.get("id") and until and until > P._now() else None


def _name(conn: Dict[str, Any], customer_id: str) -> str:
    r = _db.rewards_earned.find_one({"tenant_id": conn["tenant_id"], "customer_id": customer_id, "status": "pending"},
                                    {"_id": 0, "reward_description": 1}, sort=[("earned_at", 1)]) or {}
    tpl = _db.card_templates.find_one({"tenant_id": conn["tenant_id"]}, {"_id": 0, "reward_description": 1}) or {}
    return str(r.get("reward_description") or tpl.get("reward_description") or (conn.get("reward") or {}).get("label") or "Récompense fidélité")[:120]


def _reward(conn: Dict[str, Any], cust: Dict[str, Any], row: Dict[str, Any], total: int) -> Dict[str, Any]:
    mine = row.get("reward") or {}
    if cust["id"] not in P._reward_wanted(conn["tenant_id"], ids=[cust["id"]]):
        return {"state": "none"}
    name, conf = _name(conn, cust["id"]), conn.get("reward") or {}
    cents = reward_cents(conf.get("value_eur"), total) if conf.get("on") else 0
    if not conf.get("on"):
        return {"state": "manual", "name": name}
    held = _hold_of(cust["id"])
    if held and held != mine.get("hold_id"):
        return {"state": "held", "name": name}
    state = {"applied": "applied", "kept": "kept"}.get(mine.get("state"), "ready")
    if state == "applied":                                 # the total read again already has it off
        cents = int(mine.get("cents") or 0)
    return {"state": state, "name": name, "cents": cents}


def _release(tid: str, row: Dict[str, Any]) -> None:
    hid = (row.get("reward") or {}).get("hold_id")
    if hid and row.get("customer_id"):
        _db.customers.update_one({"id": row["customer_id"], "tenant_id": tid, "reward_hold.id": hid}, {"$unset": {"reward_hold": ""}})


@router.post("/api/pos/{provider}/till/reward")
def reward(provider: str, body: RewardIn, request: Request):
    """The cashier's screen: the reward is on this order, or the client keeps it."""
    conn = till_conn(provider, request)
    oid = order_ref({"order_id": body.order_id})
    key = _key(conn, oid)
    row = _db.pos_order_cards.find_one(key, {"_id": 0})
    if not row:
        raise P._err(404, "not_scanned", "Scannez d'abord la carte du client.")
    _open_order(conn, oid)
    cid = row["customer_id"]
    mine = row.get("reward") or {}
    if not body.applied:
        _release(conn["tenant_id"], row)
        _db.pos_order_cards.update_one({**key, "customer_id": cid}, {"$set": {"reward": {"state": "kept"}}})
        return {"ok": True, "cents": 0}
    cust = _db.customers.find_one({"id": cid, "tenant_id": conn["tenant_id"], **P._live()}, {"_id": 0})
    conf = conn.get("reward") or {}
    from features import store_cards as SC
    SC.set_for_customer(cust)
    cents = reward_cents(conf.get("value_eur"), body.total_cents) if conf.get("on") else 0
    if not cust or not cents or cid not in P._reward_wanted(conn["tenant_id"], ids=[cid]):
        raise P._err(409, "no_reward", "Ce client n'a pas de récompense disponible.")
    now = P._now()
    hid = mine.get("hold_id") or "hold_" + secrets.token_hex(12)
    took = _db.customers.update_one(
        {"id": cid, "tenant_id": conn["tenant_id"],
         "$or": [{"reward_hold": {"$exists": False}}, {"reward_hold": None}, {"reward_hold.until": {"$lte": now}}, {"reward_hold.id": hid}]},
        {"$set": {"reward_hold": {"id": hid, "until": now + HOLD, "key_id": conn["id"], "key_name": conn.get("label"), "at": now}}})
    if not getattr(took, "matched_count", 0):
        raise P._err(409, "reward_held", "Cette récompense est déjà utilisée sur une autre commande.")
    _db.pos_order_cards.update_one({**key, "customer_id": cid}, {"$set": {"reward": {"state": "applied", "cents": cents, "hold_id": hid, "at": now}}})
    return {"ok": True, "cents": cents}


# ---------------------------------------------------------------------------
# The order's end (pos_connectors._apply_sale)
# ---------------------------------------------------------------------------
def card_of_order(conn: Dict[str, Any], t: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The card scanned on the page for this order, when the caisse names no client."""
    row = _db.pos_order_cards.find_one(_key(conn, str(t.get("ticket_id"))), {"_id": 0, "customer_id": 1})
    return _db.customers.find_one({"id": row["customer_id"], "tenant_id": conn["tenant_id"], **P._live()}, {"_id": 0}) if row else None


def order_cancelled(conn: Dict[str, Any], order_id: Any) -> None:
    """The order was cancelled on the till: its reward is free again, the card is on one order less."""
    key = _key(conn, str(order_id))
    row = _db.pos_order_cards.find_one_and_update({**key, "done_at": None}, {"$set": {"done_at": P._now()}}, {"_id": 0})
    if row:
        _release(conn["tenant_id"], row)


def reward_of_order(conn: Dict[str, Any], t: Dict[str, Any]) -> Dict[str, Any]:
    """The reward put on this order is handed over now, once (idempotent on the order). It is the
    reward of the client it was applied for: the till naming somebody else at the end does not
    undo a discount that was given."""
    from features import merchant_api as M
    key = _key(conn, str(t.get("ticket_id")))
    row = _db.pos_order_cards.find_one(key, {"_id": 0}) or {}
    if row and not row.get("done_at"):
        _db.pos_order_cards.update_one(key, {"$set": {"done_at": P._now()}})
    mine = row.get("reward") or {}
    if mine.get("state") != "applied":
        return {}
    who = {"reward_customer_id": row.get("customer_id")}
    eur = round(int(mine.get("cents") or 0) / 100.0, 2)
    try:
        M.redeem(M.RedeemIn(customer=row["customer_id"], reward_name=((conn.get("reward") or {}).get("label") or "Récompense fidélité"),
                            reward_value_eur=eur, hold_id=mine.get("hold_id"),
                            external_id=f"{t['provider']}:{t['ticket_id']}:reward"), c=P._caller(conn))
        _release(conn["tenant_id"], row)
        return {"reward_state": "redeemed", "reward_eur": eur, **who}
    except HTTPException as e:
        if not 400 <= e.status_code < 500:
            raise
        _release(conn["tenant_id"], row)
        d = e.detail if isinstance(e.detail, dict) else {}
        return {"reward_state": "refused", "reward_eur": eur, "reward_reason": str(d.get("code") or e.detail)[:80], **who}
