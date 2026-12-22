import os
import bcrypt
import jwt
from typing import Optional
from datetime import datetime, timedelta, timezone
from fastapi import Request, HTTPException, Depends
from models import TokenData

# ─────────────────────────────────────────────────────────────────────
# JWT signing key.
#
# This used to be a hardcoded constant — in a PUBLIC GitHub repo. HS256 is
# symmetric, so that constant is all anyone needs to mint a valid token for
# any email and any role, including super_admin: full admin console, every
# tenant, every customer record, no password required.
#
# It now reads JWT_SECRET from the environment. The old constant remains
# ONLY as a fallback so that a deploy without the env var doesn't lock
# every existing user out mid-session — but it is a hole, not a default.
#
# TO CLOSE IT: set JWT_SECRET in Vercel (e.g. `openssl rand -hex 32`) and
# redeploy. Every current session is invalidated by the change, so users
# log in once more. That is the entire cost.
# ─────────────────────────────────────────────────────────────────────
# Security incident 2026-10-27 (the repo was public): on Vercel the old
# constant is never used — without JWT_SECRET no token is issued or read
# (503), so a missing variable is an outage everyone sees, not a hole nobody
# does. Locally (tests, dev) it still stands in.
_LEGACY_INSECURE_SECRET = "a3f8b2c1d4e5f67890abcdef12345678abcdef9087654321fedcba0987654321"


def _secret() -> str:
    """The signing key, read each time (a deploy sets it; tests change it)."""
    s = os.environ.get("JWT_SECRET", "").strip()
    if s and s != _LEGACY_INSECURE_SECRET:
        return s
    if os.environ.get("VERCEL"):
        raise HTTPException(status_code=503, detail="Configuration de sécurité incomplète (JWT_SECRET). Contactez FidClic.")
    return s or _LEGACY_INSECURE_SECRET


SECRET_KEY = os.environ.get("JWT_SECRET", "").strip() or _LEGACY_INSECURE_SECRET   # (read _secret() instead)
if SECRET_KEY == _LEGACY_INSECURE_SECRET and not os.environ.get("VERCEL"):
    print("JWT_SECRET is not set: local key in use (never on Vercel).")
ALGORITHM = "HS256"
# A session lasts a month, and every time the app is opened it starts again
# (server.get_me re-issues the token). Someone who uses FidClic is never asked
# to sign in; someone who disappears for a month is. The clock was 24 h, so a
# merchant logged in every single morning — and a till could not be left to
# scan on its own at all (user, 2026-10-14).
#
# What actually ends a session is not this clock: every request checks the
# token's `sid` against user_sessions, so « Déconnecter » on Paramètres ›
# Sécurité kills a device at once, and changing the password kills the others.
ACCESS_TOKEN_EXPIRE_MINUTES = 30 * 24 * 60

def hash_password(password: str) -> str:
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password.encode('utf-8'), salt).decode('utf-8')

def verify_password(plain_password: str, hashed_password: str) -> bool:
    # a password published in the repository never works on Vercel, whatever
    # the account (services/published_passwords, incident 2026-10-27)
    from services import published_passwords as _PP
    if _PP.blocked(plain_password):
        return False
    return bcrypt.checkpw(plain_password.encode('utf-8'), hashed_password.encode('utf-8'))

def create_access_token(data: dict, expires_delta: timedelta = None) -> str:
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, _secret(), algorithm=ALGORITHM)
    return encoded_jwt

_session_check = None
_tenant_check = None
_act_hook = None          # (admin_email, tenant_id, method, path) — set by server.py
SUSPENDABLE = {"business_owner", "administrateur", "manager", "staff", "membre"}
READ_METHODS = {"GET", "HEAD", "OPTIONS"}


def set_session_check(fn):
    global _session_check
    _session_check = fn


def set_act_hook(fn):
    global _act_hook
    _act_hook = fn


_terms_check = None       # email → True while the owner must accept the CGU — set by features/onboarding.py
# before the CGU: the account itself (sign in / out, /me, password) and the
# CGU screen's own two calls — nothing that reads or changes the business
TERMS_OPEN = ("/api/auth/",)
TERMS_OPEN_EXACT = ("/api/onboarding/status", "/api/onboarding/accept-terms")
TERMS_REQUIRED = "Acceptez d'abord les Conditions Générales, la Politique de Confidentialité et le DPA de FidClic."


def set_terms_check(fn):
    global _terms_check
    _terms_check = fn


def set_tenant_check(fn):
    """features/admin_commerces.py: is this business suspended?"""
    global _tenant_check
    _tenant_check = fn


def _view_token(request: Request) -> Optional[str]:
    """« Accéder au compte » runs in its own tab with the account's token (full
    access or read-only) in the Authorization header, while the super admin's
    own cookie still rides along: that header must win, or the tab would act
    as the super admin."""
    h = request.headers.get("authorization") or request.headers.get("Authorization") or ""
    if not h.startswith("Bearer "):
        return None
    try:
        p = jwt.decode(h[7:], _secret(), algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError:
        # An « Accéder au compte » token past its time must NOT fall back to the
        # super admin's own cookie: every page then answered « Not enough
        # permissions » under a banner still saying « accès complet » (user,
        # 2026-10-09). Said plainly; the tab renews it (lib/api.js).
        try:
            p = jwt.decode(h[7:], _secret(), algorithms=[ALGORITHM], options={"verify_exp": False})
        except jwt.PyJWTError:
            return None
        if p.get("view_only") or p.get("act_by"):
            raise HTTPException(status_code=401, detail={
                "code": "VIEW_EXPIRED", "tenant_id": p.get("tenant_id"),
                "message": "L'accès à ce compte a expiré. Rouvrez-le depuis le Super Admin.",
            })
        return None
    except jwt.PyJWTError:
        return None
    return h[7:] if (p.get("view_only") or p.get("act_by")) else None


async def get_current_user_data(request: Request) -> TokenData:
    # Try cookie first (browser-based auth), then Authorization: Bearer header
    # (mobile / API clients). This makes the auth path more forgiving when
    # the browser refuses to send the cookie on a JSON POST.
    token = _view_token(request) or request.cookies.get("access_token")
    if not token:
        auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header[7:]
    if not token:
        # Verbose diagnostic so the staff workspace can show us EXACTLY what's
        # missing on a failed scan. Lists which cookies / headers came through.
        cookie_keys = list(request.cookies.keys())
        has_auth_hdr = bool(request.headers.get("authorization") or request.headers.get("Authorization"))
        raise HTTPException(
            status_code=401,
            detail=(
                "Not authenticated — no access_token cookie or Authorization header. "
                f"cookies_received={cookie_keys} · auth_header_present={has_auth_hdr} · "
                f"path={request.url.path}"
            ),
        )
    try:
        if token.startswith("Bearer "):
            token = token[7:]
        payload = jwt.decode(token, _secret(), algorithms=[ALGORITHM])
        email: str = payload.get("sub")
        role: str = payload.get("role")
        tenant_id: str = payload.get("tenant_id")
        sid = payload.get("sid")
        if email is None:
            raise HTTPException(status_code=401, detail="Invalid auth credentials (no sub claim)")
        if payload.get("purpose"):
            # A 2FA challenge is not a login.
            raise HTTPException(status_code=401, detail="Invalid auth credentials")
        # « Déconnecter » on Paramètres › Sécurité ends a device at once.
        if _session_check is not None and not _session_check(email, sid):
            raise HTTPException(status_code=401, detail="Session terminée. Reconnectez-vous.")
        # « Accéder au compte »: `act_by` = a super admin working in the
        # account with full access (user, 2026-10-05: « 100% access »);
        # `view_only` = a team member who may only look.
        view_by = payload.get("view_by") if (payload.get("view_only") or payload.get("act_by")) else None
        if payload.get("view_only") and request.method not in READ_METHODS:
            raise HTTPException(status_code=403, detail="Mode lecture seule : aucune modification possible depuis cette vue.")
        if payload.get("act_by") and request.method not in READ_METHODS and _act_hook is not None:
            try:            # every change made from the account is traced to the admin
                _act_hook(payload["act_by"], tenant_id, request.method, request.url.path)
            except Exception:
                pass
        closed = (not view_by and role in SUSPENDABLE and tenant_id and _tenant_check is not None and _tenant_check(tenant_id))
        if closed:
            # Suspendu or résilié: the check says which (admin_commerces.is_suspended).
            raise HTTPException(status_code=403, detail=closed if isinstance(closed, str) else "Ce compte est suspendu. Contactez FidClic.")
        # A shop the super admin created: its owner uses nothing before the
        # CGU / DPA are accepted (users.must_accept_terms) — the browser's
        # screen alone could be skipped by calling the API. Not for the super
        # admin's « Accéder au compte » nor the shop's team accounts.
        if (not view_by and role == "business_owner" and _terms_check is not None
                and not request.url.path.startswith(TERMS_OPEN) and request.url.path not in TERMS_OPEN_EXACT
                and _terms_check(email, bool(payload.get("terms")))):
            raise HTTPException(status_code=403, detail=TERMS_REQUIRED)
        return TokenData(email=email, role=role, tenant_id=tenant_id, sid=sid, view_by=view_by,
                         view_only=bool(payload.get("view_only")))
    except jwt.PyJWTError as e:
        raise HTTPException(status_code=401, detail=f"Invalid or expired token: {str(e)[:80]}")

# ─────────────────────────────────────────────────────────────────────
# Team accounts — administrateur, manager, staff — belong to a responsable
# who can switch them off, and each one only sees the establishments it was
# given. Both are read live on every call (features/team_access.py registers
# the lookup), so switching an account off or moving it to another shop takes
# effect at once, not when its 24-hour token runs out.
#
# "partial" scope = an account that covers only some of the shop's
# establishments. Until every data page filters by establishment, such an
# account is kept out of the data endpoints (SCOPE_PENDING) rather than
# shown the whole franchise. Endpoints that are safe for it opt in with
# partial_ok=True (the team page); endpoints open to staff (scan, the
# catalogue picker) act on one shop by nature and stay open.
# ─────────────────────────────────────────────────────────────────────
TEAM_ROLES = {"administrateur", "manager", "staff", "membre"}
_team_status = None
# Rôles et permissions par page (features/role_perms): True / False / None (no say)
_perm_check = None


def set_team_status_lookup(fn):
    global _team_status
    _team_status = fn


def set_perm_check(fn):
    global _perm_check
    _perm_check = fn


def require_role(roles: list[str], partial_ok: bool = False):
    async def role_checker(request: Request = None, token_data: TokenData = Depends(get_current_user_data)):
        status = None
        if token_data.role in TEAM_ROLES and _team_status is not None:
            status = _team_status(token_data.email) or {}
            # A role lowered, or a move to another shop, since this token was
            # made: the old token's rights end now (audit 2026-12-21).
            if status and not getattr(token_data, "view_by", None) and (
                    ("role" in status and status.get("role") != token_data.role)
                    or ("tenant_id" in status and (status.get("tenant_id") or None) != (token_data.tenant_id or None))):
                raise HTTPException(status_code=401, detail="Votre accès a changé. Reconnectez-vous.")
        verdict = None
        if token_data.role in TEAM_ROLES and _perm_check is not None and request is not None:
            verdict = _perm_check(token_data, request, roles)
        if verdict is False:
            from features.role_perms import denied_message
            # a plain sentence: every page shows `detail` as it is
            raise HTTPException(status_code=403, detail=denied_message(
                getattr(request.state, "perm_denied", None), request.method))
        if verdict is None and token_data.role not in roles:
            raise HTTPException(status_code=403, detail="Not enough permissions")
        if status is not None:
            if not status or status.get("active") is False:
                raise HTTPException(status_code=401, detail="Ce compte a été désactivé.")
            if (not partial_ok and "staff" not in roles
                    and status.get("scope") == "partial"):
                raise HTTPException(status_code=403, detail={
                    "code": "SCOPE_PENDING",
                    "message": "L'accès aux données de vos établissements arrive bientôt.",
                })
        return token_data
    return role_checker

def check_plan_feature(tenant_plan: str, feature_key: str):
    from models import PLAN_FEATURES
    features = PLAN_FEATURES.get(tenant_plan, {})
    if feature_key in ["csv_export", "geo_proximity"]:
        if not features.get(feature_key, False):
            raise HTTPException(status_code=403, detail="PLAN_FEATURE_DISABLED")
