"""
Password reset by email — magic link (S3 finale).

Status: 🟢 Core.
Mounts at: /api/auth/forgot-password, /api/auth/reset-password
Storage: password_resets.

WHY ONLY NOW
    A reset email needs a mailer; the mailer arrived with S12 (Brevo). Until
    then the honest fallback was human paths (EC resets employees, support
    resets owners) — those stay, this ADDS the self-serve road.

SECURITY DECISIONS (each one blocks a real attack)
    - No user enumeration: /forgot-password answers the SAME {"ok": true}
      whether the email exists or not. Otherwise an attacker can test which
      emails have accounts.
    - The token is 32 random url-safe bytes; we store only its SHA-256. A DB
      leak therefore leaks nothing usable — same reason we hash passwords.
    - 30-minute expiry, single-use, and all previous tokens of that email are
      invalidated on each new request AND on success.
    - Max 3 requests per email per hour — an attacker cannot flood a victim's
      inbox (and cannot burn our Brevo quota).
    - The new password passes the same S3 policy as everywhere else.
    - Cabinet members' must_change_password flag is cleared — they chose this
      password themselves, which is the whole point of that flag.
"""
from __future__ import annotations

import hashlib
import os
import secrets
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional
from uuid import uuid4

from fastapi import APIRouter, HTTPException

router = APIRouter(tags=["auth-reset"])
_db = None

TOKEN_TTL_MIN = 30
MAX_PER_HOUR = 3


def init(db):
    global _db
    _db = db
    try:
        _db.password_resets.create_index([("token_hash", 1)])
        _db.password_resets.create_index([("email", 1), ("created_at", -1)])
    except Exception:
        pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _audit(*args, **kwargs):
    try:
        from features import audit
        audit.log(*args, **kwargs)
    except Exception:
        pass


def _site_url() -> str:
    return os.getenv("PUBLIC_SITE_URL", "https://app.fidclic.com")


INVITE_TTL_DAYS = 7
MAX_INVITES_PER_HOUR = 5


def issue_invite(email: str) -> Optional[str]:
    """« Créer mon mot de passe » for an owner whose shop the super admin
    created (features/admin_commerces.py): the same single-use, hashed token
    as a reset, valid 7 days (a welcome e-mail is not read within 30 min).
    Returns the link, or None after MAX_INVITES_PER_HOUR in this hour or when
    a newer link was made at the same moment (that one is sent instead).

    Race-proof (load lab 2026-11-30: 20 at once sent 14 e-mails and left 10
    links alive): the hourly count is one atomic $inc, and each link gets a
    number from an atomic counter — a link kills only the OLDER links, so of
    links made together the newest survives, never zero, never two."""
    from pymongo import ReturnDocument
    email = (email or "").strip().lower()
    bucket = f"{email}|{_now():%Y-%m-%dT%H}"
    got = _db.invite_rate.find_one_and_update({"_id": bucket}, {"$inc": {"n": 1}, "$setOnInsert": {"at": _now()}},
                                              upsert=True, return_document=ReturnDocument.AFTER)
    if (got or {}).get("n", 1) > MAX_INVITES_PER_HOUR:
        return None
    seq = _db.invite_seq.find_one_and_update({"_id": "seq"}, {"$inc": {"n": 1}}, upsert=True,
                                             return_document=ReturnDocument.AFTER)["n"]
    token = secrets.token_urlsafe(32)
    rid = str(uuid4())
    _db.password_resets.insert_one({
        "id": rid, "email": email, "kind": "invite", "seq": seq,
        "token_hash": hashlib.sha256(token.encode()).hexdigest(),
        "used": False,
        "expires_at": (_now() + timedelta(days=INVITE_TTL_DAYS)).isoformat(),
        "created_at": _now().isoformat(),
    })
    _db.password_resets.update_many({"email": email, "used": False, "id": {"$ne": rid},
                                     "$or": [{"seq": {"$exists": False}}, {"seq": {"$lt": seq}}]},
                                    {"$set": {"used": True, "voided": True}})
    if _db.password_resets.find_one({"email": email, "used": False, "seq": {"$gt": seq}}, {"_id": 1}):
        _db.password_resets.update_one({"id": rid}, {"$set": {"used": True, "voided": True}})
        return None
    return f"{_site_url()}/creer-mot-de-passe?token={token}"


@router.post("/api/auth/forgot-password")
def forgot_password(body: Dict[str, Any]):
    email = (body.get("email") or "").strip().lower()
    if not email or "@" not in email:
        # even malformed input gets the neutral answer — nothing to learn here
        return {"ok": True}

    user = _db.users.find_one({"email": email})
    if not user:
        return {"ok": True}                      # no enumeration

    hour_ago = (_now() - timedelta(hours=1)).isoformat()
    recent = _db.password_resets.count_documents(
        {"email": email, "created_at": {"$gte": hour_ago}})
    if recent >= MAX_PER_HOUR:
        return {"ok": True}                      # silently absorb the flood

    # newest request wins: kill any previous live token for this email
    _db.password_resets.update_many({"email": email, "used": False},
                                    {"$set": {"used": True, "voided": True}})

    token = secrets.token_urlsafe(32)
    _db.password_resets.insert_one({
        "id": str(uuid4()), "email": email,
        "token_hash": hashlib.sha256(token.encode()).hexdigest(),
        "used": False,
        "expires_at": (_now() + timedelta(minutes=TOKEN_TTL_MIN)).isoformat(),
        "created_at": _now().isoformat(),
    })

    link = f"{_site_url()}/reinitialiser?token={token}"
    from services import mailer
    mailer.send(
        to=email,
        subject="Réinitialisation de votre mot de passe FidClic",
        html=f"""
        <div style="font-family:Arial,sans-serif;max-width:520px;margin:auto;color:#1C1917">
          <p>Bonjour,</p>
          <p>Une réinitialisation de mot de passe a été demandée pour ce compte.
          Ce lien est valable <strong>{TOKEN_TTL_MIN} minutes</strong> et ne peut servir qu'une fois :</p>
          <p style="text-align:center;margin:24px 0">
            <a href="{link}" style="background:#B85C38;color:#fff;padding:12px 22px;
               border-radius:24px;text-decoration:none;font-weight:bold">
               Choisir un nouveau mot de passe</a>
          </p>
          <p style="font-size:12px;color:#57534E">Si vous n'êtes pas à l'origine de
          cette demande, ignorez cet email — votre mot de passe reste inchangé.</p>
        </div>""",
    )
    _audit("auth.reset_requested", actor=None, object_kind="user", object_id=email)
    return {"ok": True}


@router.post("/api/auth/reset-password")
def reset_password(body: Dict[str, Any]):
    token = (body.get("token") or "").strip()
    new = body.get("new_password") or ""
    if not token:
        raise HTTPException(422, "Lien invalide.")

    row = _db.password_resets.find_one(
        {"token_hash": hashlib.sha256(token.encode()).hexdigest()})
    if not row or row.get("used"):
        raise HTTPException(410, "Ce lien a déjà été utilisé ou n'est plus valide — redemandez-en un.")
    if row["expires_at"] < _now().isoformat():
        raise HTTPException(410, "Ce lien a expiré — redemandez-en un." if row.get("kind") == "invite"
                            else "Ce lien a expiré (30 min) — redemandez-en un.")

    from services import password_policy
    password_policy.assert_valid(new)

    from auth import hash_password
    # invite_pending: the super admin's « Renvoyer le lien » is for owners
    # who never chose a password — now this one has.
    _db.users.update_one({"email": row["email"]},
                         {"$set": {"hashed_password": hash_password(new)}, "$unset": {"invite_pending": ""}})
    _db.password_resets.update_many({"email": row["email"]},
                                    {"$set": {"used": True}})
    # they chose this password themselves — the forced-change flag is satisfied
    _db.cabinet_memberships.update_many({"user_email": row["email"]},
                                        {"$set": {"must_change_password": False}})
    # A new password ends every open session (a thief's included), and lifts
    # a block of too many wrong passwords (audit 2026-12-21).
    try:
        from features.security_page import revoke
        revoke({"email": row["email"]})
    except Exception as exc:            # noqa: BLE001
        print(f"reset: sessions not ended ({exc})")
    try:
        from features import login_guard
        login_guard.cleared(row["email"])
    except Exception:
        pass
    _audit("auth.reset_completed", actor=None, object_kind="user",
           object_id=row["email"])
    return {"ok": True}
