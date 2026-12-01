"""« Payer avec FidClic » — the SumUp Solo terminal driven from the till (user, 2026-11-30).

SumUp puts no customer on an in-store sale and sends no in-store webhook, so
a scanned card never reaches a SumUp sale by itself. The way round, decided
with the user (no time-matching, no « à relier »):

    1. the till scans the card in FidClic and types / picks the amount
    2. the cashier CHOOSES the offer or reward — nothing is preselected;
       « garder pour plus tard » = choose nothing
    3. FidClic works out what is left (quote) and sends it to the Solo
       (SumUp Cloud API, Reader Checkout); a card reward is held meanwhile
    4. SumUp answers on a one-payment link (return_url), the till polls, the
       tick looks again — and in every case FidClic ASKS SUMUP: the body of a
       callback is never believed
    5. paid at exactly the amount sent → the visit, its tampons / points and the
       reward are written once (external_id « sumup:<transaction> »), and the
       sale is a matched ticket the night check will not count again; a later
       refund on SumUp cancels the visit like any caisse (features/pos_connectors)

Declined, cancelled, no answer in 24 h → nothing written, the reward free again.
A different amount than the one sent → « mismatch »: nothing written, the owner looks.

Who: the till (owner, administrateur, manager, staff — their own establishments)
pays; the owner pairs and removes terminals. Plan: « API & Intégrations ».
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from auth import TokenData, require_role
from services import pos as POS
from services.pos.base import PosError

router = APIRouter(tags=["caisse"])
_db = None

TILL = ["business_owner", "administrateur", "manager", "staff"]
OWNER = ["business_owner"]
PROVIDER = "sumup"
OPEN = ("sending", "waiting", "recording")
FINAL = ("paid", "failed", "cancelled", "expired", "mismatch")
CHECK_EVERY_S = 3               # the till polls every 2 s: SumUp is asked at most every 3 s per payment
BUSY_S = 120                    # a payment waiting on a Solo keeps it for this long (60 s to start + the PIN)
HOLD_FOR = timedelta(minutes=20)
GIVE_UP = timedelta(hours=24)
TICK_MAX = 200
TICK_AFTER_S = 30               # the tick leaves fresh payments to the till and the callback
RECORD_STALE_S = 60
RECORD_ATTEMPTS = 5
MAX_BODY = 16 * 1024


def init(db):
    global _db
    _db = db
    for keys, kw in (("id", {"unique": True}), ([("tenant_id", 1), ("created_at", -1)], {}),
                     ([("status", 1), ("created_at", 1)], {}), ([("reader_id", 1), ("status", 1)], {})):
        try:
            db.pos_payments.create_index(keys, **kw)
        except Exception as e:
            print(f"pos_pay: index {keys} skipped: {e}")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(v: Any) -> Optional[datetime]:
    if not isinstance(v, datetime):
        return None
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def _err(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def _h(v: str) -> str:
    return hashlib.sha256((v or "").encode()).hexdigest()


def _eur(v: float) -> str:
    return f"{float(v):,.2f}".replace(",", " ").replace(".", ",") + " €"


def _adapter():
    return POS.get(PROVIDER)


def _on() -> None:
    """The SumUp switch (services/pos.offered): off, the Solo does not exist for anyone."""
    if not POS.offered(PROVIDER):
        raise _err(404, "unknown_caisse", "Caisse inconnue.")


def _P():
    from features import pos_connectors as P
    return P


def _conn(tid: str, required: bool = True) -> Optional[Dict[str, Any]]:
    c = _db.pos_connections.find_one({"tenant_id": tid, "provider": PROVIDER, "status": "connected"}, {"_id": 0})
    if not c and required:
        raise _err(404, "no_terminal", "Aucun terminal SumUp n'est relié à ce commerce.")
    return c


def _reader(conn: Dict[str, Any], rid: str) -> Dict[str, Any]:
    r = next((x for x in conn.get("readers") or [] if isinstance(x, dict) and x.get("id") == rid), None)
    if not r:
        raise _err(404, "no_terminal", "Terminal inconnu : rouvrez la page.")
    return r


def _allowed_stores(token: TokenData) -> Optional[set]:
    """None = every establishment (the owner)."""
    if token.role == "business_owner":
        return None
    from features import store_scope as S
    return set(S.resolve(token, requested="").allowed)


def _plan(tid: str) -> None:
    if not _P()._tenant_ok(tid):
        raise _err(403, "plan", "Votre offre n'inclut pas « API & Intégrations ».")


def _num(v: Any, what: str, lo: float = 0.0, hi: float = 100000.0, strict_lo: bool = True) -> float:
    try:
        if isinstance(v, bool) or v is None or isinstance(v, (list, dict)):
            raise ValueError
        f = float(str(v).replace(",", ".").strip())
    except (TypeError, ValueError):
        raise _err(400, "bad_number", f"{what} : un nombre, par exemple 12,50.")
    if not math.isfinite(f) or (f <= lo if strict_lo else f < lo) or f > hi:
        raise _err(400, "bad_number", f"{what} invalide.")
    return round(f, 2)


# ---------------------------------------------------------------------------
# Terminals (the owner pairs; the till lists)
# ---------------------------------------------------------------------------
class PairIn(BaseModel):
    pairing_code: str = Field(..., min_length=1, max_length=20)
    name: str = Field("Solo", max_length=80)
    branch_id: Optional[str] = Field(None, max_length=80)


class ReaderEdit(BaseModel):
    name: Optional[str] = Field(None, max_length=80)
    branch_id: Optional[str] = Field(None, max_length=80)


def _clean_name(v: Optional[str]) -> str:
    return re.sub(r"[<>\"'`]", "", (v or "").strip())[:60] or "Solo"


def _check_store(tid: str, branch_id: Optional[str]) -> Optional[str]:
    stores = [s["id"] for s in _P()._stores(tid)]
    b = (branch_id or "").strip() or None
    if b is None:
        if len(stores) > 1:
            raise _err(400, "store_needed", "Choisissez l'établissement où est posé ce terminal.")
        return stores[0] if stores else None
    if b not in stores:
        raise _err(400, "unknown_store", "Établissement inconnu.")
    return b


def _owned_conn(conn_id: str, tid: str) -> Dict[str, Any]:
    c = _P()._mine(conn_id, tid)
    a = POS.get(c["provider"])
    if not getattr(a, "terminal", False):
        raise _err(409, "no_terminal", f"{c.get('label') or c['provider']} ne pilote pas de terminal depuis FidClic.")
    if c.get("status") != "connected":
        raise _err(409, "not_connected", "La caisse n'est pas connectée.")
    return c


@router.post("/api/owner/pos/connections/{conn_id}/readers", status_code=201)
def pair(conn_id: str, body: PairIn, token_data: TokenData = Depends(require_role(OWNER))):
    _on()
    _P()._need_plan(token_data)
    c = _owned_conn(conn_id, token_data.tenant_id)
    branch = _check_store(token_data.tenant_id, body.branch_id)
    a = _adapter()
    try:
        r = a.pair_reader(_P()._token(c), c["merchant_id"], body.pairing_code, _clean_name(body.name))
    except PosError as e:
        if e.code in ("not_found", "bad_pairing_code") or e.status in (400, 404, 409, 422):
            raise _err(400, "bad_code", "Code d'appairage inconnu ou expiré : sur le Solo, ouvrez Connexions › API › "
                                        "Connecter et saisissez le nouveau code (valable 5 minutes).")
        if e.code in ("unauthorized", "reconnect"):
            raise _err(409, "reconnect", "SumUp ne nous laisse plus entrer : reconnectez SumUp.")
        raise _err(502, "unreachable", "SumUp ne répond pas : réessayez dans un instant.")
    row = {"id": r["id"], "name": _clean_name(r.get("name") or body.name), "model": r.get("model"),
           "identifier": r.get("identifier"), "branch_id": branch, "paired_at": _now(), "by": token_data.email}
    _db.pos_connections.update_one({"id": c["id"]}, {"$pull": {"readers": {"id": r["id"]}}})
    _db.pos_connections.update_one({"id": c["id"]}, {"$push": {"readers": row}})
    _audit("pos.reader.pair", token_data, c["id"], {"reader": r["id"], "branch_id": branch})
    return {"reader": _reader_out(row)}


@router.put("/api/owner/pos/connections/{conn_id}/readers/{reader_id}")
def edit_reader(conn_id: str, reader_id: str, body: ReaderEdit, token_data: TokenData = Depends(require_role(OWNER))):
    _on()
    c = _owned_conn(conn_id, token_data.tenant_id)
    _reader(c, reader_id)
    sets: Dict[str, Any] = {}
    if body.branch_id is not None:
        sets["readers.$.branch_id"] = _check_store(token_data.tenant_id, body.branch_id)
    if body.name is not None:
        sets["readers.$.name"] = _clean_name(body.name)
    if sets:
        _db.pos_connections.update_one({"id": c["id"], "readers.id": reader_id}, {"$set": sets})
    return {"reader": _reader_out(_reader(_db.pos_connections.find_one({"id": c["id"]}, {"_id": 0}), reader_id))}


@router.delete("/api/owner/pos/connections/{conn_id}/readers/{reader_id}")
def remove_reader(conn_id: str, reader_id: str, token_data: TokenData = Depends(require_role(OWNER))):
    _on()
    c = _P()._mine(conn_id, token_data.tenant_id)
    _reader(c, reader_id)
    if c.get("status") == "connected":
        try:
            _adapter().delete_reader(_P()._token(c), c["merchant_id"], reader_id)
        except PosError as e:
            print(f"pos_pay: reader not removed at SumUp (kept removed here): {e}")
    _db.pos_connections.update_one({"id": c["id"]}, {"$pull": {"readers": {"id": reader_id}}})
    _audit("pos.reader.remove", token_data, c["id"], {"reader": reader_id})
    return {"ok": True}


def _reader_out(r: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": r.get("id"), "name": r.get("name"), "model": r.get("model"), "branch_id": r.get("branch_id")}


@router.get("/api/owner/pos/terminals")
def terminals(token_data: TokenData = Depends(require_role(TILL))):
    """The terminals this till may send an amount to: its own establishments'."""
    if not POS.offered(PROVIDER):
        return {"terminals": [], "ready": False}
    c = _conn(token_data.tenant_id, required=False)
    a = _adapter()
    if not c or not _P()._tenant_ok(token_data.tenant_id):
        return {"terminals": [], "ready": False}
    allowed = _allowed_stores(token_data)
    rows = [_reader_out(r) for r in c.get("readers") or [] if isinstance(r, dict)
            and (allowed is None or not r.get("branch_id") or r.get("branch_id") in allowed)]
    return {"terminals": rows, "ready": bool(a and a.pay_ready())}


# ---------------------------------------------------------------------------
# The quote — what the Solo will ask, worked out like the scan does
# ---------------------------------------------------------------------------
class PayIn(BaseModel):
    reader_id: str = Field(..., min_length=1, max_length=80)
    barcode_id: str = Field(..., min_length=2, max_length=300)
    amount_paid: Any = 0
    amount_manual: bool = False
    items: Optional[List[Dict[str, Any]]] = Field(None, max_length=200)
    apply: Optional[str] = Field(None, max_length=120)
    reward_item_id: Optional[str] = Field(None, max_length=80)
    reward_value: Any = None
    persons: Any = None
    paper_stamps: Any = None
    branch_id: Optional[str] = Field(None, max_length=80)
    expected_net: Any = None


def _quote(body: PayIn, token: TokenData) -> Dict[str, Any]:
    import server as core
    from features import multi_person as MP
    from features import scan_page as SP
    from features import store_cards as SC
    tid = token.tenant_id
    _plan(tid)
    conn = _conn(tid)
    reader = _reader(conn, body.reader_id)
    items = [{"item_id": str(i.get("item_id") or i.get("id") or "")[:80], "qty": i.get("qty")}
             for i in (body.items or []) if isinstance(i, dict)]
    req = core.ScanRequest(barcode_id=body.barcode_id, amount_paid=0.0, items=items or None, apply=body.apply or None,
                           amount_manual=True, persons=body.persons, paper_stamps=body.paper_stamps,
                           branch_id=body.branch_id or reader.get("branch_id"))
    core._scan_gate(req, token)                         # the till's code + the visit's establishment
    stores = [s["id"] for s in _P()._stores(tid)]
    if reader.get("branch_id") and len(stores) > 1 and req.branch_id != reader["branch_id"]:
        raise _err(403, "other_store", "Ce terminal est celui d'un autre établissement.")
    code = core.barcode_from(body.barcode_id)
    cust = _db.customers.find_one({"tenant_id": tid, "barcode_id": code}, {"_id": 0})
    if not cust:
        raise _err(404, "no_card", "Aucun client trouvé avec ce code.")
    if cust.get("deleted_at"):
        raise HTTPException(status_code=410, detail=core.DELETED_CARD_MSG)
    gross = None
    if items and not body.amount_manual:
        total, lines = core._items_to_amount(tid, items)
        if lines:
            gross = total
    if gross is None:
        gross = _num(body.amount_paid, "Montant", hi=core.MAX_VISIT_AMOUNT)
    if not 0 < gross <= core.MAX_VISIT_AMOUNT:
        raise _err(400, "bad_amount", "Montant invalide.")
    SC.set_for_customer(cust)                          # the client's home store's card, as the scan reads it
    tpl = _db.card_templates.find_one({"tenant_id": tid}) or {}
    tenant = _db.tenants.find_one({"id": tid}, {"_id": 0, "name": 1, "sector": 1, "activity_key": 1}) or {}
    MP.persons(body.persons, tenant, tpl)              # refused now, before the card is charged
    core._paper_stamps_check(cust, tid, body.paper_stamps, int(cust.get("visits") or 0))
    discount, value, title, kind = 0.0, None, None, None
    if body.apply:
        hit = next((x for x in SP.applicables(tid, cust, tpl) if x.get("id") == body.apply), None)
        if not hit or hit.get("after_visit") or not hit.get("available", True):
            raise _err(409, "not_available", "Cette offre ou récompense n'est pas disponible pour ce client aujourd'hui.")
        kind, title = hit.get("kind"), hit.get("title")
        if kind == "offer":
            val = float(hit.get("discount_value") or 0)
            cut = gross * val / 100 if hit.get("discount_type") == "percent" else val
            discount = min(max(cut, 0.0), gross)
        else:
            if kind == "card":
                h = cust.get("reward_hold") or {}
                if h.get("id") and (_aware(h.get("until")) or _now()) > _now():
                    raise _err(409, "reward_held", "Cette récompense est réservée par un autre paiement en cours.")
            if body.reward_item_id:
                cat = _db.tenant_catalog.find_one({"tenant_id": tid}, {"_id": 0, "items": 1}) or {}
                it = next((i for i in cat.get("items") or [] if i.get("id") == body.reward_item_id), None)
                if not it or not float(it.get("price") or 0) > 0:
                    raise _err(400, "unknown_product", "Produit offert introuvable dans le catalogue.")
                value = round(float(it["price"]), 2)
            elif body.reward_value not in (None, ""):
                value = _num(body.reward_value, "Valeur de la récompense", hi=core.MAX_VISIT_AMOUNT)
            else:
                raise _err(400, "reward_value", "Indiquez ce que vaut la récompense (le produit offert ou son prix) : "
                                                "sinon le Solo encaisserait le montant entier.")
            discount = min(value, gross)
    discount = round(discount, 2)
    net = round(gross - discount, 2)
    if net < 0.01:
        raise _err(400, "nothing_to_pay", "Rien à encaisser : enregistrez la visite sans le terminal.")
    return {"gross": round(gross, 2), "discount": discount, "net": net, "apply": body.apply or None, "apply_kind": kind,
            "apply_title": title, "reward_value": value,
            "customer": {"id": cust["id"], "name": cust.get("name") or "", "barcode_id": cust.get("barcode_id")},
            "reader": {"id": reader["id"], "name": reader.get("name")}, "branch_id": req.branch_id,
            "shop": tenant.get("name") or "FidClic",
            "scan": {"barcode_id": cust.get("barcode_id"), "items": items or None, "apply": body.apply or None,
                     "persons": body.persons, "paper_stamps": body.paper_stamps, "branch_id": req.branch_id}}


def _public(q: Dict[str, Any]) -> Dict[str, Any]:
    return {k: q[k] for k in ("gross", "discount", "net", "apply", "apply_title", "reward_value", "customer", "reader")}


@router.post("/api/owner/pos/pay/quote")
def quote(body: PayIn, token_data: TokenData = Depends(require_role(TILL))):
    _on()
    return _public(_quote(body, token_data))


# ---------------------------------------------------------------------------
# Paying
# ---------------------------------------------------------------------------
def _callback_url(pid: str, secret: str) -> Optional[str]:
    base = (os.environ.get("SUMUP_CALLBACK_BASE") or os.environ.get("PUBLIC_APP_URL") or "").strip().rstrip("/")
    return f"{base}/api/pos/sumup/solo/{pid}?t={secret}" if base.startswith("https://") else None


def _release(p: Dict[str, Any]) -> None:
    if p.get("hold_id"):
        _db.customers.update_one({"id": p["customer_id"], "reward_hold.id": p["hold_id"]}, {"$unset": {"reward_hold": ""}})


def _out(p: Dict[str, Any]) -> Dict[str, Any]:
    st = p.get("status")
    msg = p.get("message") or {
        "sending": "Envoi au terminal…", "waiting": "Le client paie sur le terminal…", "recording": "Paiement reçu, enregistrement…",
        "paid": "Payé sur le terminal.", "cancelled": "Paiement annulé sur le terminal.",
        "expired": "Le terminal n'a jamais répondu : rien n'a été enregistré. Vérifiez dans SumUp.",
    }.get(st, "")
    out = {"id": p["id"], "status": st, "net": p.get("net"), "gross": p.get("gross"), "discount": p.get("discount"),
           "apply_title": p.get("apply_title"), "reader_name": p.get("reader_name"), "message": msg,
           "visit_id": p.get("visit_id"), "created_at": p["created_at"].isoformat() if isinstance(p.get("created_at"), datetime) else None}
    if st == "paid":
        out["result"] = p.get("result") or {}
    return out


@router.post("/api/owner/pos/pay", status_code=201)
def pay(body: PayIn, token_data: TokenData = Depends(require_role(TILL))):
    _on()
    a = _adapter()
    if not a or not a.pay_ready():
        raise _err(409, "not_ready", "Le paiement sur terminal n'est pas encore ouvert.")
    q = _quote(body, token_data)
    want = _num(body.expected_net, "Montant affiché") if body.expected_net not in (None, "") else None
    if want is None or abs(want - q["net"]) > 0.005:
        raise _err(409, "amount_changed", f"Le montant a changé : {_eur(q['net'])} à encaisser. Vérifiez puis renvoyez.",
                   quote=_public(q))
    conn = _conn(token_data.tenant_id)
    now = _now()
    if _db.pos_payments.find_one({"reader_id": q["reader"]["id"], "status": {"$in": list(OPEN)},
                                  "created_at": {"$gte": now - timedelta(seconds=BUSY_S)}}, {"_id": 0, "id": 1}):
        raise _err(409, "reader_busy", "Un paiement attend déjà sur ce terminal : terminez-le ou annulez-le.")
    pid = "pay_" + secrets.token_hex(12)
    secret = secrets.token_urlsafe(32)
    hold_id = None
    if q["apply_kind"] == "card":
        hold_id = "hold_" + pid
        took = _db.customers.update_one(
            {"id": q["customer"]["id"], "tenant_id": token_data.tenant_id,
             "$or": [{"reward_hold": {"$exists": False}}, {"reward_hold": None}, {"reward_hold.until": {"$lte": now}}]},
            {"$set": {"reward_hold": {"id": hold_id, "until": now + HOLD_FOR, "key_id": pid, "key_name": "SumUp Solo", "at": now}}})
        if not getattr(took, "modified_count", 0):
            raise _err(409, "reward_held", "Cette récompense est réservée par un autre paiement en cours.")
    p = {"id": pid, "tenant_id": token_data.tenant_id, "conn_id": conn["id"], "provider": PROVIDER, "merchant_id": conn["merchant_id"],
         "reader_id": q["reader"]["id"], "reader_name": q["reader"]["name"], "branch_id": q["branch_id"],
         "customer_id": q["customer"]["id"], "scan": q["scan"], "gross": q["gross"], "discount": q["discount"], "net": q["net"],
         "apply": q["apply"], "apply_kind": q["apply_kind"], "apply_title": q["apply_title"], "reward_value": q["reward_value"],
         "hold_id": hold_id, "secret_hash": _h(secret), "status": "sending", "attempts": 0,
         "by": {"email": token_data.email, "role": token_data.role}, "created_at": now, "updated_at": now}
    _db.pos_payments.insert_one(dict(p))
    try:
        sent = a.checkout(_P()._token(conn), conn["merchant_id"], q["reader"]["id"], q["net"], "EUR",
                          q["shop"], _callback_url(pid, secret), pid)
    except PosError as e:
        _db.pos_payments.update_one({"id": pid}, {"$set": {"status": "failed", "message": str(e)[:200], "updated_at": _now()}})
        _release(p)
        if e.code in ("unreachable",) or (e.status or 0) >= 500:
            raise _err(502, "unreachable", "SumUp ne répond pas : réessayez, ou encaissez sur le terminal puis enregistrez la visite.")
        if e.code in ("unauthorized", "reconnect"):
            raise _err(409, "reconnect", "SumUp ne nous laisse plus entrer : le propriétaire doit reconnecter SumUp.")
        raise _err(409, e.code, str(e))
    _db.pos_payments.update_one({"id": pid}, {"$set": {"status": "waiting", "checkout_id": sent["checkout_id"],
                                                       "client_transaction_id": sent["client_transaction_id"],
                                                       "sent_at": _now(), "updated_at": _now()}})
    _audit("pos.pay.send", token_data, pid, {"net": q["net"], "reader": q["reader"]["id"], "customer": q["customer"]["id"]})
    return {"payment": _out(_db.pos_payments.find_one({"id": pid}, {"_id": 0}))}


def _mine(pid: str, tid: str) -> Dict[str, Any]:
    p = _db.pos_payments.find_one({"id": pid, "tenant_id": tid}, {"_id": 0})
    if not p:
        raise _err(404, "not_found", "Paiement introuvable.")
    return p


@router.get("/api/owner/pos/pay/{pid}")
def read(pid: str, token_data: TokenData = Depends(require_role(TILL))):
    _on()
    p = _mine(pid, token_data.tenant_id)
    return {"payment": _out(check(p))}


@router.post("/api/owner/pos/pay/{pid}/cancel")
def cancel(pid: str, token_data: TokenData = Depends(require_role(TILL))):
    _on()
    p = _mine(pid, token_data.tenant_id)
    if p.get("status") in ("sending", "waiting"):
        conn = _db.pos_connections.find_one({"id": p["conn_id"]}, {"_id": 0}) or {}
        try:
            _adapter().terminate(_P()._token(conn), p["merchant_id"], p["reader_id"])
        except PosError as e:
            print(f"pos_pay: terminate not sent: {e}")
        _db.pos_payments.update_one({"id": pid}, {"$set": {"cancel_requested_at": _now(), "cancel_by": token_data.email}})
        p = _db.pos_payments.find_one({"id": pid}, {"_id": 0})
    return {"payment": _out(check(p, force=True))}


@router.post("/api/pos/sumup/solo/{pid}")
async def solo_answer(pid: str, request: Request, t: str = ""):
    """SumUp's return_url. Its body only says « something changed »: SumUp is asked what."""
    if not POS.offered(PROVIDER):
        return JSONResponse(status_code=404, content={"detail": "not found"})
    raw = await request.body()
    p = _db.pos_payments.find_one({"id": pid}, {"_id": 0}) if re.fullmatch(r"pay_[0-9a-f]{24}", pid or "") else None
    if not p or not t or not hmac.compare_digest(_h(t), p.get("secret_hash") or ""):
        return JSONResponse(status_code=404, content={"detail": "not found"})
    if len(raw) > MAX_BODY:
        return JSONResponse(status_code=413, content={"detail": "too large"})
    try:
        ev = json.loads(raw or b"{}")
        ct = ((ev.get("payload") or {}).get("client_transaction_id")) if isinstance(ev, dict) else None
        if ct and p.get("client_transaction_id") and ct != p["client_transaction_id"]:
            return {"ok": True}                       # about another payment: nothing to look at here
    except Exception:
        pass
    check(p, force=True)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Asking SumUp, and writing the visit
# ---------------------------------------------------------------------------
def _final(p: Dict[str, Any], status: str, message: Optional[str] = None) -> Dict[str, Any]:
    sets = {"status": status, "updated_at": _now(), "done_at": _now()}
    if message:
        sets["message"] = message[:240]
    _db.pos_payments.update_one({"id": p["id"], "status": {"$in": list(OPEN)}}, {"$set": sets})
    _release(p)
    return _db.pos_payments.find_one({"id": p["id"]}, {"_id": 0}) or p


def check(p: Dict[str, Any], force: bool = False, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or _now()
    st = p.get("status")
    if st == "paid_not_recorded" or (st == "recording" and (_aware(p.get("recording_at")) or now) < now - timedelta(seconds=RECORD_STALE_S)):
        if int(p.get("attempts") or 0) < RECORD_ATTEMPTS and p.get("tx"):
            _record(p, p["tx"])
        return _db.pos_payments.find_one({"id": p["id"]}, {"_id": 0}) or p
    if st not in ("sending", "waiting"):
        return p
    if not force:
        took = _db.pos_payments.update_one(
            {"id": p["id"], "$or": [{"checked_at": {"$exists": False}}, {"checked_at": None},
                                    {"checked_at": {"$lt": now - timedelta(seconds=CHECK_EVERY_S)}}]},
            {"$set": {"checked_at": now}})
        if not getattr(took, "modified_count", 0):
            return p
    else:
        _db.pos_payments.update_one({"id": p["id"]}, {"$set": {"checked_at": now}})
    if not p.get("client_transaction_id"):
        if (_aware(p.get("created_at")) or now) < now - timedelta(minutes=2):
            return _final(p, "failed", "Le terminal n'a pas reçu le paiement : rien n'a été encaissé.")
        return p
    conn = _db.pos_connections.find_one({"id": p["conn_id"]}, {"_id": 0}) or {}
    a = _adapter()
    try:
        token = _P()._token(conn)
        tx = a.transaction(token, p["merchant_id"], p["client_transaction_id"])
        state = None if tx else a.checkout_state(token, p["merchant_id"], p["reader_id"], p.get("checkout_id") or "")
    except PosError as e:
        _db.pos_payments.update_one({"id": p["id"]}, {"$set": {"last_error": str(e)[:160]}})
        return p
    cancelled = bool(p.get("cancel_requested_at"))
    if tx:
        s = tx.get("status")
        if s in ("SUCCESSFUL", "PAID_OUT", "REFUNDED"):
            got = round(float(tx.get("amount") or 0) - float(tx.get("tip") or 0), 2)
            if (tx.get("currency") or "EUR") != "EUR" or abs(got - float(p["net"])) > 0.005 or \
                    (tx.get("merchant_code") and tx["merchant_code"] != p["merchant_id"]):
                return _final(p, "mismatch", f"Le terminal a encaissé {_eur(got)} au lieu de {_eur(p['net'])} : "
                                             "vérifiez dans SumUp. Le passage n'a pas été enregistré.")
            _record(p, {"id": tx["id"], "amount": got, "currency": "EUR", "at": tx.get("at")})
            return _db.pos_payments.find_one({"id": p["id"]}, {"_id": 0}) or p
        if s in ("FAILED", "CANCELLED"):
            return _final(p, "cancelled" if cancelled or s == "CANCELLED" else "failed",
                          None if cancelled or s == "CANCELLED" else "Paiement refusé sur le terminal : rien n'a été encaissé.")
        return p
    if state:
        s = state.get("status")
        if s == "cancelled" or (s == "failed" and cancelled):
            return _final(p, "cancelled")
        if s == "failed":
            why = state.get("reason") or ""
            return _final(p, "failed", "Paiement refusé sur le terminal" + (f" : {why}" if why else "") + ". Rien n'a été encaissé.")
    return p


def _record(p: Dict[str, Any], tx: Dict[str, Any]) -> None:
    """Paid at exactly the amount sent: the visit, once."""
    import server as core
    now = _now()
    took = _db.pos_payments.find_one_and_update(
        {"id": p["id"], "$or": [{"status": {"$in": ["sending", "waiting", "paid_not_recorded"]}},
                                {"status": "recording", "recording_at": {"$lt": now - timedelta(seconds=RECORD_STALE_S)}}]},
        {"$set": {"status": "recording", "recording_at": now, "transaction_id": tx["id"], "tx": tx, "updated_at": now},
         "$inc": {"attempts": 1}}, return_document=True)
    if not took:
        return
    tid = p["tenant_id"]
    ext = f"{PROVIDER}:{tx['id']}"
    try:
        seen = _db.visits.find_one({"tenant_id": tid, "external_id": ext}, {"_id": 0, "id": 1})
        if seen:                                       # written by an earlier attempt that died after the visit
            res, vid = (took.get("result") or {}), seen["id"]
        else:
            by = p.get("by") or {}
            token = TokenData(email=by.get("email"), role=by.get("role") or "staff", tenant_id=tid)
            req = core.ScanRequest(**{**p["scan"], "amount_paid": float(tx["amount"]), "amount_manual": True})
            res = core._scan_visit_impl(req, token, reward_hold_id=p.get("hold_id"), reward_value_eur=p.get("reward_value"))
            vid = res.get("visit_id")
        if vid:
            _db.visits.update_one({"id": vid}, {"$set": {"source": "pos", "pos_provider": PROVIDER, "pos_ticket_id": tx["id"],
                                                         "external_id": ext, "pos_payment_id": p["id"]}})
        key = {"tenant_id": tid, "provider": PROVIDER, "ticket_id": tx["id"]}
        _db.pos_tickets.update_one(key, {"$setOnInsert": {**key, "created_at": now}, "$set": {
            "conn_id": p["conn_id"], "kind": "sale", "amount": float(tx["amount"]), "currency": "EUR", "location_id": p["merchant_id"],
            "provider_customer_id": None, "refund_of": None, "at": _aware(tx.get("at")) or now, "status": "matched",
            "customer_id": p["customer_id"], "visit_id": vid, "branch_id": p.get("branch_id"), "pos_payment_id": p["id"],
            "done_at": now}}, upsert=True)
        _db.pos_connections.update_one({"id": p["conn_id"]}, {"$set": {"last_ticket_at": now}})
        safe = json.loads(json.dumps(res or {}, default=str))
        _db.pos_payments.update_one({"id": p["id"]}, {"$set": {"status": "paid", "visit_id": vid, "result": safe,
                                                               "paid_at": now, "updated_at": now, "done_at": now},
                                                      "$unset": {"message": ""}})
        try:
            from features.merchant_api import emit_customer
            emit_customer("visit.created", tid, p["customer_id"], with_visit=True)
            if safe.get("reward_unlocked") and safe.get("stamps_in_cycle") == safe.get("reward_threshold"):
                emit_customer("reward.unlocked", tid, p["customer_id"])
        except Exception as e:
            print(f"pos_pay: webhook not sent (non-fatal): {e}")
    except Exception as e:
        detail = e.detail if isinstance(e, HTTPException) else str(e)
        detail = detail.get("message") if isinstance(detail, dict) else detail
        _db.pos_payments.update_one({"id": p["id"]}, {"$set": {
            "status": "paid_not_recorded", "updated_at": _now(),
            "message": f"Paiement reçu sur le terminal ({_eur(tx['amount'])}), mais le passage n'a pas pu être "
                       f"enregistré : {str(detail)[:120]}. FidClic réessaie ; sinon ajoutez-le depuis la fiche client."}})


# ---------------------------------------------------------------------------
# The tick
# ---------------------------------------------------------------------------
def run_due(now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or _now()
    out = {"settled": 0, "expired": 0, "retried": 0}
    if _db is None or not POS.offered(PROVIDER):
        return out
    for p in list(_db.pos_payments.find({"status": {"$in": ["sending", "waiting"]}, "created_at": {"$lt": now - GIVE_UP}},
                                        {"_id": 0}).limit(TICK_MAX)):
        _final(p, "expired")
        out["expired"] += 1
    rows = list(_db.pos_payments.find(
        {"status": {"$in": ["sending", "waiting"]}, "created_at": {"$lt": now - timedelta(seconds=TICK_AFTER_S), "$gte": now - GIVE_UP},
         "$or": [{"checked_at": {"$exists": False}}, {"checked_at": None}, {"checked_at": {"$lt": now - timedelta(seconds=60)}}]},
        {"_id": 0}).sort("created_at", 1).limit(TICK_MAX))
    for p in rows:
        try:
            if check(p, force=True, now=now).get("status") in FINAL:
                out["settled"] += 1
        except Exception as e:
            print(f"pos_pay: tick check {p['id']}: {e}")
    for p in list(_db.pos_payments.find({"status": {"$in": ["paid_not_recorded", "recording"]}, "attempts": {"$lt": RECORD_ATTEMPTS}},
                                        {"_id": 0}).limit(50)):
        check(p, now=now)
        out["retried"] += 1
    return out


def _audit(action: str, token: TokenData, target: str, meta: Dict[str, Any]) -> None:
    try:
        import server as core
        core.log_audit(action, actor=token.email, actor_type="user", tenant_id=token.tenant_id, target=target, meta=meta)
    except Exception:
        pass
