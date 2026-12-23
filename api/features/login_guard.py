"""
Two limits against guessing and flooding (audit 2026-12-21, user 2026-12-22):

  • a shop's login — owner, administrateur, manager, employé, custom role:
    5 wrong passwords or 2FA codes within an hour → the account is blocked for
    one hour. An e-mail no account uses is counted the same way, so the answer
    never tells which e-mails exist. A good password before the fifth starts
    the count again; a new password chosen from the e-mailed link lifts the
    block. FidClic's own team keeps its own rule (features/platform_security).

  • the public signup: 100 new cards per hour per internet address and shop.
    A shop's wifi carries many real customers, so the number is generous; a
    script making fake cards stops there.

Collections: `login_guard` (one row per e-mail), `signup_guard` (one row per
shop, address and hour). Both carry `expires_at` for a TTL index.

Not a router: server.login / login_2fa / join_program and auth_reset call it.
"""
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import HTTPException

MAX_FAILED = 5
LOCK_MINUTES = 60
WINDOW_MINUTES = 60
SIGNUPS_PER_HOUR = 100

_db = None


def init(db) -> None:
    global _db
    _db = db
    try:
        db.login_guard.create_index("email", unique=True)
        db.login_guard.create_index("expires_at", expireAfterSeconds=0)
        db.signup_guard.create_index([("tenant_id", 1), ("ip", 1), ("hour", 1)], unique=True)
        db.signup_guard.create_index("expires_at", expireAfterSeconds=0)
    except Exception as exc:            # noqa: BLE001 — a missing index never stops a login
        print(f"login_guard: indexes not made ({exc})")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return None


def key(email: Any) -> str:
    return str(email or "").strip().lower()


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------
def locked_minutes(email: Any) -> int:
    """Minutes left on this e-mail's block (0 = not blocked)."""
    k = key(email)
    if not k or _db is None:
        return 0
    g = _db.login_guard.find_one({"email": k}, {"_id": 0, "locked_until": 1}) or {}
    until = _aware(g.get("locked_until"))
    if not until or until <= _now():
        return 0
    import math
    return max(1, math.ceil((until - _now()).total_seconds() / 60))


def _refuse(minutes: int) -> HTTPException:
    return HTTPException(status_code=429, detail=(
        f"Trop de tentatives : compte bloqué encore {minutes} min. "
        "Réessayez plus tard ou choisissez un nouveau mot de passe avec « Mot de passe oublié »."))


def before(email: Any) -> None:
    """Refuse at once while the e-mail is blocked — before any password is read."""
    m = locked_minutes(email)
    if m:
        raise _refuse(m)


def failed(email: Any) -> None:
    """One more wrong password or code. Raises the 429 when it is the fifth."""
    k = key(email)
    if not k or _db is None:
        return
    now = _now()
    g = _db.login_guard.find_one({"email": k}, {"_id": 0}) or {}
    first = _aware(g.get("first_at"))
    if not first or now - first > timedelta(minutes=WINDOW_MINUTES):
        # a fresh hour: the old wrong tries no longer count
        try:
            _db.login_guard.update_one({"email": k}, {"$set": {"n": 1, "first_at": now,
                                                              "expires_at": now + timedelta(hours=2)},
                                                     "$unset": {"locked_until": ""}}, upsert=True)
        except Exception:               # noqa: BLE001 — two wrong tries at the same instant: count this one
            _db.login_guard.update_one({"email": k}, {"$inc": {"n": 1}})
        n = 1
    else:
        from pymongo import ReturnDocument
        row = _db.login_guard.find_one_and_update({"email": k}, {"$inc": {"n": 1}},
                                                  return_document=ReturnDocument.AFTER) or {}
        n = int(row.get("n") or 0)
    if n >= MAX_FAILED:
        until = now + timedelta(minutes=LOCK_MINUTES)
        _db.login_guard.update_one({"email": k}, {"$set": {"locked_until": until,
                                                          "expires_at": until + timedelta(hours=1)}})
        raise _refuse(LOCK_MINUTES)


def cleared(email: Any) -> None:
    """A good login, or a new password from the e-mailed link."""
    k = key(email)
    if k and _db is not None:
        _db.login_guard.delete_one({"email": k})


# ---------------------------------------------------------------------------
# Signup
# ---------------------------------------------------------------------------
def _hour() -> int:
    return int(_now().timestamp() // 3600)


def signup_cap() -> int:
    """SIGNUPS_PER_HOUR, unless a LOCAL server raises it with SIGNUP_LIMIT_PER_HOUR
    (the e2e run signs up hundreds of test cards from 127.0.0.1). Never on Vercel."""
    if os.environ.get("VERCEL"):
        return SIGNUPS_PER_HOUR
    try:
        n = int(os.environ.get("SIGNUP_LIMIT_PER_HOUR") or 0)
    except ValueError:
        n = 0
    return n if n > 0 else SIGNUPS_PER_HOUR


def signup_allowed(tenant_id: str, ip: str) -> bool:
    if not ip or not tenant_id or _db is None:
        return True
    row = _db.signup_guard.find_one({"tenant_id": tenant_id, "ip": ip, "hour": _hour()}, {"_id": 0, "n": 1}) or {}
    return int(row.get("n") or 0) < signup_cap()


def check_signup(tenant_id: str, ip: str) -> None:
    if not signup_allowed(tenant_id, ip):
        raise HTTPException(status_code=429, detail=(
            "Trop d'inscriptions depuis cette connexion. Réessayez dans une heure, "
            "ou demandez au commerce de vous inscrire."))


def count_signup(tenant_id: str, ip: str) -> None:
    if not ip or not tenant_id or _db is None:
        return
    try:
        _db.signup_guard.update_one({"tenant_id": tenant_id, "ip": ip, "hour": _hour()},
                                    {"$inc": {"n": 1}, "$setOnInsert": {"expires_at": _now() + timedelta(hours=2)}},
                                    upsert=True)
    except Exception as exc:            # noqa: BLE001 — the card is made; counting never undoes it
        print(f"signup_guard: not counted ({exc})")
