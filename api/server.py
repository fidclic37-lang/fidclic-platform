# The start-up measures itself: a request that answered in 15 ms was seen to
# take 9,6 s in production because the function was asleep, and `app`/`db` —
# both measured inside the handler — can never show that (services/server_timing).
import time as _boot_time
_BOOT_T0 = _boot_time.perf_counter()

# A preview never touches the live shops: the live database and keys leave the
# environment before anything reads them (services/preview_guard, 2026-12-21).
from services import preview_guard as _preview_guard  # noqa: E402
_preview_guard.apply()

from datetime import datetime, timezone, timedelta
import uuid
import contextvars
import random
import re
import json
from typing import List, Optional, Dict, Any, Union
from fastapi import FastAPI, Depends, HTTPException, Request, Response, status, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, PrivateAttr

from models import (
    UserInDB, UserCreate, Tenant, Customer, Visit, CardTemplate, Campaign, PaymentTransaction, AIQueryRequest,
    ACTIVE_WINDOW_DAYS, PLAN_FEATURES, PLAN_LABELS, PLAN_PRICES, PLAN_TRIAL_DAYS,
    TRIAL_REMINDER_DAYS_BEFORE, TierDesign,
    CardPromotion, CardDetails, CardTypedNotification,
    Review,
)

# Canonical plan list. Anything else in the DB (legacy "basic", "chain")
# gets remapped to "silver" via _canonical_plan() below.
CANONICAL_PLANS = ("silver", "gold", "vip", "franchise")
_LEGACY_PLAN_MAP = {"basic": "silver", "chain": "vip"}

def _canonical_plan(plan: str) -> str:
    """Map any legacy plan name to one of the canonical plans. A plan the super
    admin created (Plan Limits › « Ajouter un plan ») is kept as it is."""
    if not plan:
        return "silver"
    if plan in CANONICAL_PLANS:
        return plan
    if plan in _LEGACY_PLAN_MAP:
        return _LEGACY_PLAN_MAP[plan]
    return plan if plan in custom_plans() else "silver"


# Plans created by the super admin live in db.plan_catalog. Every serverless
# instance re-reads them every 30 s, so a new plan reaches all of them quickly.
_CUSTOM_PLANS: Dict[str, Any] = {"at": 0.0, "rows": {}}


def custom_plans(refresh: bool = False) -> Dict[str, Dict[str, Any]]:
    import time as _t
    if refresh or _t.time() - _CUSTOM_PLANS["at"] > 30:
        rows = {}
        try:
            _db_ = globals().get("db")
            if _db_ is not None:
                rows = {d["key"]: d for d in _db_.plan_catalog.find({}, {"_id": 0})}
        except Exception:
            rows = _CUSTOM_PLANS["rows"]
        _CUSTOM_PLANS.update(at=_t.time(), rows=rows)
    return _CUSTOM_PLANS["rows"]


def plan_label(plan: str) -> str:
    plan = _canonical_plan(plan)
    c = custom_plans().get(plan)
    if c:
        return c.get("label") or plan
    return PLAN_LABELS.get(plan, plan.title())
from services import card_owner as _card_owner   # whose phone a card is on (QR scans)
from auth import (
    hash_password, verify_password, create_access_token, get_current_user_data,
    require_role, check_plan_feature, TokenData, ACCESS_TOKEN_EXPIRE_MINUTES
)
from features.platform_access import require_admin   # Sécurité › Rôles & Permissions
import auth   # _card_customer reads a shop login without raising
import jwt

import os
import pymongo
import hashlib
import base64
from io import BytesIO

# Setup FastAPI App
app = FastAPI(
    title="FidClic API",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)

# Setup CORS — FidClic's own sites only (audit 2026-12-21: « * » with
# credentials let any site make logged-in calls and read the answers). The app
# calls /api from its own origin, so CORS is only for the FidClic sites; a
# local server also answers localhost (Vite, tests).
def _cors_origins() -> list:
    out = ["https://app.fidclic.com", "https://fidclic.com", "https://www.fidclic.com"]
    pub = (os.environ.get("PUBLIC_APP_URL") or "").strip().rstrip("/")
    if pub.startswith("https://") and pub not in out:
        out.append(pub)
    return out


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_origin_regex=None if os.environ.get("VERCEL") else r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class _SecurityHeaders:
    """nosniff, SAMEORIGIN, HSTS and a CSP on every API answer, without
    replacing one an answer sets itself (services/security_headers). Plain
    ASGI: no extra task per request, unlike @app.middleware."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        from services import security_headers as _SH

        async def send_with(message):
            if message.get("type") == "http.response.start":
                raw = list(message.get("headers") or [])
                have = {k.decode("latin-1").lower() for k, _ in raw}
                for k, v in {**_SH.SAFE, "Content-Security-Policy": _SH.API_CSP}.items():
                    if k.lower() not in have:
                        raw.append((k.lower().encode("latin-1"), v.encode("latin-1")))
                message = {**message, "headers": raw}
            await send(message)
        return await self.app(scope, receive, send_with)


app.add_middleware(_SecurityHeaders)

# Database Initialization — synchronous pymongo for Vercel serverless reliability
MONGODB_URI = os.environ.get("MONGODB_URI", "")
# Server-Timing on every /api answer: whole time, MongoDB time and calls
# (services/server_timing — the listener must exist before the client).
from services import server_timing as _ST  # noqa: E402
_ST.install_listener()

# Small pool per Vercel instance (outage 2026-11-03: Atlas M0 at 502/500
# connections, the primary refused new ones and every login failed).
# pymongo's default is 100 connections per client and idle ones are never
# closed, so five or six warm instances filled the free cluster on their own.
MONGO_CLIENT_OPTIONS = dict(
    serverSelectionTimeoutMS=5000,
    maxPoolSize=3,            # per instance (2026-11-12: a Wallet push storm scaled
                              # Vercel past 50 instances × 10 = M0's 500 connections;
                              # one Python worker rarely holds 3 queries at once, so
                              # 3 is room enough and ~166 instances fit before 500)
    minPoolSize=0,
    maxIdleTimeMS=30_000,     # idle sockets are handed back to Atlas
    waitQueueTimeoutMS=10_000,  # a full pool fails fast instead of hanging
    connectTimeoutMS=5000,
    appname="fidclic-api",
    tz_aware=True,
)


from services import mongo_pool as _mongo_pool  # noqa: E402
_mongo_pool.install()
from services import boot_marker as _boot_marker  # noqa: E402


def make_client(uri):
    """The one MongoClient of this process, always with MONGO_CLIENT_OPTIONS."""
    if uri:
        return pymongo.MongoClient(uri, **MONGO_CLIENT_OPTIONS)
    return pymongo.MongoClient(**MONGO_CLIENT_OPTIONS)


client = make_client(MONGODB_URI)
db = client.fidelitour_db


# A database that cannot be reached is an outage, not a bug: every route
# answers 503 with a sentence people can read (the login page used to turn
# the 500 into « Email ou mot de passe incorrect »). ConnectionFailure covers
# ServerSelectionTimeoutError, AutoReconnect, NetworkTimeout and
# WaitQueueTimeoutError; a query error (OperationFailure) stays a 500.
from pymongo import errors as _mongo_errors  # noqa: E402
from fastapi.responses import JSONResponse as _JSONResponse  # noqa: E402

DB_UNAVAILABLE_DETAIL = "Service momentanément indisponible, réessayez dans quelques minutes."


@app.exception_handler(_mongo_errors.ConnectionFailure)
async def _database_unavailable(request: Request, exc: Exception):
    import logging
    logging.getLogger("fidclic.db").warning("database unreachable on %s: %s", request.url.path, type(exc).__name__)
    return _JSONResponse(status_code=503, content={"detail": DB_UNAVAILABLE_DETAIL, "code": "db_unavailable"},
                         headers={"Retry-After": "30"})

# The same document is not fetched twice in one request (services/doc_cache,
# 2026-10-14): a scan read the tenant six times and the card template five.
# Installed BEFORE store_cards, so the store-aware proxy sits outside it and the
# memo only ever sees a filter that already names its establishment.
from services import doc_cache as _DC  # noqa: E402
_DC.install(db)
app.add_middleware(_DC.Middleware)

# One card per establishment (multi-store, 2026-10-12): db.card_templates reads
# and writes the card of the establishment in context — the menu's one on the
# dashboard, the client's home store for their card, pass, scan and messages.
from features import store_cards as _SC  # noqa: E402
_SC.init(db)
# When the new measuring rules started (services/measure_window, 2026-12-09):
# written once by the first start, so yesterday's figures never move.
from services import measure_window as _MWIN  # noqa: E402
_MWIN.init(db)
app.add_middleware(_SC.StoreMiddleware)
# The AI meter's request context (features/ai_meter, 2026-11-01): which shop
# and user a model call bills, read from the token only if a model is called.
from features import ai_meter as _AM  # noqa: E402
app.add_middleware(_AM.Middleware)
# Pictures out of the documents every page reads (services/media, 2026-10-13):
# the card, campaigns and notifications keep a « /api/media/<id> » link.
from services import media as _MEDIA  # noqa: E402
_MEDIA.install(db)
app.add_middleware(_ST.TimingMiddleware)
# 1e309, NaN, Infinity in a JSON body: a 422 before any route, and a
# validation error that can always be written (services/finite_json, #454).
from services import finite_json as _FJ  # noqa: E402
_FJ.install(app)

# ─────────────────────────────────────────────────────────────────────
# RGPD / GDPR — Audit trail (Sprint 1)
# Every privacy-sensitive action gets one immutable row in db.audit_logs:
# logins, plan changes, data exports, erasure requests, card deletions,
# SMS re-enablement blasts. This is the "accountability" pillar of GDPR
# (Art. 5.2) — when CNIL asks "who accessed this customer's data and
# when", this collection IS the answer.
#
# NEVER raises: audit logging must not break the endpoint it observes.
# ─────────────────────────────────────────────────────────────────────
CURRENT_PRIVACY_POLICY_VERSION = "2026-07-21"

def _client_ip(request) -> str:
    """Best-effort client IP behind Vercel's proxy chain."""
    try:
        if request is None:
            return ""
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()
        return request.client.host if request.client else ""
    except Exception:
        return ""

# Super admin › Sécurité › Journal d'activité: every change made by FidClic's
# team is journaled. Endpoints that write their own audit row say so through
# this per-request box; the others get an automatic row (method, path,
# status) from the middleware below.
_REQ_AUDIT: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("req_audit", default=None)


def log_audit(action: str, actor: str = "", actor_type: str = "system",
              tenant_id: str = None, target: str = None,
              request=None, meta: dict = None):
    """Insert one audit row. Silently swallows every failure.

    action     — machine key, e.g. 'auth.login', 'gdpr.export',
                 'gdpr.forget_me', 'admin.plan_update', 'card.delete',
                 'sms.re_enablement'
    actor      — email (owner/admin) or barcode_id (customer)
    actor_type — 'user' | 'customer' | 'system'
    target     — the object acted on (customer id, plan name, …)
    """
    box = _REQ_AUDIT.get()
    if box is not None and actor_type == "user":
        box["done"] = True            # the automatic journal entry is not needed for this request
    try:
        db.audit_logs.insert_one({
            "id": str(uuid.uuid4()),
            "ts": datetime.now(timezone.utc),
            "action": action,
            "actor": actor or "",
            "actor_type": actor_type,
            "tenant_id": tenant_id,
            "target": target,
            "ip": _client_ip(request),
            "meta": meta or {},
        })
    except Exception:
        pass

# Email channel REMOVED — kept as empty constants so any leftover reference
# compiles. send_email_to_customer() is now a no-op shim. See line ~237.
SENDGRID_API_KEY = ""
SENDGRID_FROM_EMAIL = "noreply@fidelitour.com"

# LLM provider chain. Pluggable — first key found in chain order wins.
# Order matters: PRIMARY tried first, fallbacks only fire if the primary
# is missing a key, returns nothing, or errors out.
#
# Provider order (top = tried first):
#   NVIDIA_API_KEY     → NVIDIA NIM (build.nvidia.com) — 1000 free credits/mo
#                        OpenAI-compatible. Catalog: Llama 3.1/3.3, Mixtral,
#                        Mistral, DeepSeek-R1, Nemotron, Qwen, vision models.
#   GROQ_API_KEY       → Llama 3 / Llama 3.1 / Mixtral via Groq (extremely
#                        fast, generous free tier)
#   OPENROUTER_API_KEY → many free models (Llama 3, Hermes, etc.) under one key
#   GEMINI_API_KEY     → Google Gemini Flash (1500 req/day free, no card)
# If none are set, the endpoint serves a deterministic heuristic so testing works.
# Anthropic sits FIRST in the chain whenever its key is present. The free
# tiers below are fine for smoke-testing that a feature is wired up, but they
# cannot tell you whether the *output* is good enough to ship — a Llama-3.2-3b
# fallback writing a merchant's campaign copy is not the product. When you are
# judging quality, you want the model you would actually ship on.
#
#   ANTHROPIC_API_KEY     from console.anthropic.com
#   ANTHROPIC_MODEL       default claude-sonnet-5-5
#   ANTHROPIC_VISION_MODEL  defaults to ANTHROPIC_MODEL (all Claude models see)
#
# Cost, Aug 2026: sonnet-5 $2/$10 per Mtok (intro pricing to 31 Aug 2026,
# then $3/$15), haiku-4-5 $1/$5, opus-5 $5/$25. Prompts here are a few hundred
# tokens, so $5 of credit is thousands of calls on Sonnet. Set
# ANTHROPIC_MODEL=claude-haiku-4-5 for bulk/cheap paths.
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
ANTHROPIC_VISION_MODEL = os.environ.get("ANTHROPIC_VISION_MODEL", "") or ANTHROPIC_MODEL
from services.llm import anthropic_extras as _llm_extras   # effort « low » where the model has it
ANTHROPIC_VERSION = "2023-06-01"

NVIDIA_API_KEY = os.environ.get("NVIDIA_API_KEY", "")
# Sensible default: Llama 3.3 70B Instruct via NVIDIA's hosted NIM. Owner can
# swap to nemotron, mixtral, deepseek, etc. by setting NVIDIA_MODEL.
NVIDIA_MODEL = os.environ.get("NVIDIA_MODEL", "meta/llama-3.3-70b-instruct")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
GROQ_MODEL = os.environ.get("GROQ_MODEL", "llama-3.1-8b-instant")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "meta-llama/llama-3.2-3b-instruct:free")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-1.5-flash")

# ============================================================
# France-wide postal code → (lat, lng, department_name) mapping
# Keyed by 2-digit department prefix. Covers all 96 metropolitan departments.
# Individual well-known city postal codes override at full-5-digit granularity.
# ============================================================
FRENCH_DEPARTMENTS = {
    "01": ("Ain", 46.20, 5.22), "02": ("Aisne", 49.56, 3.62), "03": ("Allier", 46.39, 3.19),
    "04": ("Alpes-de-Haute-Provence", 44.10, 6.24), "05": ("Hautes-Alpes", 44.66, 6.42),
    "06": ("Alpes-Maritimes", 43.93, 7.21), "07": ("Ardèche", 44.75, 4.42),
    "08": ("Ardennes", 49.61, 4.62), "09": ("Ariège", 42.93, 1.52), "10": ("Aube", 48.32, 4.17),
    "11": ("Aude", 43.11, 2.45), "12": ("Aveyron", 44.28, 2.57),
    "13": ("Bouches-du-Rhône", 43.50, 5.10), "14": ("Calvados", 49.08, -0.28),
    "15": ("Cantal", 45.06, 2.65), "16": ("Charente", 45.73, 0.24),
    "17": ("Charente-Maritime", 45.82, -0.69), "18": ("Cher", 47.06, 2.46),
    "19": ("Corrèze", 45.36, 1.87), "21": ("Côte-d'Or", 47.50, 4.85),
    "22": ("Côtes-d'Armor", 48.47, -2.98), "23": ("Creuse", 46.08, 2.03),
    "24": ("Dordogne", 45.14, 0.72), "25": ("Doubs", 47.22, 6.48),
    "26": ("Drôme", 44.74, 5.26), "27": ("Eure", 49.17, 1.16),
    "28": ("Eure-et-Loir", 48.46, 1.35), "29": ("Finistère", 48.22, -4.10),
    "2A": ("Corse-du-Sud", 41.93, 8.94), "2B": ("Haute-Corse", 42.35, 9.29),
    "30": ("Gard", 44.04, 4.22), "31": ("Haute-Garonne", 43.45, 1.34),
    "32": ("Gers", 43.64, 0.58), "33": ("Gironde", 44.85, -0.57),
    "34": ("Hérault", 43.61, 3.55), "35": ("Ille-et-Vilaine", 48.17, -1.52),
    "36": ("Indre", 46.75, 1.52), "37": ("Indre-et-Loire", 47.29, 0.68),
    "38": ("Isère", 45.25, 5.75), "39": ("Jura", 46.75, 5.69),
    "40": ("Landes", 43.93, -0.73), "41": ("Loir-et-Cher", 47.58, 1.37),
    "42": ("Loire", 45.57, 4.27), "43": ("Haute-Loire", 45.10, 3.83),
    "44": ("Loire-Atlantique", 47.35, -1.73), "45": ("Loiret", 47.83, 2.38),
    "46": ("Lot", 44.62, 1.60), "47": ("Lot-et-Garonne", 44.35, 0.62),
    "48": ("Lozère", 44.56, 3.49), "49": ("Maine-et-Loire", 47.37, -0.49),
    "50": ("Manche", 49.11, -1.30), "51": ("Marne", 48.97, 4.37),
    "52": ("Haute-Marne", 48.11, 5.14), "53": ("Mayenne", 48.14, -0.72),
    "54": ("Meurthe-et-Moselle", 48.70, 6.20), "55": ("Meuse", 48.97, 5.37),
    "56": ("Morbihan", 47.87, -2.79), "57": ("Moselle", 49.02, 6.66),
    "58": ("Nièvre", 47.12, 3.59), "59": ("Nord", 50.47, 3.15),
    "60": ("Oise", 49.42, 2.42), "61": ("Orne", 48.63, 0.12),
    "62": ("Pas-de-Calais", 50.52, 2.50), "63": ("Puy-de-Dôme", 45.77, 3.08),
    "64": ("Pyrénées-Atlantiques", 43.30, -0.77), "65": ("Hautes-Pyrénées", 43.07, 0.15),
    "66": ("Pyrénées-Orientales", 42.60, 2.66), "67": ("Bas-Rhin", 48.58, 7.73),
    "68": ("Haut-Rhin", 47.91, 7.30), "69": ("Rhône", 45.75, 4.85),
    "70": ("Haute-Saône", 47.62, 6.15), "71": ("Saône-et-Loire", 46.65, 4.52),
    "72": ("Sarthe", 48.00, 0.20), "73": ("Savoie", 45.57, 6.52),
    "74": ("Haute-Savoie", 46.00, 6.43), "75": ("Paris", 48.8566, 2.3522),
    "76": ("Seine-Maritime", 49.67, 1.00), "77": ("Seine-et-Marne", 48.62, 2.95),
    "78": ("Yvelines", 48.80, 1.90), "79": ("Deux-Sèvres", 46.55, -0.23),
    "80": ("Somme", 49.92, 2.30), "81": ("Tarn", 43.79, 2.15),
    "82": ("Tarn-et-Garonne", 44.08, 1.35), "83": ("Var", 43.47, 6.27),
    "84": ("Vaucluse", 44.00, 5.15), "85": ("Vendée", 46.67, -1.35),
    "86": ("Vienne", 46.57, 0.47), "87": ("Haute-Vienne", 45.84, 1.26),
    "88": ("Vosges", 48.20, 6.46), "89": ("Yonne", 47.85, 3.55),
    "90": ("Territoire de Belfort", 47.62, 6.87), "91": ("Essonne", 48.53, 2.25),
    "92": ("Hauts-de-Seine", 48.85, 2.23), "93": ("Seine-Saint-Denis", 48.92, 2.47),
    "94": ("Val-de-Marne", 48.77, 2.47), "95": ("Val-d'Oise", 49.08, 2.17),
    "97": ("Outre-mer", 16.25, -61.55), "98": ("Outre-mer", -21.11, 55.53),
}

# Fine-grained overrides for major city postal codes (lat, lng)
POSTAL_CODE_OVERRIDES = {
    "37000": (47.3941, 0.6848), "37100": (47.4210, 0.6840),
    "37200": (47.3741, 0.6900), "37300": (47.3800, 0.7000),
    "75001": (48.8606, 2.3376), "75008": (48.8722, 2.3108),
    "69001": (45.7678, 4.8336), "13001": (43.2976, 5.3810),
    "33000": (44.8378, -0.5792), "59000": (50.6292, 3.0573),
    "44000": (47.2184, -1.5536), "31000": (43.6047, 1.4442),
    "06000": (43.7102, 7.2620), "34000": (43.6108, 3.8767),
    "67000": (48.5734, 7.7521),
}

# ---------------------------------------------------------------------------
# Plan limits — admin-overridable.
#
# `PLAN_FEATURES` (from models.py) ships baseline limits for each plan
# (max_customers, campaigns_per_month, ai_queries_per_day, csv_export, etc.).
# Super-admins can override any numeric or boolean field per plan via the
# `plan_settings` collection. This lets us, for instance, lift the basic plan
# from 500 → 750 max customers without redeploying, or fully change limits
# across all plans from the admin UI.
#
# Schema for a `plan_settings` document:
#   {
#     "plan": "basic" | "gold" | "vip" | "chain",
#     "overrides": { "max_customers": 750, "ai_queries_per_day": 5, ... },
#     "updated_at": <utc>,
#     "updated_by": <admin email>,
#   }
#
# `get_plan_features(plan)` is the ONE function every endpoint should call —
# never read `PLAN_FEATURES` directly anymore. It merges the hardcoded
# baseline with any DB overrides (overrides win for fields they specify).
# ---------------------------------------------------------------------------
_PLAN_LIMIT_FIELDS = (
    "max_customers",
    "new_cards_per_month",
    "push_per_month",
    "invite_emails_per_month",
    "campaigns_per_month",
    "staff_accounts",
    "establishments",
    "ai_queries_per_day",
    "csv_export",
    "geo_proximity",
    "multi_branch",
    # Trial knobs — admin can change the trial length per plan from the
    # /admin/plans editor, same DB-backed override mechanism as the
    # quota/feature fields above.
    "trial_duration_days",
    "trial_reminder_days_before",
    # Monthly price in euros — admins can re-price plans without a deploy.
    "price",
    # What the plan unlocks (Super admin › Plan Limits).
    "ai_level", "priority_support", "advanced_analytics", "crm_advanced", "segmentation", "campaigns",
    "automations", "referral", "wallet", "api_access",
)


def count_active_customers(tenant_id: str, now: Optional[datetime] = None) -> int:
    """Customers who visited within the active window (a year by default).

    Deleted and GDPR-erased records never count. Someone who joined recently
    but has not come back yet counts too — they are a live card the merchant
    just handed out, not a dormant record.
    """
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=ACTIVE_WINDOW_DAYS)
    if db is None:
        return 0
    # Dormancy has to be PROVEN: a customer is inactive only when a date says
    # so — their last visit is older than the window, or they never visited
    # and joined before it. A record carrying neither date (an old import, a
    # row written before these fields existed) counts as active, because
    # nothing shows otherwise and the merchant should never lose a slot to a
    # missing field.
    return db.customers.count_documents({
        "tenant_id": tenant_id,
        "$or": [{"deleted_at": {"$exists": False}}, {"deleted_at": None}],
        "card_deleted_at": {"$exists": False},
        "$nor": [
            {"last_visit_date": {"$lt": since}},
            {"$and": [{"last_visit_date": None}, {"created_at": {"$lt": since}}]},
            {"$and": [{"last_visit_date": {"$exists": False}}, {"created_at": {"$lt": since}}]},
        ],
    })


def get_plan_features(plan: str) -> Dict[str, Any]:
    """Return effective plan limits = baseline + admin overrides.

    Always returns a dict (never None) so callers can `.get(...)` safely.
    Unknown / legacy plan names ("basic", "chain", typos) are remapped to
    the canonical 3-tier catalogue (silver/gold/vip) so we never block
    joining with a KeyError when the tenant doc has a stale plan name.
    """
    plan = _canonical_plan(plan)
    custom = custom_plans().get(plan)
    if custom:
        # A plan made by the super admin carries its whole feature set.
        baseline = {**PLAN_FEATURES["silver"], **(custom.get("features") or {})}
        baseline.setdefault("trial_duration_days", PLAN_TRIAL_DAYS["silver"])
        baseline.setdefault("trial_reminder_days_before", TRIAL_REMINDER_DAYS_BEFORE)
        baseline["price"] = (custom.get("features") or {}).get("price", custom.get("price", 0))
        baseline["label"] = custom.get("label") or plan
        return baseline
    baseline = dict(PLAN_FEATURES.get(plan) or PLAN_FEATURES["silver"])
    # Fold trial + price baselines in too, so the admin editor and any
    # consumer that calls get_plan_features() sees a uniform shape.
    baseline["trial_duration_days"] = PLAN_TRIAL_DAYS.get(plan, 30)
    baseline["trial_reminder_days_before"] = TRIAL_REMINDER_DAYS_BEFORE
    baseline["price"] = PLAN_PRICES.get(plan, 0)
    baseline["label"] = PLAN_LABELS.get(plan, plan.title())
    try:
        doc = db.plan_settings.find_one({"plan": plan}) if db is not None else None
    except Exception:
        doc = None
    if doc and isinstance(doc.get("overrides"), dict):
        for k, v in doc["overrides"].items():
            if k in _PLAN_LIMIT_FIELDS and v is not None:
                baseline[k] = v
    return baseline


def get_postal_coords(postal_code: str):
    """Return (lat, lng) for a French postal code. Falls back through overrides → department → Paris."""
    if not postal_code:
        return (48.8566, 2.3522)
    postal_code = str(postal_code).strip()
    # 1. Exact override (major cities)
    if postal_code in POSTAL_CODE_OVERRIDES:
        return POSTAL_CODE_OVERRIDES[postal_code]
    # 2. Department-level (first 2 chars). Corsica handled specially (20xxx → 2A/2B).
    if len(postal_code) >= 2:
        prefix = postal_code[:2]
        if prefix == "20":
            # Corsica: 200xx-201xx are 2A (Corse-du-Sud), 202xx-206xx are 2B (Haute-Corse)
            try:
                n = int(postal_code[:3])
                prefix = "2A" if n < 202 else "2B"
            except ValueError:
                prefix = "2A"
        elif postal_code[:2] in ("97", "98"):
            prefix = postal_code[:2]
        if prefix in FRENCH_DEPARTMENTS:
            _, lat, lng = FRENCH_DEPARTMENTS[prefix]
            return (lat, lng)
    # 3. Default to Paris
    return (48.8566, 2.3522)

def get_department_info(postal_code: str):
    """Return (department_code, department_name) for a French postal code."""
    if not postal_code:
        return ("75", "Paris")
    postal_code = str(postal_code).strip()
    if len(postal_code) < 2:
        return ("75", "Paris")
    prefix = postal_code[:2]
    if prefix == "20":
        try:
            n = int(postal_code[:3])
            prefix = "2A" if n < 202 else "2B"
        except ValueError:
            prefix = "2A"
    if prefix in FRENCH_DEPARTMENTS:
        name, _, _ = FRENCH_DEPARTMENTS[prefix]
        return (prefix, name)
    return ("75", "Paris")

# Backward-compat alias (used by legacy code paths)
POSTAL_CODE_CENTROIDS = POSTAL_CODE_OVERRIDES

# 1x1 transparent PNG (base64)
PIXEL_PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
PIXEL_PNG_BYTES = base64.b64decode(PIXEL_PNG_BASE64)

# ============================================================
# Template variable renderer — substitutes {name}, {first_name},
# {tier}, {points}, {points_to_next_reward}, {business_name},
# {visits}, {amount_paid}. Used by every email / push send path
# so personalised offers ("Bonjour {first_name}, il te reste
# {points_to_next_reward} points pour une récompense !") work.
# ============================================================
@_SC.customer_store("customer")
def _compute_points_to_next_reward(customer: dict, tenant_id: str) -> int:
    """How many more visits (≈ points) until the next reward for this customer.

    Counts only the visits SINCE the last redemption — `visits` itself is the
    lifetime counter and never gets reset. So a customer at 47 lifetime
    visits who redeemed at 40 has `visits - visits_at_last_redemption = 7`
    stamps on their current card, with `threshold - 7 = 3` to go.
    """
    try:
        tpl = db.card_templates.find_one({"tenant_id": tenant_id}) or {}
        from features import loyalty_card as _LCR
        if _LCR._programme(tpl) != "stamps":
            # a points card: what its balance still owes for the reward (QA R7 F28)
            goal = int(tpl.get("reward_points") or 0)
            return max(0, goal - int(customer.get("points") or 0)) if goal else 0
        visits_per_stamp = max(int(tpl.get("visits_per_stamp", 1) or 1), 1)
        reward_threshold_stamps = max(int(tpl.get("reward_threshold_stamps", 10) or 10), 1)
        visits_needed = visits_per_stamp * reward_threshold_stamps
        lifetime_visits = int(customer.get("visits", 0) or 0)
        last_redemption_visits = int(customer.get("visits_at_last_redemption", 0) or 0)
        stamps_in_cycle = max(0, lifetime_visits - last_redemption_visits)
        remaining_visits = max(0, visits_needed - stamps_in_cycle)
        return remaining_visits
    except Exception:
        return 0


def _auto_message_of(cust: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        from features import automations as _AU
        return _AU.latest_for(cust)
    except Exception:
        return None


def _tier_up(old: Optional[str], new: Optional[str]) -> bool:
    """A palier gained (not lost) — « Atteinte d'un palier » congratulates only that."""
    from features.loyalty_card import TIER_ORDER
    o, n = (old or "bronze").lower(), (new or "bronze").lower()
    return n in TIER_ORDER and TIER_ORDER.index(n) > (TIER_ORDER.index(o) if o in TIER_ORDER else 0)


def _usual_product(customer: dict) -> str:
    """« votre Coupe » — the client brain's usual item when it is a habit (in
    4 visits in 10 or more, from 2 visits with products); else « votre
    prochaine visite »."""
    try:
        b = customer.get("brain")
        if b is None and customer.get("id"):
            b = (db.customers.find_one({"id": customer["id"]}, {"_id": 0, "brain": 1}) or {}).get("brain")
        from features import client_brain as _CBr
        top = (b or {}).get("top_items") or []
        if top and top[0].get("share", 0) >= _CBr.HABIT_SHARE and int((b or {}).get("visits_with_items") or 0) >= 2:
            return f"votre {top[0]['name']}"
    except Exception:
        pass
    return "votre prochaine visite"


@_SC.customer_store("customer")
def render_template(content: str, customer: dict, tenant: dict = None, extra: dict = None) -> str:
    """Replace curly-brace placeholders in a campaign body with per-customer values.
    Missing values are silently replaced with a neutral fallback so the message never
    renders a literal `{name}` to the recipient.

    One pass (audit P07, 2026-10-29): a value is put in once — a client named
    « {points} » or a product « {prénom} » stays text — and no value carries
    « < » / « > » (names and products are typed by clients and owners).
    `extra` adds the caller's own placeholders ({parrain}, {offre}…) to the pass.
    """
    if not content:
        return ""
    try:
        name = customer.get("name") or "cher client"
        first_name = name.split(" ")[0] if name else "cher client"
        tier = (customer.get("tier") or "bronze").title()
        points = int(customer.get("points", customer.get("visits", 0) * 10) or 0)
        visits = int(customer.get("visits", 0) or 0)
        amount_paid = round(float(customer.get("total_amount_paid", 0) or 0), 2)
        business_name = (tenant or {}).get("name") or "notre boutique"
        ptnr = _compute_points_to_next_reward(customer, customer.get("tenant_id") or (tenant or {}).get("id"))

        # a cagnotte card's balance is euros (QA R7 F39): {points} reads « 1,00 € »
        points_txt = str(points)
        try:
            _tpl_p = db.card_templates.find_one({"tenant_id": customer.get("tenant_id") or (tenant or {}).get("id")},
                                                {"_id": 0, "programme": 1, "points_mode": 1}) or {}
            from features import loyalty_card as _LCP_r
            if _LCP_r._programme(_tpl_p) == "cashback":
                from features.wallet_passes import euros as _euros
                points_txt = _euros(points)
        except Exception:
            pass

        replacements = {
            "{name}": name,
            "{first_name}": first_name,
            "{tier}": tier,
            "{points}": points_txt,
            "{points_remaining}": str(ptnr),
            "{points_to_next_reward}": str(ptnr),
            "{visits}": str(visits),
            "{amount_paid}": f"{amount_paid:.2f}€",
            "{business_name}": business_name,
            "{sector}": (tenant or {}).get("sector", ""),
            # the Campagnes wizard's French variables (redesign, 2026-10-10)
            "{prénom}": first_name, "{prenom}": first_name,
            "{nom_commerce}": business_name,
            "{visites}": str(visits),
            "{points_manquants}": str(ptnr),
            # what this client usually takes (FidClic IA, user 2026-10-25):
            # « votre Coupe », or « votre prochaine visite » when nothing stands out
            # (only read when the message uses it: a round trip per client otherwise)
            "{produit_habituel}": _usual_product(customer) if "{produit_habituel}" in content else "",
        }
        if "{prochaine_récompense}" in content or "{prochaine_recompense}" in content:
            tpl = db.card_templates.find_one({"tenant_id": customer.get("tenant_id") or (tenant or {}).get("id")},
                                             {"reward_description": 1}) or {}
            nxt = tpl.get("reward_description") or "votre récompense"
            replacements["{prochaine_récompense}"] = nxt
            replacements["{prochaine_recompense}"] = nxt
        for k, v in (extra or {}).items():
            replacements["{" + str(k) + "}"] = v
        return re.sub(r"\{[^{}]+\}",
                      lambda m: _placeholder_text(replacements[m.group(0)]) if m.group(0) in replacements else m.group(0),
                      content)
    except Exception:
        return content


def _placeholder_text(value) -> str:
    """A placeholder value as plain text: no tag can ride in a name."""
    return re.sub(r"<[^<>]*>", "", str(value)).replace("<", "").replace(">", "")


def send_email_to_customer(to_email: str, from_name: str, subject: str, body_html: str) -> bool:
    """
    EMAIL CHANNEL DISABLED — FidClic now uses web push + SMS only.

    Kept as a no-op shim so existing call-sites compile. Always returns False so
    the caller falls through to push/SMS instead. Do NOT re-enable: the client
    asked to remove the email feature end-to-end. If you re-introduce email,
    add a feature flag and a deliberate consent flow.
    """
    return False


# ════════════════════════════════════════════════════════════════════
# dispatch_to_customer — THE single delivery path for anything we send
# to a customer.
#
# History: this platform used to send by email. The email channel was
# removed (send_email_to_customer above is a no-op shim), but the call
# sites were never rewired — so campaigns were marked "sent", recipients
# were recorded, attribution was armed, and NOTHING actually left the
# server. Three separate endpoints had that bug. They now all call this.
#
# Channel order, matching auto_campaigns._dispatch_message():
#   1. Web Push  — free, instant, customer opted in from their wallet card
#   2. SMS       — fallback for customers with no push subscription
#
# Never raises: a delivery failure must not break the endpoint that
# triggered it. Every attempt lands in `delivery_log` so a merchant asking
# "did my message go out?" has an auditable answer.
# ════════════════════════════════════════════════════════════════════
def refresh_wallet_pass(customer_id: str, reward_earned: bool = False, google_notify: Any = None) -> None:
    """Wake every Wallet card of this customer (Apple by push, Google by
    sending it the new card) so the stamps, points and status match what just
    happened at the counter. `reward_earned`: this scan completed a card —
    Google then notifies the customer (Apple does it from the changed field).
    Fire-and-forget: a push must never fail a scan."""
    try:
        from features.wallet_passes import notify_customer   # noqa: WPS433
        # « Récompense proche » (google_notify) is sent only when the shop's
        # limits let it out — held for tomorrow, the card stays quiet too.
        notify_customer(customer_id, google_notify="reward" if reward_earned else google_notify)
    except Exception as exc:
        print(f"refresh_wallet_pass: {exc}")


from services.client_status import NOT_PAUSED as _CS_NOT_PAUSED  # noqa: E402 — a paused client is in no audience
DELETED_CARD_MSG = ("Cette carte n'est plus active : ce client a été supprimé. "
                    "Il peut s'inscrire à nouveau, ou vous pouvez le rétablir dans Clients › Supprimés.")


def _log_delivery(tenant_id: str, customer_id: Optional[str], row: dict) -> None:
    """delivery_log — a hundred at a time inside a big send (services/send_batch)."""
    from services import send_batch as _SB
    b = _SB.current(tenant_id, customer_id)
    if b is not None:
        b.logged(row)
    else:
        db.delivery_log.insert_one(row)


def dispatch_to_customer(tenant_id: str, customer: dict, title: str, body: str,
                         kind: str = "campaign", url: Optional[str] = None) -> dict:
    """Deliver one message to one customer. Returns {sent, channel}.
    `url`: where tapping the notification leads (the SMS carries it too)."""
    now = datetime.now(timezone.utc)
    result = {"sent": False, "channel": None}

    # A client the business paused hears nothing (services/client_status) —
    # read from the database: callers often pass a projected customer
    from services import client_status as _CS
    if _CS.is_paused(db, customer.get("id")):
        return {"sent": False, "channel": None, "reason": "paused"}

    # Monthly push quota — what the pricing page sells ("2 000 push / mois")
    # is what is counted here. Transactional messages the customer asked for
    # (reward unlocked, near reward) are never blocked; marketing sends are.
    if kind in ("campaign", "offer", "news"):
        try:
            from features.plans_public import push_quota_state          # noqa: WPS433
            tenant = db.tenants.find_one({"id": tenant_id}, {"plan": 1}) or {}
            quota = push_quota_state(tenant_id, tenant.get("plan") or "silver")
            if quota["exceeded"]:
                return {"sent": False, "channel": None, "reason": "push_quota_exceeded",
                        "quota": quota}
        except Exception as exc:  # never let the counter break a send
            print(f"dispatch_to_customer: quota check skipped ({exc})")

    # Limites d'envoi — the business's own per-client and per-shop limits
    # (Paramètres › Notifications). Over a limit, the message waits for
    # tomorrow instead of being sent; what follows a client's own action is
    # never held (features/send_rules.py).
    try:
        from features import send_rules as _SR                         # noqa: WPS433
        held = _SR.gate(tenant_id, customer, title, body, kind, url)
        if held:
            return held
    except Exception as exc:
        print(f"dispatch_to_customer: send rules skipped ({exc})")

    # 1. Web Push
    try:
        from features.push_subscriptions import fan_out_to_customer   # noqa: WPS433
        push_result = (fan_out_to_customer(tenant_id, customer.get("id"), title, body, url=url) if url
                       else fan_out_to_customer(tenant_id, customer.get("id"), title, body))
        if push_result.get("sent", 0) > 0:
            result = {"sent": True, "channel": "web_push"}
        try:
            _log_delivery(tenant_id, customer.get("id"), {
                "tenant_id": tenant_id, "customer_id": customer.get("id"),
                "channel": "web_push", "kind": kind,
                "result": push_result, "timestamp": now,
            })
        except Exception:
            pass
    except Exception as exc:
        print(f"dispatch_to_customer: push failed ({exc})")

    # 2. SMS fallback — only when push reached no device.
    if not result["sent"]:
        try:
            from services.sms import send_sms, is_configured           # noqa: WPS433
            phone = customer.get("phone")
            if phone and is_configured():
                text = f"{title}\n{body}" if title else body
                sms_result = send_sms(phone, f"{text}\n{url}" if url else text)
                if sms_result.get("sent"):
                    result = {"sent": True, "channel": "sms"}
                try:
                    _log_delivery(tenant_id, customer.get("id"), {
                        "tenant_id": tenant_id, "customer_id": customer.get("id"),
                        "channel": "sms_fallback", "kind": kind, "phone": phone,
                        "result": sms_result, "timestamp": now,
                    })
                except Exception:
                    pass
        except Exception as exc:
            print(f"dispatch_to_customer: sms failed ({exc})")

    return result


_URL_RE = re.compile(
    r"(?P<url>https?://[^\s<>\"']+)",
    flags=re.IGNORECASE,
)
_INSTAGRAM_HANDLE_RE = re.compile(r"(?<![a-zA-Z0-9_])@([a-zA-Z0-9_.]+)")

def _autolink(text: str, *, color: str = "#B85C38") -> str:
    """Turn raw URLs in plain text into <a> tags so the campaign body can
    include Instagram links, menu URLs, RSVP forms, etc., without the owner
    having to write HTML. Also recognises @handle Instagram mentions when
    they're not part of an email address.

    Returns HTML with <br> for newlines so the result drops straight into
    the email template.
    """
    if not text:
        return ""
    html = (text
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;"))
    # URLs
    def _url_repl(m):
        url = m.group("url").rstrip(".,;:!?)")  # trim trailing sentence punctuation
        return f'<a href="{url}" target="_blank" rel="noopener noreferrer" style="color:{color};text-decoration:underline;">{url}</a>'
    html = _URL_RE.sub(_url_repl, html)
    # @instagram handles — only convert when the @ isn't part of an email
    # (no preceding word-char) and isn't immediately followed by a domain.
    def _handle_repl(m):
        handle = m.group(1)
        # Skip pseudo-handles that look like email locals (e.g. @gmail.com)
        if handle.lower() in {"gmail", "hotmail", "outlook", "yahoo", "icloud", "live", "free", "orange"}:
            return m.group(0)
        return f'<a href="https://instagram.com/{handle}" target="_blank" rel="noopener noreferrer" style="color:{color};text-decoration:underline;">@{handle}</a>'
    html = _INSTAGRAM_HANDLE_RE.sub(_handle_repl, html)
    return html.replace("\n", "<br>")


def _campaign_html(tenant_name: str, subject: str, rendered_body: str, customer: dict, image_url: Optional[str] = None) -> str:
    """Consistent branded email wrapper used by every campaign dispatch path.

    Optional `image_url` renders a hero image at the top of the email — either
    a full URL (https://...) or a data URL from a local upload.
    """
    tier_title = (customer.get("tier") or "bronze").title()
    points = int(customer.get("points", customer.get("visits", 0) * 10) or 0)
    visits = int(customer.get("visits", 0) or 0)
    # Auto-linkify any https://… URLs and @instagram handles. Replaces the
    # earlier simple newline→<br> conversion.
    body_html = _autolink(rendered_body or "")

    image_block = ""
    if image_url:
        # a picture kept in `media` is linked in full: an e-mail is read elsewhere
        try:
            from features.wallet_passes import _site_url as _site
            image_url = _MEDIA.absolute(image_url, _site())
        except Exception:
            pass
        image_block = f"""
    <div style="margin:-30px -30px 25px -30px;border-top-left-radius:12px;border-top-right-radius:12px;overflow:hidden;">
      <img src="{image_url}" alt="" style="display:block;width:100%;max-height:320px;object-fit:cover;" />
    </div>"""

    return f"""
<div style="font-family:'Manrope',Arial,sans-serif;max-width:600px;margin:0 auto;padding:40px 20px;background:#FDFBF7;">
  <div style="text-align:center;margin-bottom:30px;">
    <h1 style="font-family:'Georgia',serif;color:#1C1917;font-size:28px;margin-bottom:5px;">{tenant_name}</h1>
    <div style="width:50px;height:3px;background:#B85C38;margin:0 auto;"></div>
  </div>
  <div style="background:white;border-radius:12px;padding:30px;border:1px solid #E7E5E4;overflow:hidden;">{image_block}
    <h2 style="color:#B85C38;font-size:22px;margin-bottom:15px;">{subject}</h2>
    <p style="color:#57534E;line-height:1.6;font-size:16px;">{body_html}</p>
    <div style="margin-top:25px;padding:15px;background:#F3EFE7;border-radius:8px;text-align:center;">
      <p style="color:#B85C38;font-weight:600;font-size:14px;">Statut fidélité : {tier_title}</p>
      <p style="color:#57534E;font-size:13px;">Points: {points} | Visites: {visits}</p>
    </div>
  </div>
  <p style="text-align:center;color:#A8A29E;font-size:12px;margin-top:25px;">Envoyé via FidClic</p>
</div>
"""

class LoginRequest(BaseModel):
    email: str
    password: str

NAMES_POOL = [
    "Jean Dupont", "Marie Martin", "Pierre Bernard", "Sophie Laurent", "Luc Moreau", "Emma Petit",
    "Thomas Dubois", "Julie Mercier", "Olivier Fontaine", "Isabelle Arnould", "David Rousseau",
    "Claire Leblanc", "Marc Renard", "Francoise Deschamps", "Philippe Marchand",
    "Antoine Leroy", "Camille Faure", "Nicolas Girard", "Léa Bonnet", "Hugo Lefevre",
    "Chloé Moreau", "Maxime Durand", "Inès Fontaine", "Lucas Blanc", "Sarah Meyer",
    "Paul Robert", "Louise Perrin", "Gabriel Noël", "Alice Chevalier", "Raphaël Bertrand",
    "Manon Garnier", "Jules Perez", "Zoé Lambert", "Arthur Henry", "Juliette Rolland",
    "Théo Roche", "Jade Simon", "Nathan Muller", "Rose Nicolas", "Ethan Carpentier",
    "Adèle Vasseur", "Liam Mercadier", "Mila Charpentier", "Tom Fournier", "Eva Pasquier",
    "Sacha Boulanger", "Anaïs Thibault", "Léon Boucher", "Margaux Ferrand", "Noah Dumont",
]

# Sector-specific archetypes — drives realistic visit cadence, ticket size and
# tier distribution per business type. The numbers reflect French SMB norms
# (café avg ticket ≈ €5, fine dining ≈ €45, gym monthly cadence, etc).
SECTOR_PROFILES = {
    "cafe":       {"visits_per_year": (40, 120), "avg_ticket": (3.5, 7.0),  "open_hours": (7, 19)},
    "boulangerie":{"visits_per_year": (60, 200), "avg_ticket": (3.0, 6.5),  "open_hours": (6, 19)},
    "restaurant": {"visits_per_year": (3,  10),  "avg_ticket": (28, 55),    "open_hours": (12, 22)},
    "brasserie":  {"visits_per_year": (4,  14),  "avg_ticket": (22, 42),    "open_hours": (12, 23)},
    "creperie":   {"visits_per_year": (4,  12),  "avg_ticket": (15, 28),    "open_hours": (12, 22)},
    "burger":     {"visits_per_year": (6,  18),  "avg_ticket": (12, 22),    "open_hours": (11, 23)},
    "kebab":      {"visits_per_year": (10, 30),  "avg_ticket": (8,  14),    "open_hours": (11, 23)},
    "pizzeria":   {"visits_per_year": (6,  20),  "avg_ticket": (14, 26),    "open_hours": (11, 23)},
    "spa":        {"visits_per_year": (3,  10),  "avg_ticket": (55, 110),   "open_hours": (10, 19)},
    "gym":        {"visits_per_year": (60, 180), "avg_ticket": (40, 60),    "open_hours": (6, 22)},
    "juice_bar":  {"visits_per_year": (12, 40),  "avg_ticket": (5.5, 11),   "open_hours": (8, 19)},
    "ice_cream":  {"visits_per_year": (3,  12),  "avg_ticket": (4.5, 9),    "open_hours": (12, 22)},
    "chocolatier":{"visits_per_year": (4,  12),  "avg_ticket": (12, 28),    "open_hours": (10, 19)},
    "florist":    {"visits_per_year": (3,   9),  "avg_ticket": (18, 45),    "open_hours": (9, 19)},
    "bookstore":  {"visits_per_year": (4,  12),  "avg_ticket": (15, 30),    "open_hours": (10, 19)},
    "wine_bar":   {"visits_per_year": (8,  24),  "avg_ticket": (16, 38),    "open_hours": (17, 23)},
    "default":    {"visits_per_year": (5,  15),  "avg_ticket": (10, 22),    "open_hours": (9, 20)},
}

def _profile_for_tenant(tenant_id: str, sector: Optional[str] = None) -> dict:
    """Pick a sector profile, falling back to a slug-based heuristic."""
    if sector and sector in SECTOR_PROFILES:
        return SECTOR_PROFILES[sector]
    slug = (tenant_id or "").lower()
    for key in SECTOR_PROFILES:
        if key in slug:
            return SECTOR_PROFILES[key]
    return SECTOR_PROFILES["default"]


def generate_varied_customers(
    tenant_id: str,
    count: int = 15,
    *,
    sector: Optional[str] = None,
    branch_ids: Optional[List[str]] = None,
    months_history: int = 14,
) -> List[dict]:
    """Generate hyper-realistic customers for one tenant.

    Visit counts and avg tickets follow real French SMB norms per sector
    (a café customer comes 40-120×/yr at €3-7; a restaurant regular comes
    3-10×/yr at €28-55). Tier distribution follows the long-tail pattern
    seen in real loyalty programs: roughly 65% bronze / 25% silver /
    8% gold / 2% VIP.
    """
    customers = []
    profile = _profile_for_tenant(tenant_id, sector)
    branch_ids = branch_ids or []

    # Postal-code mix — Tours-heavy with Paris/Lyon spillover, matching
    # the platform's primary launch geography.
    postal_codes = (
        ["37000"] * 5 + ["37100"] * 4 + ["37200"] * 3 + ["37300"] * 2 +
        ["75001", "75008", "75011"] +
        ["69001", "69002"] +
        ["13001", "33000", "44000", "31000", "59000", "06000", "67000", "34000"]
    )
    # Acquisition mix — heavy on QR (in-store sign-up dominates), then
    # social channels in declining order. Matches the realistic split
    # owners report when surveyed.
    acquisition_sources = (
        ["qr_store"] * 45 + ["instagram"] * 26 + ["facebook"] * 13 + ["website"] * 11 + ["tiktok"] * 5
    )

    now = datetime.now(timezone.utc)
    history_days = months_history * 30
    annual_min, annual_max = profile["visits_per_year"]
    ticket_min, ticket_max = profile["avg_ticket"]

    for i in range(count):
        # Years on the program — exponential-ish: most are recent joiners,
        # a few are veterans. Capped at the history window.
        days_since_signup = int(min(
            history_days,
            random.expovariate(1 / (history_days / 3))
        ))
        years_active = max(days_since_signup / 365.0, 0.05)

        # Engagement multiplier per customer — most are average, some are
        # superfans. Long-tail with Pareto-like skew.
        engagement = random.choices(
            [0.2, 0.4, 0.7, 1.0, 1.4, 2.0, 3.0],
            weights=[10, 18, 22, 22, 14, 9, 5],
            k=1,
        )[0]

        annual_visits = random.uniform(annual_min, annual_max) * engagement
        visits = max(0, int(round(annual_visits * years_active)))

        avg_ticket = random.uniform(ticket_min, ticket_max)
        # Add per-customer ticket noise so spend doesn't perfectly track visits.
        spend_noise = random.uniform(0.85, 1.15)
        total_spent = round(visits * avg_ticket * spend_noise, 2)

        # Tier — driven by visits AND ticket size, matching realistic
        # loyalty cohorts (frequent + premium = VIP).
        if visits >= 40 or (visits >= 12 and avg_ticket >= 60):
            tier = "vip"
        elif visits >= 20 or (visits >= 8 and avg_ticket >= 45):
            tier = "gold"
        elif visits >= 8:
            tier = "silver"
        else:
            tier = "bronze"

        pass_issued = visits >= 3 and random.random() < 0.85

        last_visit = None
        if visits > 0:
            # Recently-active customers cluster in the last 30 days; quieter
            # ones drift back. Linear distribution roughly captures that.
            recency_bias = random.choices(
                [7, 21, 60, 120, 300],
                weights=[30, 30, 22, 12, 6],
                k=1,
            )[0]
            last_visit = now - timedelta(days=random.randint(1, recency_bias))

        join_date = now - timedelta(days=days_since_signup)
        primary_branch = random.choice(branch_ids) if branch_ids else None

        customers.append(Customer(
            id=f"c-{tenant_id}-{i:03d}" if not tenant_id.startswith("tenant-") else f"c-{i}",
            tenant_id=tenant_id,
            barcode_id=f"FT-{uuid.uuid4().hex[:8].upper()}",
            name=NAMES_POOL[i % len(NAMES_POOL)],
            email=f"customer{i}@{(tenant_id or 'demo').replace('_','-')}.fr",
            phone=f"06{random.randint(10000000, 99999999)}",
            postal_code=random.choice(postal_codes),
            birthday=f"{random.randint(1,12):02d}-{random.randint(1,28):02d}",
            points=visits * 10,
            visits=visits,
            total_amount_paid=total_spent,
            tier=tier,
            pass_issued=pass_issued,
            last_visit_date=last_visit,
            acquisition_source=random.choices(acquisition_sources, k=1)[0],
            branch_id=primary_branch,
            created_at=join_date,
        ).model_dump())

    return customers


def generate_visits(
    tenant_id: str,
    customer_ids: List[str],
    days_back: int = 365,
    *,
    sector: Optional[str] = None,
    branch_ids: Optional[List[str]] = None,
    customers: Optional[List[dict]] = None,
) -> List[dict]:
    """Generate realistic visit history.

    Visits are scheduled within the customer's actual visit count (not
    randomly across everyone), spread across a 12-month window with a
    natural weekday/weekend curve. Hours follow the sector's typical
    open hours, with lunch and dinner peaks for food businesses.
    """
    visits = []
    profile = _profile_for_tenant(tenant_id, sector)
    open_h, close_h = profile["open_hours"]
    branch_ids = branch_ids or []

    # Map customer_id → visit count + avg ticket so we can reproduce the
    # totals stored on each customer doc.
    by_id = {}
    if customers:
        for c in customers:
            by_id[c["id"]] = c

    now = datetime.now(timezone.utc)
    ticket_min, ticket_max = profile["avg_ticket"]

    for cid in customer_ids:
        cust = by_id.get(cid)
        n_visits = (cust or {}).get("visits", random.randint(0, 8))
        if n_visits <= 0:
            continue

        # Spread the customer's visits over the days_back window with a
        # weekly-cycle bias — roughly +25% likelihood Fri/Sat for hospitality.
        for _ in range(n_visits):
            day_offset = int(random.triangular(0, days_back, days_back * 0.4))
            visit_day = now - timedelta(days=day_offset)
            # Lunch / dinner peaks for food sectors
            if open_h <= 12 and close_h >= 14 and random.random() < 0.4:
                hour = random.choice([12, 13])
            elif open_h <= 19 and close_h >= 21 and random.random() < 0.3:
                hour = random.choice([19, 20])
            else:
                hour = random.randint(open_h, max(open_h, close_h - 1))
            visit_time = visit_day.replace(
                hour=hour,
                minute=random.randint(0, 59),
                second=0,
                microsecond=0,
            )
            amount = round(random.uniform(ticket_min, ticket_max) * random.uniform(0.85, 1.2), 2)
            visits.append(Visit(
                id=str(uuid.uuid4()),
                tenant_id=tenant_id,
                customer_id=cid,
                points_awarded=max(1, int(amount / 5)),
                amount_paid=amount,
                branch_id=random.choice(branch_ids) if branch_ids else None,
                visit_time=visit_time,
                created_at=visit_time,
            ).model_dump())

    return visits

def mock_seed_data():
    # Check and seed admin user
    if not db.users.find_one({"email": "admin@fidelitour.com"}):
        admin_user = UserInDB(
            email="admin@fidelitour.com",
            role="super_admin",
            hashed_password=hash_password("Fidelit0ur!Adm")
        )
        db.users.insert_one(admin_user.model_dump())

    # === Café Lumière (tenant-1, Gold plan) ===
    # Check and seed tenant
    if not db.tenants.find_one({"slug": "cafe-lumiere"}):
        t1 = Tenant(
            slug="cafe-lumiere",
            name="Café Lumière",
            plan="gold",
            address="123 Rue de Paris, Tours",
            phone="01-23-45-67-89",
            website="cafe-lumiere.fr",
            id="tenant-1",
            geo_enabled=True,
            geo_radius_meters=500,
            geo_cooldown_days=1,
            branches=[
                {
                    "id": "branch-lumiere-main",
                    "name": "Café Lumière - Main",
                    "address": "123 Rue de Paris, Tours",
                    "postal_code": "37100",
                    "phone": "01-23-45-67-89",
                    "is_main": True
                },
                {
                    "id": "branch-lumiere-plumereau",
                    "name": "Café Lumière - Plumereau",
                    "address": "456 Place Plumereau, Tours",
                    "postal_code": "37000",
                    "phone": "01-23-45-67-90",
                    "is_main": False
                }
            ]
        )
        db.tenants.insert_one(t1.model_dump())

    # Check and seed owner user
    if not db.users.find_one({"email": "owner@cafelumiere.fr"}):
        u1 = UserInDB(
            email="owner@cafelumiere.fr",
            role="business_owner",
            tenant_id="tenant-1",
            hashed_password=hash_password("CafeLum!2026")
        )
        db.users.insert_one(u1.model_dump())

    # Check and seed customers — Café Lumière is a 2-branch café in Tours.
    # Reseed when count is low OR when the customers haven't been tagged to a
    # branch yet (legacy data from before branch_id was wired into the seed),
    # OR when the demo has gone STALE.
    #
    # Staleness matters because every windowed chart (évolution des visites,
    # acquisition, campaign impact) filters on recent dates. The seed writes
    # 14 months of history relative to "now", but the count-based conditions
    # meant it ran exactly once per database: months later the lifetime tiles
    # still show totals while every "last 30 days" panel is empty, which reads
    # as a broken product in a demo. A cold start lands here anyway, so a
    # date check makes the demo self-refreshing with no cron and no endpoint.
    cafe_branches = ["branch-lumiere-main", "branch-lumiere-plumereau"]

    def _demo_is_stale() -> bool:
        # Measure freshness on the BULK of the data, not the newest single
        # visit: the c-akshansh test customer below is re-seeded with fresh
        # dates on every cold start, so "newest visit" is always young and a
        # newest-visit check never fires (which is exactly how the first
        # version of this check silently did nothing in production).
        #
        # A café with 110 customers should show dozens of visits a month.
        # Fewer than 15 in the last 30 days (excluding the always-fresh test
        # customer) means the window charts are running on fumes.
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        recent = db.visits.count_documents({
            "tenant_id": "tenant-1",
            "customer_id": {"$ne": "c-akshansh"},
            "created_at": {"$gte": cutoff},
        })
        return recent < 15

    needs_cafe_reseed = (
        db.customers.count_documents({"tenant_id": "tenant-1"}) < 80
        or db.customers.count_documents({"tenant_id": "tenant-1", "branch_id": {"$in": cafe_branches}}) == 0
        or _demo_is_stale()
    )
    if needs_cafe_reseed:
        db.customers.delete_many({"tenant_id": "tenant-1"})
        # 110 customers — realistic for a busy independent café in central Tours.
        customers_data = generate_varied_customers(
            "tenant-1",
            110,
            sector="cafe",
            branch_ids=cafe_branches,
            months_history=14,
        )
        # Branch volume split — main flagship gets 65% of customers, the
        # second location 35%. Reflects how multi-site cafés actually balance.
        for i, c in enumerate(customers_data):
            c["branch_id"] = cafe_branches[0] if i % 100 < 65 else cafe_branches[1]
        db.customers.insert_many(customers_data)

        customer_ids = [c["id"] for c in customers_data]
        db.visits.delete_many({"tenant_id": "tenant-1"})
        visits_data = generate_visits(
            "tenant-1",
            customer_ids,
            days_back=420,                # 14 months of history
            sector="cafe",
            branch_ids=cafe_branches,
            customers=customers_data,
        )
        if visits_data:
            db.visits.insert_many(visits_data)

    # Check and seed campaigns (at least 3 with proper dates)
    # Reseed when:
    #  • there aren't enough demo campaigns (fresh tenant), OR
    #  • the existing camp-1 was seeded before the image_url field landed —
    #    detected by camp-1 missing image_url. This one-time refresh is what
    #    makes the "Promo Printemps" example actually visible to existing
    #    deploys instead of being permanently shadowed by old seed data.
    existing_camp1 = db.campaigns.find_one({"id": "camp-1", "tenant_id": "tenant-1"})

    def _camp_is_stale() -> bool:
        # Campaign dates are written relative to seed-time "now" (J-2, J-14,
        # J-21). Once camp-1 drifts past ~30 days every campaign-impact chart
        # windows it out — same staleness disease as the visits above.
        if not existing_camp1 or not existing_camp1.get("sent_at"):
            return False  # covered by the count condition
        ts = existing_camp1["sent_at"]
        if isinstance(ts, str):
            try:
                ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except ValueError:
                return True
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts) > timedelta(days=30)

    needs_reseed = (
        db.campaigns.count_documents({"tenant_id": "tenant-1"}) < 3
        or (existing_camp1 is not None and not existing_camp1.get("image_url"))
        or _camp_is_stale()
        or needs_cafe_reseed  # fresh visits deserve campaigns dated with them
    )
    if needs_reseed:
        db.campaigns.delete_many({"tenant_id": "tenant-1"})
        # Wipe stale per-recipient tracking rows for the demo campaigns so
        # opens/visits aggregates rebuild from a clean slate when reseeding.
        db.campaign_opens.delete_many({"campaign_id": {"$in": ["camp-1", "camp-2", "camp-3"]}})

        now = datetime.now(timezone.utc)
        # Hero image — Unsplash CDN (free for commercial use). Coffee + pastries
        # is a believable demo for the Café Lumière tenant. Persists across deploys.
        SAMPLE_CAMPAIGN_IMAGE = "https://images.unsplash.com/photo-1495474472287-4d71bcdd2085?w=1200&q=80&auto=format&fit=crop"

        # Helper: persist matching per-recipient tracking rows so the
        # tracking modal's recipient list AGREES with the aggregate counters.
        def _seed_campaign_tracking(campaign_id, sent_at, opened_ids, visited_ids):
            for cid in opened_ids:
                db.campaign_opens.insert_one({
                    "campaign_id": campaign_id,
                    "customer_id": cid,
                    "opened_at": sent_at + timedelta(hours=2),
                })

        camp1_recipients = ["c-0", "c-1", "c-2", "c-3", "c-4", "c-5", "c-6", "c-7"]
        camp1_opened = ["c-0", "c-1", "c-2", "c-4", "c-7"]      # 5 opened
        camp1_visited = ["c-0", "c-2", "c-4"]                    # 3 visited
        campaign1 = Campaign(
            id="camp-1",
            tenant_id="tenant-1",
            name="Promo Printemps — 20% sur la pâtisserie 🌸",
            status="sent",
            content=(
                "Bonjour {first_name},\n\n"
                "Le printemps arrive chez Café Lumière ! Profitez de -20% sur toutes nos "
                "pâtisseries jusqu'à dimanche soir.\n\n"
                "À très vite,\nL'équipe Café Lumière ☕"
            ),
            source="email",
            image_url=SAMPLE_CAMPAIGN_IMAGE,
            filters={"tier": "gold", "min_visits": 5},
            sent_at=now - timedelta(days=2),
            delivered_count=8,
            targeted_count=10,
            opens=5,
            opens_unique=5,
            visits_from_campaign=3,
            recipient_ids=camp1_recipients,
        )
        c1_dict = campaign1.model_dump()
        c1_dict["attributed_visit_customer_ids"] = list(camp1_visited)
        db.campaigns.insert_one(c1_dict)
        _seed_campaign_tracking("camp-1", now - timedelta(days=2), camp1_opened, camp1_visited)

        camp2_recipients = ["c-3", "c-6", "c-9", "c-12", "c-14"]
        camp2_opened = ["c-3", "c-6", "c-12", "c-14"]            # 4 opened
        camp2_visited = ["c-6", "c-14"]                          # 2 visited
        campaign2 = Campaign(
            id="camp-2",
            tenant_id="tenant-1",
            name="VIP Birthday Special",
            status="sent",
            content="Birthday exclusive: Free coffee!",
            filters={"customer_birthday_visible": True},
            sent_at=now - timedelta(days=14),
            delivered_count=5,
            targeted_count=6,
            opens=4,
            opens_unique=4,
            visits_from_campaign=2,
            recipient_ids=camp2_recipients,
        )
        c2_dict = campaign2.model_dump()
        c2_dict["attributed_visit_customer_ids"] = list(camp2_visited)
        db.campaigns.insert_one(c2_dict)
        _seed_campaign_tracking("camp-2", now - timedelta(days=14), camp2_opened, camp2_visited)

        camp3_recipients = ["c-0", "c-2", "c-4", "c-6", "c-8", "c-10", "c-11", "c-12", "c-13", "c-14"]
        camp3_opened = ["c-0", "c-2", "c-4", "c-6", "c-10", "c-12", "c-14"]   # 7 unique opened
        camp3_visited = ["c-0", "c-4", "c-6", "c-12", "c-14"]                  # 5 visited
        campaign3 = Campaign(
            id="camp-3",
            tenant_id="tenant-1",
            name="Weekend Coffee Club",
            status="sent",
            content="Join our exclusive weekend coffee club with special discounts!",
            filters={"min_visits": 3},
            sent_at=now - timedelta(days=21),
            delivered_count=12,
            targeted_count=15,
            opens=8,
            opens_unique=7,
            visits_from_campaign=5,
            recipient_ids=camp3_recipients,
        )
        c3_dict = campaign3.model_dump()
        c3_dict["attributed_visit_customer_ids"] = list(camp3_visited)
        db.campaigns.insert_one(c3_dict)
        _seed_campaign_tracking("camp-3", now - timedelta(days=21), camp3_opened, camp3_visited)

        campaign4 = Campaign(
            id="camp-4",
            tenant_id="tenant-1",
            name="Summer Refreshments",
            status="draft",
            content="Discover our new summer beverage collection.",
            filters={"tier": "silver"}
        )
        db.campaigns.insert_one(campaign4.model_dump())

    # Check and seed card template
    if not db.card_templates.find_one({"tenant_id": "tenant-1"}):
        card_template = CardTemplate(
            tenant_id="tenant-1",
            logo_url="https://example.com/cafe-logo.png",
            design_mode="hexagon_stamps",
            points_per_visit=10,
            visits_per_stamp=1,
            reward_threshold_stamps=10,
            reward_description="Un café gratuit",
            notify_before_reward=1,
            bronze_design=TierDesign(
                primary_color="#B85C38",
                secondary_color="#1C1917",
                text_color="#FFFFFF",
                accent_color="#D4A574",
                font_family="Inter",
                gradient_direction="135deg"
            ),
            silver_design=TierDesign(
                primary_color="#A0A0A0",
                secondary_color="#1C1917",
                text_color="#FFFFFF",
                accent_color="#C0C0C0",
                font_family="Inter",
                gradient_direction="135deg"
            ),
            gold_design=TierDesign(
                primary_color="#D4A574",
                secondary_color="#1C1917",
                text_color="#FFFFFF",
                accent_color="#FFD700",
                font_family="Inter",
                gradient_direction="135deg"
            ),
            show_customer_name=True,
            show_customer_birthday=True,
            show_points=True,
            show_progress_meter=True
        )
        db.card_templates.insert_one(card_template.model_dump())

    # === Boulangerie Saint-Michel (tenant-2, Chain plan, 3 branches) ===
    # Multi-branch demo — three locations in the Tours metro area, with a
    # realistic flagship/satellite volume split. Used to demo the franchise
    # analytics surfaces (per-branch leaderboard, branch comparison, etc.)
    boul_branches = [
        {
            "id": "branch-bsm-tours-centre",
            "name": "Saint-Michel — Tours Centre",
            "address": "12 Rue Nationale, 37000 Tours",
            "postal_code": "37000",
            "phone": "02-47-12-34-56",
            "is_main": True,
        },
        {
            "id": "branch-bsm-saint-pierre",
            "name": "Saint-Michel — Saint-Pierre-des-Corps",
            "address": "8 Avenue de la Gare, 37700 Saint-Pierre-des-Corps",
            "postal_code": "37700",
            "phone": "02-47-44-55-66",
            "is_main": False,
        },
        {
            "id": "branch-bsm-joue",
            "name": "Saint-Michel — Joué-lès-Tours",
            "address": "45 Boulevard Jean Jaurès, 37300 Joué-lès-Tours",
            "postal_code": "37300",
            "phone": "02-47-67-89-01",
            "is_main": False,
        },
    ]
    boul_branch_ids = [b["id"] for b in boul_branches]

    existing_t2 = db.tenants.find_one({"slug": "boulangerie-saint-michel"})
    needs_t2_upgrade = (
        existing_t2 is None
        or existing_t2.get("plan") != "chain"
        or len(existing_t2.get("branches") or []) < 3
    )
    if needs_t2_upgrade:
        # Use replace_one with upsert so existing demo accounts get migrated.
        t2_doc = Tenant(
            slug="boulangerie-saint-michel",
            name="Boulangerie Saint-Michel",
            plan="chain",
            id="tenant-2",
            address="12 Rue Nationale, 37000 Tours",
            phone="02-47-12-34-56",
            website="boulangerie-saint-michel.fr",
            sector="boulangerie",
            geo_enabled=True,
            geo_radius_meters=400,
            geo_cooldown_days=1,
            branches=boul_branches,
        ).model_dump()
        db.tenants.replace_one({"slug": "boulangerie-saint-michel"}, t2_doc, upsert=True)

    # Check and seed owner user
    if not db.users.find_one({"email": "owner@boulangerie-sm.fr"}):
        u2 = UserInDB(
            email="owner@boulangerie-sm.fr",
            role="business_owner",
            tenant_id="tenant-2",
            hashed_password=hash_password("Boulang!2026")
        )
        db.users.insert_one(u2.model_dump())

    # Check and seed customers — chain bakery with 3 locations.
    # Reseed if low count OR if customers aren't tagged to any branch.
    needs_boul_reseed = (
        db.customers.count_documents({"tenant_id": "tenant-2"}) < 200
        or db.customers.count_documents({"tenant_id": "tenant-2", "branch_id": {"$in": boul_branch_ids}}) == 0
    )
    if needs_boul_reseed:
        db.customers.delete_many({"tenant_id": "tenant-2"})
        # 240 customers across 3 branches — realistic for a chain doing
        # ≈€800k/yr combined revenue at ≈€4.50 avg ticket × 60 visits/yr.
        customers_data = generate_varied_customers(
            "tenant-2",
            240,
            sector="boulangerie",
            branch_ids=boul_branch_ids,
            months_history=18,
        )
        # Realistic franchise volume split: flagship Tours Centre 50%,
        # Saint-Pierre commuter 30%, Joué-lès-Tours suburb 20%.
        split_weights = [50, 30, 20]
        cumulative = []
        running = 0
        for w in split_weights:
            running += w
            cumulative.append(running)
        for i, c in enumerate(customers_data):
            slot = (i * 100 // len(customers_data))
            for branch_idx, threshold in enumerate(cumulative):
                if slot < threshold:
                    c["branch_id"] = boul_branch_ids[branch_idx]
                    break
        db.customers.insert_many(customers_data)

        customer_ids = [c["id"] for c in customers_data]
        db.visits.delete_many({"tenant_id": "tenant-2"})
        visits_data = generate_visits(
            "tenant-2",
            customer_ids,
            days_back=540,                # 18 months of history
            sector="boulangerie",
            branch_ids=boul_branch_ids,
            customers=customers_data,
        )
        # Each visit inherits the customer's home branch most of the time
        # (people are loyal to their local), but ~20% drift to a sibling
        # branch — captures the "I picked up a baguette near work today"
        # behavior. Let the helper assign random branches; we override the
        # majority back to the customer's home branch for realism.
        cust_home = {c["id"]: c.get("branch_id") for c in customers_data}
        for v in visits_data:
            home = cust_home.get(v["customer_id"])
            if home and random.random() < 0.8:
                v["branch_id"] = home
        if visits_data:
            db.visits.insert_many(visits_data)

    # (the owner's own super admin is no longer seeded — incident 2026-10-27:
    # its password was in this public file; services/published_passwords)

    # === Three role demo accounts (explicitly requested) ======================
    # Quick-login demo trio so reviewers can see each permission level in action.
    # All three are tied to tenant-1 (Café Lumière) except super admin, which
    # spans everything.
    demo_accounts = [
        {
            "email": "demo.admin@fidelitour.com",
            "password": "Admin!Demo2026",
            "role": "super_admin",
            "tenant_id": None,
        },
        {
            "email": "demo.owner@fidelitour.com",
            "password": "Owner!Demo2026",
            "role": "business_owner",
            "tenant_id": "tenant-1",
        },
        {
            "email": "demo.staff@fidelitour.com",
            "password": "Staff!Demo2026",
            "role": "staff",
            "tenant_id": "tenant-1",
        },
    ]
    for acct in demo_accounts:
        if not db.users.find_one({"email": acct["email"]}):
            user_kwargs = {
                "email": acct["email"],
                "role": acct["role"],
                "hashed_password": hash_password(acct["password"]),
            }
            if acct["tenant_id"]:
                user_kwargs["tenant_id"] = acct["tenant_id"]
            db.users.insert_one(UserInDB(**user_kwargs).model_dump())

    # === Primary test customer: Akshansh (postal 37000, Tours) ===
    # Ensure a single canonical test customer record for shuklaakshansh38@gmail.com
    db.customers.delete_many({"email": "shuklaakshansh38@gmail.com"})
    akshansh_customer = Customer(
        id="c-akshansh",
        tenant_id="tenant-1",
        barcode_id="FT-AKSH0001",
        name="Akshansh",
        email="shuklaakshansh38@gmail.com",
        phone="+33-612345678",
        postal_code="37000",
        birthday="1998-01-15",
        tier="gold",
        visits=18,
        total_amount_paid=382.40,
        points=1800,
        pass_issued=True,
        acquisition_source="instagram",
        created_at=datetime.now(timezone.utc) - timedelta(days=45),
        last_visit_date=datetime.now(timezone.utc) - timedelta(days=2)
    )
    db.customers.insert_one(akshansh_customer.model_dump())

    # Seed a visit history so campaign/map/analytics flows all have rich data for this customer
    db.visits.delete_many({"customer_id": "c-akshansh"})
    now = datetime.now(timezone.utc)
    akshansh_visits = []
    for i in range(18):
        vt = now - timedelta(days=random.randint(0, 60), hours=random.randint(0, 12))
        akshansh_visits.append(Visit(
            id=str(uuid.uuid4()),
            tenant_id="tenant-1",
            customer_id="c-akshansh",
            points_awarded=random.choice([10, 15, 20]),
            amount_paid=round(random.uniform(8, 28), 2),
            visit_time=vt,
            created_at=vt
        ).model_dump())
    db.visits.insert_many(akshansh_visits)

    # Also add Akshansh to Boulangerie Saint-Michel so multi-tenant testing works
    db.customers.delete_many({"email": "shuklaakshansh38@gmail.com", "tenant_id": "tenant-2"})
    akshansh_bakery = Customer(
        id="c-akshansh-bakery",
        tenant_id="tenant-2",
        barcode_id="FT-AKSH0002",
        name="Akshansh",
        email="shuklaakshansh38@gmail.com",
        phone="+33-612345678",
        postal_code="37000",
        birthday="1998-01-15",
        tier="silver",
        visits=6,
        total_amount_paid=87.50,
        points=600,
        pass_issued=True,
        acquisition_source="qr_store",
        created_at=datetime.now(timezone.utc) - timedelta(days=20)
    )
    db.customers.insert_one(akshansh_bakery.model_dump())

    # === Seed 20 varied businesses for admin feature-coverage testing ===
    seed_extended_tenants()


# ============================================================
# EXTENDED TENANT SEED — 20 realistic businesses covering every
# combination: sector, plan, GPS on/off, multi-branch, varied sizes.
# ============================================================
EXTENDED_TENANTS_SPEC = [
    # (slug, name, sector, plan, postal, city_lat, city_lng, address, phone, website, geo_on, customers, min_visits_any, avg_spend, has_offer, branches)
    ("maison-gourmet-paris",    "Maison Gourmet",       "restaurant",   "vip",   "75008", 48.8723, 2.3047, "12 Rue Saint-Honoré, 75008 Paris",     "01-42-65-10-11", "maison-gourmet.fr", True,  42, 2, 38.50, True,  0),
    ("pizza-napoli-lyon",       "Pizza Napoli",         "pizzeria",     "gold",  "69002", 45.7484, 4.8320, "28 Rue de la République, 69002 Lyon",   "04-78-42-15-22", "pizzanapoli.fr",   True,  31, 1, 18.20, True,  0),
    ("glacier-berthillon",      "Glacier Berthillon",   "glacier",      "gold",  "75004", 48.8519, 2.3565, "29-31 Rue Saint-Louis-en-l'Île, Paris", "01-43-54-31-61", "berthillon.fr",    False, 27, 2, 9.80,  True,  0),
    ("brasserie-flo-strasbourg","Brasserie Flo",        "brasserie",    "vip",   "67000", 48.5839, 7.7455, "Place Kléber, 67000 Strasbourg",        "03-88-32-45-12", "flo-strasbourg.fr", True, 55, 3, 42.10, True,  0),
    ("sushi-zen-nice",          "Sushi Zen",            "sushi",        "gold",  "06000", 43.7034, 7.2663, "8 Rue Masséna, 06000 Nice",             "04-93-16-25-88", "sushizen.fr",      True,  24, 1, 29.40, True,  0),
    ("burger-republic-lille",   "Burger Republic",      "burger",       "basic", "59000", 50.6292, 3.0573, "45 Rue de Béthune, 59000 Lille",        "03-20-55-33-44", "burgerrepublic.fr", False, 18, 1, 15.60, False, 0),
    ("kebab-istanbul-marseille","Kebab Istanbul",       "kebab",        "basic", "13001", 43.2965, 5.3698, "102 Canebière, 13001 Marseille",        "04-91-54-22-11", "",                 False, 14, 1, 11.40, False, 0),
    ("creperie-bretonne-rennes","Crêperie Bretonne",    "crêperie",     "gold",  "35000", 48.1147, -1.6794,"18 Rue Saint-Georges, 35000 Rennes",    "02-99-38-17-63", "creperie-bretonne.fr", True, 33, 2, 16.80, True, 0),
    ("chocolatier-lyonnais",    "Chocolatier Lyonnais", "chocolatier",  "vip",   "69001", 45.7580, 4.8320, "4 Rue du Président Carnot, 69001 Lyon", "04-78-28-44-99", "chocolatier-lyonnais.fr", True, 38, 2, 24.20, True, 0),
    ("tea-palace-toulouse",     "Tea Palace",           "tea salon",    "gold",  "31000", 43.6047, 1.4442, "22 Rue du Taur, 31000 Toulouse",        "05-61-22-88-37", "tea-palace.fr",    False, 21, 1, 13.40, True,  0),
    ("wine-bar-bordeaux",       "Wine Bar Bordeaux",    "wine bar",     "vip",   "33000", 44.8378, -0.5792,"10 Place Saint-Pierre, 33000 Bordeaux", "05-56-44-77-22", "winebar-bdx.fr",   True,  46, 3, 32.70, True,  0),
    ("juice-lab-montpellier",   "Juice Lab",            "juice bar",    "basic", "34000", 43.6108, 3.8767, "5 Rue Foch, 34000 Montpellier",         "04-67-66-33-21", "",                 False, 17, 1, 8.20,  False, 0),
    ("salon-elegance-paris",    "Salon Élégance",       "hair salon",   "gold",  "75016", 48.8646, 2.2769, "55 Avenue Victor Hugo, 75016 Paris",    "01-45-53-22-18", "salon-elegance.fr", True, 29, 2, 58.30, True, 0),
    ("spa-luxe-cannes",         "Spa Luxe",             "spa",          "vip",   "06400", 43.5528, 7.0174, "14 La Croisette, 06400 Cannes",         "04-93-38-72-11", "spaluxe.fr",       True,  36, 2, 89.40, True,  0),
    ("fit-gym-nantes",          "Fit Gym",              "gym",          "gold",  "44000", 47.2184, -1.5536,"33 Cours des 50 Otages, 44000 Nantes",  "02-40-73-12-45", "fitgym.fr",        True,  51, 3, 42.00, True,  0),
    ("yoga-zen-paris",          "Yoga Zen Studio",      "yoga",         "basic", "75011", 48.8566, 2.3801, "88 Rue du Faubourg Saint-Antoine, Paris","01-43-57-81-29","yoga-zen-studio.fr", False, 22, 1, 25.00, True, 0),
    ("dance-floor-toulouse",    "Dance Floor",          "dance",        "basic", "31000", 43.6047, 1.4442, "6 Rue Saint-Rome, 31000 Toulouse",      "05-61-23-77-66", "",                 False, 15, 1, 22.00, False, 0),
    ("librairie-mollat-bdx",    "Librairie Mollat",     "book store",   "gold",  "33000", 44.8411, -0.5761,"15 Rue Vital-Carles, 33000 Bordeaux",   "05-56-56-40-40", "mollat.com",       False, 34, 2, 24.60, True,  0),
    ("fleuriste-rose-paris",    "Fleuriste Rose",       "florist",      "basic", "75005", 48.8462, 2.3444, "7 Rue Mouffetard, 75005 Paris",         "01-45-35-22-48", "",                 False, 19, 1, 35.80, True,  0),
    ("optique-vision-tours",    "Optique Vision",       "optician",     "chain", "37000", 47.3941, 0.6848, "12 Rue Nationale, 37000 Tours",         "02-47-66-15-22", "optique-vision.fr", True,  62, 2, 95.40, True,  2),
]

SECTOR_CAMPAIGN_TEMPLATES = {
    "restaurant":   ("Table d'Hôtes", "Dégustation saisonnière : -20% sur la carte du soir"),
    "pizzeria":     ("Soirée Napolitaine", "Acheté 1 pizza, la 2ème à -50%"),
    "glacier":      ("Happy Summer", "Cornet gratuit pour 5 boules achetées"),
    "brasserie":    ("Happy Hour", "-30% sur les plats entre 17h et 19h"),
    "sushi":        ("Sushi Lover", "Plateau 24 pièces à 19€ au lieu de 28€"),
    "burger":       ("Cheat Day", "Menu burger à 9,90€ le mardi"),
    "kebab":        ("Midi Express", "Menu complet à 8€ de 12h à 14h"),
    "crêperie":     ("Breizh Day", "Galette + crêpe + cidre à 12€"),
    "chocolatier":  ("Pâques à Venir", "-15% sur tous les œufs de Pâques"),
    "tea salon":    ("Afternoon Tea", "Formule thé + pâtisserie à 7,50€"),
    "wine bar":     ("Dégustation", "3 verres + planche à 15€ le jeudi"),
    "juice bar":    ("Detox Week", "Abonnement 5 jus à -25%"),
    "hair salon":   ("Nouveau Look", "Coupe + brushing + soin à 39€"),
    "spa":          ("Rituel Bien-Être", "-20% sur le modelage californien"),
    "gym":          ("Spring Back in Shape", "Mois d'essai à 19€ + bilan offert"),
    "yoga":         ("Pleine Conscience", "Carnet 10 séances à -15%"),
    "dance":        ("Salsa Night", "Cours d'essai offert + carnet à -10%"),
    "book store":   ("Club Lecteurs", "1 livre acheté = 1 marque-page offert"),
    "florist":      ("Bouquet du Mois", "-20% sur les bouquets de saison"),
    "optician":     ("Vision Clarity", "2ème paire à 1€ pour tout achat monture"),
}

REWARD_BY_SECTOR = {
    "restaurant": "Un apéritif offert",
    "pizzeria": "Une pizza margherita offerte",
    "glacier": "Un cornet 2 boules offert",
    "brasserie": "Un café gourmand offert",
    "sushi": "Un plateau 8 pièces offert",
    "burger": "Un menu cheeseburger offert",
    "kebab": "Un sandwich kebab offert",
    "crêperie": "Une crêpe Nutella offerte",
    "chocolatier": "Une boîte 6 pralinés offerte",
    "tea salon": "Un thé + une pâtisserie offerts",
    "wine bar": "Un verre de vin rouge offert",
    "juice bar": "Un smoothie detox offert",
    "hair salon": "Un soin capillaire offert",
    "spa": "Un modelage 20 min offert",
    "gym": "Une semaine d'accès libre",
    "yoga": "Un cours d'essai offert",
    "dance": "Un cours particulier offert",
    "book store": "Un livre à -50%",
    "florist": "Un bouquet saisonnier offert",
    "optician": "Un étui + nettoyage offerts",
}

def seed_extended_tenants():
    """Seed 20 varied tenants with owners, customers, visits, campaigns, card templates.
    Bulk-inserts everything (~8 round-trips instead of ~120) so it stays
    under Vercel's serverless timeout. Idempotent: skips slugs already present."""
    NAMES_POOL = [
        "Antoine Leroy", "Camille Faure", "Nicolas Girard", "Léa Bonnet", "Hugo Lefevre",
        "Chloé Moreau", "Maxime Durand", "Inès Fontaine", "Lucas Blanc", "Sarah Meyer",
        "Paul Robert", "Louise Perrin", "Gabriel Noël", "Alice Chevalier", "Raphaël Bertrand",
        "Manon Garnier", "Jules Perez", "Zoé Lambert", "Arthur Henry", "Juliette Rolland",
        "Théo Roche", "Jade Simon", "Nathan Muller", "Rose Nicolas", "Ethan Carpentier",
        "Lola Bonneau", "Adam Fabre", "Clara Giraud", "Samuel Hubert", "Mia Colin",
        "Tom Vidal", "Elsa Leroux", "Victor Guerin", "Alba Prévost", "Noah Barbier",
        "Eva Renaud", "Louis Picard", "Iris Lecomte", "Baptiste Boulanger", "Lina Aubert",
        "Simon Texier", "Lily Marchal", "Rémi Masson", "Anaëlle Poirier", "Enzo Schmitt",
        "Lisa Klein", "Milo Weiss", "Nora Caron", "Yanis Hamon", "Léna Blanchard",
        "Axel Pasquier", "Maya Gonzalez", "Basile Dupuis", "Tess Richard", "Gaspard Adam",
        "Agathe Vallet", "Élise Roux", "Matteo Gay", "Camille Leconte", "Diane Thibault",
        "Oscar Jacquet", "Salomé Faivre", "Nolan Rey", "Anna Charpentier", "Achille Meunier"
    ]
    # Permitted sources — five channels customers actually arrive through.
    ACQUISITION_SOURCES = ["qr_store", "instagram", "facebook", "tiktok", "website"]
    BIRTHDAY_POOL = [f"{random.randint(1,12):02d}-{random.randint(1,28):02d}" for _ in range(100)]

    now = datetime.now(timezone.utc)

    # One-shot idempotency: pull existing extended slugs in a single query
    all_slugs = [spec[0] for spec in EXTENDED_TENANTS_SPEC]
    existing_slugs = set(
        t["slug"] for t in db.tenants.find({"slug": {"$in": all_slugs}}, {"slug": 1})
    )

    # Hash the shared demo password ONCE (bcrypt is slow on cold serverless)
    shared_owner_hash = hash_password("Demo!2026")

    # Accumulators — one insert_many per collection at the end
    tenants_docs = []
    users_docs = []
    customers_docs = []
    visits_docs = []
    campaigns_docs = []
    card_templates_docs = []

    for idx, spec in enumerate(EXTENDED_TENANTS_SPEC):
        (slug, name, sector, plan, postal, lat, lng, address, phone, website,
         geo_on, target_cust_count, min_visits_any, avg_spend, has_offer, branch_count) = spec

        tenant_id = f"tenant-ext-{idx+1:02d}"

        # Idempotent skip
        if slug in existing_slugs:
            continue

        # Build branches for chain/multi-branch
        branches = []
        if branch_count > 0:
            branches.append({
                "id": f"branch-{slug}-main",
                "name": f"{name} - Centre",
                "address": address,
                "postal_code": postal,
                "phone": phone,
                "is_main": True
            })
            for bi in range(branch_count):
                branches.append({
                    "id": f"branch-{slug}-{bi+1}",
                    "name": f"{name} - Succursale {bi+1}",
                    "address": f"{random.randint(1,99)} Rue {random.choice(['Pasteur','Gambetta','Victor Hugo','Jean Jaurès'])}, {postal}",
                    "postal_code": postal,
                    "phone": phone,
                    "is_main": False
                })

        tenants_docs.append(Tenant(
            id=tenant_id,
            slug=slug,
            name=name,
            plan=plan,
            address=address,
            phone=phone,
            website=website,
            geo_enabled=geo_on,
            geo_radius_meters=500 if geo_on else None,
            geo_cooldown_days=1,
            branches=branches,
            sector=sector,
            campaign_sender_name=name,  # default to business name
            created_at=now - timedelta(days=random.randint(30, 365))
        ).model_dump())

        # Owner user — shared password hash reused across all demo owners
        owner_email = f"owner+{slug}@fidclic.com"
        users_docs.append(UserInDB(
            email=owner_email,
            role="business_owner",
            tenant_id=tenant_id,
            hashed_password=shared_owner_hash
        ).model_dump())

        # Customers — always >= 14 to guarantee rich drill-downs everywhere
        customer_count = max(target_cust_count, 14)
        customers = []
        for ci in range(customer_count):
            # Ensure at least some gold and silver for each tenant
            if ci < max(3, customer_count // 8):
                visits = random.randint(20, 40)
                tier = "gold"
            elif ci < max(7, customer_count // 3):
                visits = random.randint(10, 19)
                tier = "silver"
            else:
                visits = random.randint(max(min_visits_any, 1), 9)
                tier = "bronze"

            spend = round(visits * random.uniform(avg_spend * 0.7, avg_spend * 1.3), 2)
            source = random.choices(
                ACQUISITION_SOURCES,
                # One weight per source — ["qr_store","instagram","facebook","tiktok","website"].
                # "website" was appended to the list without a weight, which made
                # random.choices raise and killed server startup on a fresh DB.
                weights=[5, 4, 3, 2, 2],
                k=1
            )[0]
            pass_issued = random.random() < 0.7 if visits >= 3 else random.random() < 0.3
            last_visit = now - timedelta(days=random.randint(0, 45)) if visits > 0 else None

            customer = Customer(
                id=f"c-{tenant_id}-{ci:03d}",
                tenant_id=tenant_id,
                barcode_id=f"FT-{tenant_id[-4:].upper()}{ci:03d}",
                name=NAMES_POOL[(idx * 7 + ci) % len(NAMES_POOL)],
                email=f"c{ci:03d}@{slug}.test",
                phone=f"06{random.randint(10000000, 99999999)}",
                postal_code=postal,
                birthday=BIRTHDAY_POOL[(idx * 11 + ci) % len(BIRTHDAY_POOL)],
                tier=tier,
                visits=visits,
                total_amount_paid=spend,
                points=visits * 10,
                pass_issued=pass_issued,
                acquisition_source=source,
                last_visit_date=last_visit,
                created_at=now - timedelta(days=random.randint(1, 180))
            )
            customers.append(customer.model_dump())
        customers_docs.extend(customers)

        # Visits — cap per-customer events at 6 to keep the total tractable
        for c in customers:
            num_events = min(c["visits"], random.randint(3, 6))
            for _ in range(num_events):
                vt = now - timedelta(days=random.randint(0, 75), hours=random.randint(7, 20))
                visits_docs.append(Visit(
                    id=str(uuid.uuid4()),
                    tenant_id=tenant_id,
                    customer_id=c["id"],
                    points_awarded=random.choice([10, 15, 20]),
                    amount_paid=round(random.uniform(avg_spend * 0.6, avg_spend * 1.4), 2),
                    visit_time=vt,
                    created_at=vt
                ).model_dump())

        # Campaigns — every tenant gets 2-4 campaigns (mix of sent + draft)
        camp_name, camp_content = SECTOR_CAMPAIGN_TEMPLATES.get(sector, ("Offre Spéciale", "Profitez d'une offre exclusive"))
        targeted = random.randint(10, min(customer_count, 40))
        delivered = int(targeted * random.uniform(0.7, 0.95))
        opens = int(delivered * random.uniform(0.4, 0.8))
        visits_from = int(opens * random.uniform(0.2, 0.5))
        recipient_ids = [c["id"] for c in customers[:targeted]]

        campaigns_docs.extend([
            Campaign(
                id=f"camp-{tenant_id}-1",
                tenant_id=tenant_id,
                name=camp_name,
                status="sent",
                content=camp_content,
                filters={"min_visits": 2},
                sent_at=now - timedelta(days=random.randint(5, 30)),
                targeted_count=targeted,
                delivered_count=delivered,
                opens=opens,
                opens_unique=int(opens * 0.85),
                visits_from_campaign=max(visits_from, 1),
                recipient_ids=recipient_ids,
            ).model_dump(),
            Campaign(
                id=f"camp-{tenant_id}-2",
                tenant_id=tenant_id,
                name=f"Fidélité {name}",
                status="sent",
                content=f"Nouveau palier atteint chez {name} ! Récompense offerte.",
                filters={"tier": "gold"},
                sent_at=now - timedelta(days=random.randint(40, 70)),
                targeted_count=max(targeted // 3, 3),
                delivered_count=max(delivered // 3, 2),
                opens=max(opens // 3, 1),
                opens_unique=max(opens // 3, 1),
                visits_from_campaign=max(visits_from // 2, 1),
                recipient_ids=recipient_ids[: max(targeted // 3, 3)],
            ).model_dump(),
            Campaign(
                id=f"camp-{tenant_id}-3",
                tenant_id=tenant_id,
                name=f"Relance {sector.capitalize()}",
                status="draft",
                content="Campagne de relance clients inactifs.",
                filters={"min_visits": 1},
            ).model_dump(),
        ])

        # Card template with active offer (Captain-Wallet-style richness)
        sector_palette = {
            "restaurant":  ("#8B4513", "#FFF8DC", "#FFFFFF", "#D2691E"),
            "pizzeria":    ("#C41E3A", "#FEF6E4", "#FFFFFF", "#FFC857"),
            "glacier":     ("#EF5DA8", "#FFF0F7", "#FFFFFF", "#A8DADC"),
            "brasserie":   ("#4A5D23", "#F3EFE7", "#FFFFFF", "#E3A869"),
            "sushi":       ("#0F1020", "#FFFFFF", "#FFFFFF", "#E63946"),
            "burger":      ("#E63946", "#FFF8E7", "#FFFFFF", "#FFC300"),
            "kebab":       ("#A44A3F", "#FFF8E7", "#FFFFFF", "#F1A208"),
            "crêperie":    ("#E8A87C", "#FFFFFF", "#1C1917", "#C38D9E"),
            "chocolatier": ("#3E1F11", "#F5E0C3", "#FFFFFF", "#C58F4A"),
            "tea salon":   ("#7B9B59", "#FAF3E0", "#FFFFFF", "#D1A8A8"),
            "wine bar":    ("#5D2838", "#F6E3C9", "#FFFFFF", "#C9AE88"),
            "juice bar":   ("#2FAF68", "#F6FFF6", "#FFFFFF", "#F5D547"),
            "hair salon":  ("#1C1917", "#FAF3E0", "#FFFFFF", "#D4A574"),
            "spa":         ("#89B0AE", "#FFFFFF", "#1C1917", "#E0C1B3"),
            "gym":         ("#0F1020", "#FFFFFF", "#FFFFFF", "#FF6B35"),
            "yoga":        ("#A8C686", "#FDFBF7", "#1C1917", "#F9C784"),
            "dance":       ("#6A0572", "#FFF8FC", "#FFFFFF", "#F15BB5"),
            "book store":  ("#264653", "#FAF3E0", "#FFFFFF", "#E9C46A"),
            "florist":     ("#FF6B9D", "#FFF8FC", "#FFFFFF", "#95D5B2"),
            "optician":    ("#1E3A8A", "#F0F6FF", "#FFFFFF", "#F59E0B"),
        }.get(sector, ("#B85C38", "#1C1917", "#FFFFFF", "#D4A574"))
        primary, secondary, text_c, accent = sector_palette

        card_template = CardTemplate(
            tenant_id=tenant_id,
            logo_url=f"https://dummyimage.com/120x120/{primary.lstrip('#')}/{text_c.lstrip('#')}&text={name[:1]}",
            active_offer_title=camp_name,
            active_offer_description=camp_content,
            active_offer_active=has_offer,
            design_mode="hexagon_stamps",
            points_per_visit=10,
            visits_per_stamp=1,
            reward_threshold_stamps=random.choice([8, 10, 12]),
            reward_description=REWARD_BY_SECTOR.get(sector, "Une récompense fidélité"),
            notify_before_reward=1,
            bronze_design=TierDesign(
                primary_color=primary, secondary_color=secondary, text_color=text_c,
                accent_color=accent, font_family="Inter", gradient_direction="135deg"
            ),
            silver_design=TierDesign(
                primary_color="#A0A0A0", secondary_color=secondary, text_color="#FFFFFF",
                accent_color="#C0C0C0", font_family="Inter", gradient_direction="135deg"
            ),
            gold_design=TierDesign(
                primary_color="#D4A574", secondary_color=secondary, text_color="#FFFFFF",
                accent_color="#FFD700", font_family="Inter", gradient_direction="135deg"
            ),
            show_customer_name=True,
            show_customer_birthday=True,
            show_points=True,
            show_progress_meter=True,
        )
        card_templates_docs.append(card_template.model_dump())

    # Final bulk insert — one round-trip per collection
    if tenants_docs:
        db.tenants.insert_many(tenants_docs)
    if users_docs:
        db.users.insert_many(users_docs)
    if customers_docs:
        db.customers.insert_many(customers_docs)
    if visits_docs:
        db.visits.insert_many(visits_docs)
    if campaigns_docs:
        db.campaigns.insert_many(campaigns_docs)
    if card_templates_docs:
        db.card_templates.insert_many(card_templates_docs)


# Demo seed. On Vercel (production AND previews — they share one database)
# it no longer runs by itself (2026-10-01): it cost ~40 database calls on
# every cold start, and it deleted and re-created the test customer
# « Akshansh » and their visits each time, resetting that card. The demo
# accounts and data it created stay in the database. FORCE_SEED=1 runs it
# again on Vercel (e.g. to bring back a deleted demo account); DISABLE_SEED=1
# turns it off anywhere. Local runs keep seeding as before.
_ON_VERCEL = bool(os.environ.get("VERCEL"))
SEED_DISABLED = os.environ.get("DISABLE_SEED", "") == "1" or (_ON_VERCEL and os.environ.get("FORCE_SEED", "") != "1")
_seeded = False
_seed_error = None

@app.middleware("http")
async def platform_journal(request: Request, call_next):
    """Journal d'activité: a change made by FidClic's team (the guards set
    request.state.platform_actor) that wrote no audit row of its own gets an
    automatic one — method, path, and whether it went through."""
    box = {"done": False}
    token = _REQ_AUDIT.set(box)
    try:
        response = await call_next(request)
    finally:
        _REQ_AUDIT.reset(token)
    actor = getattr(request.state, "platform_actor", None)
    if actor and request.method not in ("GET", "HEAD", "OPTIONS") and not box["done"]:
        log_audit("platform.request", actor=actor, actor_type="user", request=request,
                  meta={"method": request.method, "path": request.url.path, "status": response.status_code})
    return response


# Résilié (user, 2026-10-01): the customers' cards of a business that left
# FidClic stop working — card page, wallet passes and updates, joining. A
# customer can still read or erase their own data (RGPD).
_CARD_OPEN = re.compile(r"^/api/card/[^/]+/(my-data|forget-me)$")


@app.middleware("http")
async def closed_program(request: Request, call_next):
    path = request.url.path
    if not path.startswith(("/api/card/", "/api/manifest/", "/api/join/", "/api/join-form/", "/api/passes/v1/passes/")):
        return await call_next(request)
    try:
        from features import admin_commerces as _AC
        closed = _AC.closed_programs()
    except Exception:
        return await call_next(request)
    if not closed["ids"] or _CARD_OPEN.match(path) or (request.method == "DELETE" and path.count("/") == 3):
        return await call_next(request)
    parts = path.split("/")
    tenant_id = None
    if parts[2] in ("join", "join-form"):
        if len(parts) > 3 and parts[3] in closed["slugs"]:
            tenant_id = "closed"
    else:
        key = parts[-1] if parts[2] == "passes" else (parts[3] if len(parts) > 3 else "")
        c = db.customers.find_one({"barcode_id": key}, {"_id": 0, "tenant_id": 1}) if key else None
        tenant_id = (c or {}).get("tenant_id")
    if tenant_id == "closed" or tenant_id in closed["ids"]:
        from fastapi.responses import JSONResponse
        # no-store: a 410 is cacheable by default — after « Annuler la
        # résiliation » the card must open again at once.
        return JSONResponse(status_code=410, content={"detail": "Ce programme de fidélité n'est plus disponible.", "code": "PROGRAM_CLOSED"},
                            headers={"Cache-Control": "no-store"})
    return await call_next(request)


@app.middleware("http")
async def plan_guard(request: Request, call_next):
    """Super admin › Plan Limits: an owner call into a section the business's
    plan does not include answers 403 PLAN_FEATURE_DISABLED; AI calls count
    against the plan (features/plan_limits.py)."""
    if not request.url.path.startswith("/api/owner/"):
        return await call_next(request)
    try:
        from features.plan_limits import guard
    except Exception:
        return await call_next(request)
    return await guard(request, call_next)


@app.middleware("http")
async def ensure_seed_data(request: Request, call_next):
    global _seeded, _seed_error
    if SEED_DISABLED:
        _seeded = True
    if not _seeded:
        try:
            mock_seed_data()
            _seeded = True
            _seed_error = None
        except Exception as e:
            _seed_error = str(e)
            _seeded = True  # Don't retry every request
            import traceback
            traceback.print_exc()
    response = await call_next(request)
    return response

@app.on_event("startup")
async def startup_event():
    if SEED_DISABLED:
        return
    try:
        mock_seed_data()
    except Exception as e:
        import traceback
        traceback.print_exc()

# The open till keeps the server awake (user, 2026-11-20: the page after a
# scan was sometimes slow — a cold server takes 1–3 s). Nothing read, nothing
# answered, never the database (Atlas M0: 500 connections at most).
@app.get("/api/warm", status_code=204)
def warm():
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


# Health check endpoint for debugging
_HEALTH_NO_CACHE = {"Cache-Control": "no-store"}


@app.post("/api/csp-report", status_code=204)
async def csp_report(request: Request):
    """The browser tells us what the pages' CSP blocked (services/security_headers):
    printed in the function's logs, nothing stored, at most 8 KB read."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > 8192:
            return Response(status_code=413)
    try:
        rep = (json.loads(body or b"{}") or {}).get("csp-report") or {}
        print("csp-report:", json.dumps({k: str(rep.get(k))[:200] for k in
                                          ("document-uri", "violated-directive", "blocked-uri", "source-file", "line-number")})[:900])
    except Exception:
        pass
    return Response(status_code=204)


@app.get("/api/health")
def health_check():
    # Public, read every 5 minutes by the uptime check (.github/workflows/
    # uptime.yml). One « ping »: the same tiny cost with 50 cards or 5 million
    # (it used to count three whole collections on every call). It says
    # nothing else: once it listed every user's e-mail, then counts of users /
    # shops / cards (business figures), and when the database was down the
    # driver's text, which named the cluster host. The reason goes to the
    # server log only. Never cached: a stale « ok » must not hide an outage.
    try:
        db.command("ping")
    except Exception as e:
        import logging
        logging.getLogger("fidclic.db").warning("health: database unreachable: %s: %s", type(e).__name__, str(e)[:300])
        return _JSONResponse(status_code=503, content={"status": "error", "code": "db_unavailable"},
                             headers={"Retry-After": "30", **_HEALTH_NO_CACHE})
    return _JSONResponse(content={"status": "ok"}, headers=_HEALTH_NO_CACHE)

# ═══════════════════════════════════════════════════════════════════════
# SUPPORT INBOX — businesses send queries from inside the dashboard
# ───────────────────────────────────────────────────────────────────────
# Every submission is:
#   1. Always stored in `support_tickets` collection (so nothing is
#      lost even if email delivery fails).
#   2. Forwarded to SUPPORT_RECIPIENT_EMAIL via the first configured
#      delivery channel. We try in order:
#        a. SMTP (most reliable)        → set SUPPORT_SMTP_USER + SUPPORT_SMTP_PASS
#        b. Resend (modern transactional) → set RESEND_API_KEY
#        c. Formsubmit.co (no signup)    → automatic fallback, but the
#           free tier requires the recipient inbox to activate by
#           clicking a link in an activation email Formsubmit sends.
#           Gmail spam filters sometimes eat that activation email,
#           which is why SMTP / Resend is preferred.
#
# Configure SMTP via Vercel env vars to make this just work:
#    SUPPORT_SMTP_HOST = smtp.gmail.com    (default)
#    SUPPORT_SMTP_PORT = 587               (default)
#    SUPPORT_SMTP_USER = <your gmail>
#    SUPPORT_SMTP_PASS = <16-char App Password from
#                         Google Account → Security → App passwords>
# ═══════════════════════════════════════════════════════════════════════

SUPPORT_RECIPIENT_EMAIL = os.getenv("SUPPORT_RECIPIENT_EMAIL", "shuklaakshansh38@gmail.com")


def _support_to() -> str:
    """The support inbox — Super admin › Paramètres › Plateforme first (2026-11-11)."""
    try:
        from features import platform_config as _PC
        return _PC.support_recipient()
    except Exception:                                    # noqa: BLE001
        return SUPPORT_RECIPIENT_EMAIL


def _support_email_html(subject: str, message: str, ticket: dict) -> str:
    """Render the support ticket as a branded HTML email body."""
    safe_msg = (message or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
    safe_sub = (subject or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f"""
<div style="font-family:'Manrope',Arial,sans-serif;max-width:600px;margin:0 auto;background:#FBF7EE;padding:24px;color:#1C1917;">
  <div style="background:#FFFFFF;border-radius:12px;padding:24px;border:1px solid #E8DEC8;">
    <div style="border-bottom:2px solid #6B2E5A;padding-bottom:10px;margin-bottom:18px;">
      <p style="margin:0;font-size:11px;letter-spacing:.18em;color:#6B2E5A;text-transform:uppercase;font-weight:600;">FidClic · Support</p>
      <h2 style="margin:6px 0 0;font-size:18px;color:#1C1917;">New support query</h2>
    </div>
    <table style="width:100%;font-size:13px;color:#57534E;margin-bottom:14px;">
      <tr><td style="padding:3px 0;color:#8B8680;width:110px;">From</td><td style="padding:3px 0;color:#1C1917;">{ticket.get('from_email') or '(not provided)'}</td></tr>
      <tr><td style="padding:3px 0;color:#8B8680;">Tenant</td><td style="padding:3px 0;color:#1C1917;">{ticket.get('tenant_slug') or '(unknown)'}</td></tr>
      <tr><td style="padding:3px 0;color:#8B8680;">Submitted</td><td style="padding:3px 0;color:#1C1917;">{ticket['created_at'].isoformat()}</td></tr>
      <tr><td style="padding:3px 0;color:#8B8680;">Ticket ID</td><td style="padding:3px 0;color:#1C1917;font-family:'JetBrains Mono',monospace;font-size:11px;">{ticket['id']}</td></tr>
    </table>
    <div style="background:#FBF7EE;border-left:3px solid #C9A227;padding:14px 16px;border-radius:6px;margin-bottom:14px;">
      <p style="margin:0 0 6px;font-size:11px;letter-spacing:.1em;color:#8B8680;text-transform:uppercase;">Subject</p>
      <p style="margin:0;font-size:15px;color:#1C1917;font-weight:600;">{safe_sub}</p>
    </div>
    <div>
      <p style="margin:0 0 8px;font-size:11px;letter-spacing:.1em;color:#8B8680;text-transform:uppercase;">Message</p>
      <p style="margin:0;font-size:14px;color:#1C1917;line-height:1.55;white-space:pre-wrap;">{safe_msg}</p>
    </div>
    <p style="margin:18px 0 0;padding-top:12px;border-top:1px solid #ECE3D2;font-size:11px;color:#8B8680;">
      Reply directly to this email to respond to the business.
    </p>
  </div>
</div>"""


def _support_send_smtp(subject: str, message: str, ticket: dict) -> tuple[bool, str | None]:
    """Send the ticket via SMTP. Returns (sent, error_or_none).
    Reads SUPPORT_SMTP_HOST/PORT/USER/PASS from env. Returns (False,
    'not_configured') if env vars missing — caller can fall through."""
    smtp_user = os.getenv("SUPPORT_SMTP_USER", "").strip()
    smtp_pass = os.getenv("SUPPORT_SMTP_PASS", "").strip()
    if not smtp_user or not smtp_pass:
        return (False, "not_configured")
    smtp_host = os.getenv("SUPPORT_SMTP_HOST", "smtp.gmail.com").strip()
    smtp_port = int(os.getenv("SUPPORT_SMTP_PORT", "587"))
    smtp_from = os.getenv("SUPPORT_SMTP_FROM", smtp_user).strip()

    try:
        import smtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        from email.utils import formataddr

        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"[FidClic Support] {subject}"
        msg["From"]    = formataddr(("FidClic Support", smtp_from))
        msg["To"]      = _support_to()
        # Set Reply-To to the business's email so support can hit reply.
        reply_to = ticket.get("from_email") or smtp_from
        msg["Reply-To"] = reply_to

        # Plain-text fallback for clients that block HTML.
        plain = (
            f"New FidClic support query\n\n"
            f"From: {ticket.get('from_email') or '(not provided)'}\n"
            f"Tenant: {ticket.get('tenant_slug') or '(unknown)'}\n"
            f"Submitted: {ticket['created_at'].isoformat()}\n"
            f"Ticket ID: {ticket['id']}\n\n"
            f"Subject: {subject}\n\n"
            f"{message}\n"
        )
        msg.attach(MIMEText(plain, "plain", "utf-8"))
        msg.attach(MIMEText(_support_email_html(subject, message, ticket), "html", "utf-8"))

        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as srv:
            srv.ehlo()
            srv.starttls()
            srv.ehlo()
            srv.login(smtp_user, smtp_pass)
            srv.send_message(msg)
        return (True, None)
    except Exception as e:
        return (False, f"smtp_error: {type(e).__name__}: {e}")


def _support_send_resend(subject: str, message: str, ticket: dict) -> tuple[bool, str | None]:
    """Send the ticket via Resend API. Returns (sent, error_or_none).
    Returns (False, 'not_configured') if RESEND_API_KEY missing."""
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    if not api_key:
        return (False, "not_configured")
    from_addr = os.getenv("RESEND_FROM", "FidClic Support <onboarding@resend.dev>").strip()
    try:
        import requests as _req
        reply_to = ticket.get("from_email") or None
        body = {
            "from":     from_addr,
            "to":       [_support_to()],
            "subject":  f"[FidClic Support] {subject}",
            "html":     _support_email_html(subject, message, ticket),
        }
        if reply_to:
            body["reply_to"] = reply_to
        r = _req.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=body,
            timeout=15,
        )
        if r.status_code in (200, 201, 202):
            return (True, None)
        return (False, f"resend_error: status={r.status_code} body={r.text[:200]}")
    except Exception as e:
        return (False, f"resend_error: {type(e).__name__}: {e}")


def _support_send_formsubmit(subject: str, message: str, ticket: dict) -> tuple[bool, str | None]:
    """Fallback delivery via Formsubmit.co. Requires the recipient
    inbox to activate first by clicking a link in an activation email
    Formsubmit sends — Gmail spam filters sometimes eat that, which
    is why SMTP / Resend is preferred."""
    try:
        import requests as _req
        fs_payload = {
            "_subject":     f"[FidClic Support] {subject}",
            "_template":    "table",
            "_captcha":     "false",
            "_replyto":     ticket.get("from_email") or "no-reply@fidclic.com",
            "from_email":   ticket.get("from_email") or "no-reply@fidclic.com",
            "tenant_slug":  ticket.get("tenant_slug") or "(unknown)",
            "subject":      subject,
            "message":      message,
            "ticket_id":    ticket["id"],
            "submitted_at": ticket["created_at"].isoformat(),
        }
        r = _req.post(
            f"https://formsubmit.co/ajax/{_support_to()}",
            json=fs_payload,
            timeout=10,
        )
        try:
            ok = (r.status_code == 200) and (r.json().get("success") in (True, "true", "True"))
        except Exception:
            ok = False
        if ok:
            return (True, None)
        return (False, f"formsubmit_error: status={r.status_code} body={r.text[:200]}")
    except Exception as e:
        return (False, f"formsubmit_error: {type(e).__name__}: {e}")


class SupportTicketIn(BaseModel):
    subject: str
    message: str
    from_email: Optional[str] = None
    from_name:  Optional[str] = None
    tenant_slug: Optional[str] = None


async def _form_sender(request: Request) -> Optional[TokenData]:
    """The signed-in shop account that sends the form, or None. Same accounts
    as « Mes demandes »; a missing, broken or refused sign-in is simply no
    sign-in here — the form stays open to everyone."""
    from features import support_center as SC
    try:
        who = await get_current_user_data(request)
        who = await require_role(SC.MERCHANT)(request=request, token_data=who)
    except HTTPException:
        return None
    return who if who.tenant_id else None


@app.post("/api/support/contact")
def submit_support_ticket(payload: SupportTicketIn, request: Request = None,
                          sender: Optional[TokenData] = Depends(_form_sender)):
    """The contact form (older entry point, no sign-in needed). Since the
    « Centre de support » (2026-10-01) it opens a conversation like the
    merchant's « Mes demandes » form: stored first, then FidClic's mailbox
    is told (features/support_center.py).

    The shop comes from the sign-in only (user, 2026-12-26). It used to be read
    from the e-mail or slug typed in the form, so anyone could write to FidClic
    as any shop, and the message showed in that shop's « Mes demandes »."""
    from features import login_guard as _LG, support_center as SC
    one_line = lambda v: re.sub(r"[\x00-\x1f\x7f]+", " ", v or "").strip()      # noqa: E731 — these end in e-mail headers
    subject = one_line(payload.subject)
    message = (payload.message or "").strip()
    if not subject:
        raise HTTPException(status_code=400, detail="Subject is required.")
    if not message:
        raise HTTPException(status_code=400, detail="Message is required.")
    if len(subject) > 200:
        raise HTTPException(status_code=400, detail="Subject is too long (max 200 chars).")
    if len(message) > 5000:
        raise HTTPException(status_code=400, detail="Message is too long (max 5000 chars).")
    if sender:
        email, name, tenant_id = sender.email, one_line(payload.from_name)[:120] or None, sender.tenant_id
    else:
        email, name, tenant_id = (payload.from_email or "").strip() or None, one_line(payload.from_name) or None, None
        if email and (len(email) > 254 or not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+", email)):
            raise HTTPException(status_code=400, detail="Adresse e-mail invalide.")
        if name and len(name) > 120:
            raise HTTPException(status_code=400, detail="Nom trop long (120 caractères maximum).")
    _LG.claim_contact(_client_ip(request))          # last: a refused message costs none of the 5
    ticket = SC.new_ticket(tenant_id=tenant_id, subject=subject, body=message, author_type="merchant", author_email=email,
                           author_name=name or email, source="formulaire", from_email=email, from_name=name,
                           verified=bool(sender))
    return {"ok": True, "ticket_id": ticket["id"], "delivered": True}


# ═══════════════════════════════════════════════════════════════════════
# PUSH-RECOVERY — keeping the notification loop alive
# ───────────────────────────────────────────────────────────────────────
# Three endpoints powering the 3 nudge strategies:
#   1. /api/owner/notifications/subscription-stats — KPI tile + filter
#   2. /api/owner/notifications/re-enablement — SMS campaign to non-subs
#   3. (notification-status on /api/card/{bc}/... lives in
#       push_subscriptions.py for the in-card banner)
# ═══════════════════════════════════════════════════════════════════════

@app.get("/api/owner/notifications/subscription-stats")
def notification_subscription_stats(token_data=Depends(require_role(["business_owner", "manager"]))):
    """Counts of subscribed vs not-subscribed customers for this tenant.
    Powers the 'Notification Enabled %' KPI tile and the Customers page filter."""
    t_id = token_data.tenant_id
    total = db.customers.count_documents({"tenant_id": t_id})
    if total == 0:
        return {"total": 0, "subscribed": 0, "not_subscribed": 0, "subscribed_pct": 0}
    # Get distinct customer_ids that have at least one push subscription.
    subscribed_ids = set()
    try:
        cursor = db.push_subscriptions.find({"tenant_id": t_id}, {"customer_id": 1})
        for s in cursor:
            cid = s.get("customer_id")
            if cid:
                subscribed_ids.add(cid)
    except Exception:
        pass
    subscribed = len(subscribed_ids)
    not_subscribed = max(0, total - subscribed)
    return {
        "total": total,
        "subscribed": subscribed,
        "not_subscribed": not_subscribed,
        "subscribed_pct": round((subscribed / total) * 100, 1) if total else 0,
    }


@app.get("/api/owner/notifications/subscription-map")
def notification_subscription_map(token_data=Depends(require_role(["business_owner", "manager"]))):
    """Returns {customer_id: True} for every customer in this tenant that
    has at least one active push subscription. Used by the CustomersPage
    filter to surface "Sans push" (not subscribed) segment quickly."""
    t_id = token_data.tenant_id
    out = {}
    try:
        cursor = db.push_subscriptions.find({"tenant_id": t_id}, {"customer_id": 1})
        for s in cursor:
            cid = s.get("customer_id")
            if cid:
                out[cid] = True
    except Exception:
        pass
    return {"map": out, "count": len(out)}


class ReEnablementRequest(BaseModel):
    message: Optional[str] = None  # Defaults to platform template if not set


@app.post("/api/owner/notifications/re-enablement")
def send_re_enablement_sms(
    req: ReEnablementRequest,
    token_data=Depends(require_role(["business_owner"])),
):
    """Sends an SMS to all customers without an active push subscription,
    encouraging them to enable notifications by re-opening their card.
    Returns counts so the frontend can show the result."""
    from services.sms import send_sms, is_configured as sms_configured
    if not sms_configured():
        raise HTTPException(status_code=400, detail="SMS not configured (Twilio env vars missing).")

    t_id = token_data.tenant_id
    tenant_doc = db.tenants.find_one({"id": t_id}) or {}
    biz_name = tenant_doc.get("name") or "votre boutique"
    slug = tenant_doc.get("slug") or ""
    # Build the URL the SMS will deep-link to. The card page reads the
    # `?notify=1` param and auto-triggers the notification permission flow.
    base = os.getenv("PUBLIC_APP_URL", "").rstrip("/") or "https://app.fidclic.com"

    # Find subscribed customer IDs (to exclude) and the rest of customers.
    subscribed_ids = set()
    try:
        for s in db.push_subscriptions.find({"tenant_id": t_id}, {"customer_id": 1}):
            cid = s.get("customer_id")
            if cid:
                subscribed_ids.add(cid)
    except Exception:
        pass
    candidates = list(db.customers.find(
        {"tenant_id": t_id, "id": {"$nin": list(subscribed_ids)}, **_CS_NOT_PAUSED},
        {"id": 1, "name": 1, "phone": 1, "barcode_id": 1},
    ))

    default_body = (
        f"Bonjour, {biz_name} a des offres exclusives pour vous, "
        "envoyées par notification. Activez-les en ouvrant votre carte: "
    )
    body_prefix = (req.message or default_body).strip()

    sent = 0
    skipped_no_phone = 0
    failed = []
    for c in candidates:
        phone = (c.get("phone") or "").strip()
        if not phone:
            skipped_no_phone += 1
            continue
        link = _card_owner.owner_url(base, c.get('barcode_id', ''), query={"notify": 1})
        body = f"{body_prefix} {link}"
        result = send_sms(phone, body)
        if result.get("sent"):
            sent += 1
        else:
            failed.append({"customer_id": c["id"], "error": result.get("error", "unknown")})

    # Estimated cost (informational).
    estimated_cost_eur = round(sent * 0.06, 2)
    return {
        "targeted": len(candidates),
        "sent": sent,
        "skipped_no_phone": skipped_no_phone,
        "failed_count": len(failed),
        "estimated_cost_eur": estimated_cost_eur,
    }


@app.post("/api/reset-seed")
def reset_and_reseed(token_data: TokenData = Depends(require_role(["super_admin"]))):
    """Drop all collections and re-seed fresh data. Use for demo resets.

    Security (2026-10-01): this was open to anyone without signing in and
    wiped every account, business, customer and visit. It now needs a super
    admin, and never runs on Vercel (production and previews share the real
    database) — only on a local copy."""
    global _seeded
    if _ON_VERCEL:
        raise HTTPException(status_code=403, detail="La réinitialisation n'est possible que sur une copie locale.")
    try:
        db.users.delete_many({})
        db.tenants.delete_many({})
        db.customers.delete_many({})
        db.visits.delete_many({})
        db.campaigns.delete_many({})
        db.card_templates.delete_many({})
        db.ai_queries.delete_many({})
        _seeded = False
        mock_seed_data()
        _seeded = True
        return {"status": "ok", "message": "Database reset and re-seeded successfully"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

# ========================
# AUTH ENDPOINTS
# ========================

# ============================================================
# SESSION HELPER — one place that turns a user document into a logged-in
# browser. Used by password login, self-serve register (auto-login) and
# the Google / Apple flows in features/oauth.py, so the cookie flags and
# the JWT claims can never drift between entry points.
# ============================================================
TERMS_VERSION = os.environ.get("TERMS_VERSION", "2026-09")


def _issue_session(response: Response, user: Dict[str, Any], request: Request = None) -> Dict[str, Any]:
    # One session per login — listed, and closable, on Paramètres › Sécurité.
    sid = None
    try:
        from features import security_page as _SEC
        sid = _SEC.open_session(user, request)
        s = db.user_sessions.find_one({"sid": sid}, {"_id": 0}) or {}
        where = ", ".join(x for x in (s.get("city"), s.get("country")) if x)
        db.audit_logs.update_one(
            {"actor": user["email"], "action": {"$in": ["auth.login", "auth.oauth_login", "auth.register"]},
             "meta.sid": {"$exists": False}, "ts": {"$gte": datetime.now(timezone.utc) - timedelta(minutes=2)}},
            {"$set": {"meta.sid": sid, "meta.browser": s.get("browser"), "meta.os": s.get("os"), "meta.place": where}})
    except Exception as _e:
        print(f"session not recorded (non-fatal): {_e}")
    # A shop the super admin created: the login itself says « CGU pending »,
    # so its owner is blocked from the first request, whatever the 30 s list
    # of flagged owners (features/onboarding.terms_pending) still holds.
    access_token = create_access_token(
        data={"sub": user["email"], "role": user["role"], "tenant_id": user.get("tenant_id"),
              **({"sid": sid} if sid else {}),
              **({"terms": 1} if user.get("must_accept_terms") and not user.get("terms_accepted_at") else {})}
    )
    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        expires=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        samesite="lax",
        secure=True,
        path="/",
    )
    # "Dernière connexion" on Paramètres › Équipe & accès.
    try:
        db.users.update_one({"email": user["email"]}, {"$set": {"last_login_at": datetime.now(timezone.utc)}})
    except Exception:
        pass
    tenant = db.tenants.find_one({"id": user.get("tenant_id")}) if user.get("tenant_id") else None
    return {
        "access_token": access_token,
        "role": user["role"],
        "tenant_id": user.get("tenant_id"),
        "onboarding_status": (tenant or {}).get("onboarding_status", "done"),
    }


def _unique_slug(name: str, tenant_id: Optional[str] = None) -> str:
    """The join-link slug of a new (or renamed-at-step-2) business, claimed
    for `tenant_id` so two businesses made at the same moment never share it
    (services/slug_claims.py). One read of the slugs already used with this
    base, not one read per number (the 300th « Café du Centre » took 1.2 s)."""
    # Strip accents first ("Café Lumière" → "cafe-lumiere", not "caf-lumi-re"):
    # the slug is the customer-facing /join/<slug> URL and most shops are French.
    import unicodedata
    from services import slug_claims
    tenant_id = tenant_id or f"pending-{uuid.uuid4().hex}"
    ascii_name = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    raw_slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-") or "shop"
    pattern = f"^{re.escape(raw_slug)}(-[0-9]+)?$"
    taken = set()
    # A name another shop had before a rename still points at that shop.
    for t in db.tenants.find({"id": {"$ne": tenant_id}, "$or": [{"slug": {"$regex": pattern}}, {"previous_slugs": {"$regex": pattern}}]},
                             {"_id": 0, "slug": 1, "previous_slugs": 1}):
        taken.add(t.get("slug"))
        taken.update(p for p in (t.get("previous_slugs") or []) if re.match(pattern, p or ""))
    taken.update(c["_id"] for c in db.slug_claims.find({"_id": {"$regex": pattern}}, {"tenant_id": 1}) if c.get("tenant_id") != tenant_id)
    n = 1
    while True:
        slug = raw_slug if n == 1 else f"{raw_slug}-{n}"
        n += 1
        if slug in taken:
            continue
        if slug_claims.claim(db, slug, tenant_id):
            return slug
        taken.add(slug)


def _signup_verification_required() -> bool:
    try:
        from features.signup_verify import verification_required
        return verification_required()
    except Exception:
        return False


def _start_trial(tenant_doc: Dict[str, Any], plan: str = "silver") -> None:
    """Stamp the trial fields on a tenant document (in place). Called when the
    sign-up reaches the plan step — that is the moment the 30 days start,
    not the moment the personal account was created."""
    trial_days = int(get_plan_features(plan).get("trial_duration_days", 30))
    now_utc = datetime.now(timezone.utc)
    tenant_doc["subscription_status"] = "trialing"
    tenant_doc["trial_started_at"] = now_utc
    tenant_doc["trial_duration_days"] = trial_days
    tenant_doc["trial_ends_at"] = now_utc + timedelta(days=trial_days)


def _known_sector(v) -> Optional[str]:
    """Only a sector of the list is saved at sign-up: the field fed the CSV
    exports and the AI prompts as typed (audit 2026-10-29)."""
    from features.onboarding import SECTORS
    return v if isinstance(v, str) and v in SECTORS else None


@app.post("/api/auth/register")
def register(payload: Dict[str, Any], response: Response, request: Request = None):
    """Self-serve registration — STEP 1 of the onboarding (personal account).

    New flow (app.fidclic.com/register):
      first_name, last_name, email, phone, password, accepted_terms=true
      → user + a tenant STUB with onboarding_status="company", is_active=False
        (a hidden draft). The trial does NOT start yet: it starts on the plan
        step, /api/onboarding/start-trial (features/onboarding.py).
      → the response carries a session (cookie + token) so the browser goes
        straight to /onboarding/entreprise without a second login round-trip.

    Legacy flow (kept so old clients / tests keep working): a payload with
    `business_name` creates a fully onboarded tenant with the trial started,
    exactly as before.
    """
    email = (payload.get("email") or "").strip().lower()
    password = payload.get("password") or ""
    role = (payload.get("role") or "business_owner").strip()
    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password are required")
    # S3 — password policy. Enforced server-side because the browser can be
    # bypassed, and this account will eventually hold financial data.
    from services import password_policy
    password_policy.assert_valid(password)
    # A real address (user, 2026-10-05): shape, typos, throwaway domains and
    # a domain that receives mail (services/email_check.py).
    if role == "business_owner":
        from services import email_check
        verdict = email_check.check(email)
        if not verdict["ok"]:
            raise HTTPException(status_code=400, detail=verdict["reason"])
    existing = db.users.find_one({"email": email})
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")
    # Only customers and business_owners can self-register.
    if role not in ("customer", "business_owner"):
        raise HTTPException(status_code=403, detail="This role cannot self-register")
    if role == "business_owner":
        # Super admin › Paramètres › Plateforme: sign-ups can be closed (2026-11-11)
        from features import platform_config as _PC
        _PC.assert_signups_open()

    first_name = (payload.get("first_name") or "").strip()
    last_name = (payload.get("last_name") or "").strip()
    legacy = bool((payload.get("business_name") or "").strip())
    if not legacy and role == "business_owner":
        if not first_name or not last_name:
            raise HTTPException(status_code=400, detail="Prénom et nom sont requis")
        if not payload.get("accepted_terms"):
            raise HTTPException(
                status_code=400,
                detail="Vous devez accepter les Conditions Générales, la Politique de Confidentialité et le DPA",
            )
        # The owner's phone, the same rule as every form (user, 2026-10-09):
        # digits only, France 0 + 9 digits, abroad « + » and a listed code.
        from services import customer_fields as _CF
        payload["phone"] = _CF.phone(payload.get("phone"))

    now_utc = datetime.now(timezone.utc)
    tenant_id = None
    if role == "business_owner":
        tenant_id = str(uuid.uuid4())
        if legacy:
            biz_name = payload["business_name"].strip()
        else:
            # Placeholder until step 2 — never shown as-is because the UI
            # keeps the owner on /onboarding/entreprise until it is replaced.
            biz_name = f"{first_name} {last_name}".strip() or email.split("@")[0]
        t = Tenant(
            id=tenant_id,
            slug=_unique_slug(biz_name, tenant_id),
            name=biz_name,
            plan="silver",
            sector=_known_sector(payload.get("sector")),
            phone=(payload.get("phone") or ""),
            address="",
            # "verify": the e-mail/SMS code comes first (features/signup_verify.py)
            # — unless no channel is configured, then straight to the company step.
            onboarding_status="done" if legacy else ("verify" if _signup_verification_required() else "company"),
        )
        tenant_doc = t.model_dump()
        if legacy:
            _start_trial(tenant_doc, "silver")
        else:
            tenant_doc["subscription_status"] = "onboarding"
            # A hidden draft until the plan step: every super-admin list and
            # count, and every cron, skips is_active=False tenants.
            tenant_doc["is_active"] = False
        # Stamp postal_code + owner_name as extras so they're easy to surface in Settings
        if payload.get("postal_code"):
            tenant_doc["postal_code"] = payload["postal_code"]
        owner_name = (payload.get("owner_name") or f"{first_name} {last_name}").strip()
        if owner_name:
            tenant_doc["owner_name"] = owner_name
        db.tenants.insert_one(tenant_doc)

    new_user = UserInDB(
        email=email,
        role=role,
        tenant_id=tenant_id,
        hashed_password=hash_password(password),
        first_name=first_name or None,
        last_name=last_name or None,
        auth_provider="password",
        terms_accepted_at=now_utc if payload.get("accepted_terms") else None,
        terms_version=TERMS_VERSION if payload.get("accepted_terms") else None,
    )
    user_doc = new_user.model_dump()
    db.users.insert_one(user_doc)
    log_audit("auth.register", actor=email, actor_type="user", tenant_id=tenant_id,
              request=request, meta={"role": role, "legacy_form": legacy})
    session = _issue_session(response, user_doc, request)
    return {"message": "Success", **session}


@app.post("/api/auth/login")
def login(req: LoginRequest, response: Response, request: Request = None):
    user_dict = db.users.find_one({"email": req.email.strip().lower()})
    # A shop's accounts: 5 wrong passwords → blocked one hour (features/
    # login_guard). An unknown e-mail counts the same, so nothing tells which
    # exist. FidClic's own team keeps its own rule (platform_security).
    _lg = _login_guard() if not _platform_security().is_team(user_dict) else None
    if _lg:
        _lg.before(req.email)
    if not user_dict:
        log_audit("auth.login_failed", actor=req.email, actor_type="user",
                  request=request, meta={"reason": "unknown_email"})
        if _lg:
            _lg.failed(req.email)
        raise HTTPException(status_code=400, detail="Incorrect credentials")
    user = UserInDB(**user_dict)
    if not user.hashed_password:
        # Google / Apple account without a password: tell them which button
        # to use instead of a misleading "incorrect credentials".
        log_audit("auth.login_failed", actor=req.email, actor_type="user",
                  tenant_id=user.tenant_id, request=request,
                  meta={"reason": "oauth_only", "provider": user.auth_provider})
        raise HTTPException(
            status_code=400,
            detail=f"Ce compte utilise la connexion {str(user.auth_provider or '').title()} — utilisez le bouton correspondant.",
        )
    _platform_security().before_password(user_dict, request)       # FidClic team: blocked after N failures
    if not verify_password(req.password, user.hashed_password):
        log_audit("auth.login_failed", actor=req.email, actor_type="user",
                  tenant_id=user.tenant_id, request=request,
                  meta={"reason": "bad_password"})
        _platform_security().on_bad_password(user_dict, request)
        if _lg:
            _lg.failed(req.email)
        raise HTTPException(status_code=400, detail="Incorrect credentials")
    if user_dict.get("active") is False:
        # Switched off by their responsable on Paramètres › Équipe & accès.
        log_audit("auth.login_failed", actor=req.email, actor_type="user",
                  tenant_id=user.tenant_id, request=request, meta={"reason": "inactive"})
        raise HTTPException(status_code=403,
                            detail="Ce compte a été désactivé. Contactez votre responsable.")
    if _lg:
        _lg.cleared(req.email)
    return finish_login(response, user_dict, request, "auth.login")


def _login_guard():
    from features import login_guard
    return login_guard


def _platform_security():
    from features import platform_security
    return platform_security


def _platform_identity(user: Dict[str, Any]) -> Dict[str, Any]:
    try:
        from features.platform_access import identity
        return identity(user) if user.get("email") else {}
    except Exception:
        return {}


def finish_login(response: Response, user: Dict[str, Any], request: Request = None,
                 action: str = "auth.login", meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The last steps of every login (password, Google, Apple).

    - a business being deleted keeps everyone but its owner out;
    - an account with 2FA gets a 5-minute challenge instead of a session,
      answered at /api/auth/login/2fa (features/security_page.py)."""
    tenant = db.tenants.find_one({"id": user.get("tenant_id")}, {"deletion_scheduled_at": 1, "suspended_at": 1, "resiliated_at": 1}) if user.get("tenant_id") else None
    if tenant and tenant.get("deletion_scheduled_at") and user.get("role") != "business_owner":
        raise HTTPException(status_code=403, detail="Ce compte est en cours de suppression. Contactez le propriétaire.")
    if tenant and tenant.get("resiliated_at"):
        # Résilié (features/admin_commerces.py): closed at once, cards included.
        raise HTTPException(status_code=403, detail="Ce compte a été résilié. Contactez FidClic.")
    if tenant and tenant.get("suspended_at"):
        # Suspended by FidClic: nobody of the business signs in; its customers'
        # cards keep working (features/admin_commerces.py).
        raise HTTPException(status_code=403, detail="Ce compte est suspendu. Contactez FidClic.")
    # FidClic's own team: allowed countries (features/platform_security.py).
    _platform_security().check_country(user, request)
    if user.get("totp_enabled") and user.get("totp_secret"):
        from features import security_page as _SEC
        log_audit("auth.2fa_challenge", actor=user["email"], actor_type="user",
                  tenant_id=user.get("tenant_id"), request=request)
        return {"requires_2fa": True, "challenge": _SEC.make_challenge(user["email"])}
    log_audit(action, actor=user["email"], actor_type="user", tenant_id=user.get("tenant_id"),
              request=request, meta={"role": user.get("role"), **(meta or {})})
    _platform_security().record_success(user, request, "oauth" if "oauth" in action else "password")
    return _issue_session(response, user, request)


class TwoFactorLogin(BaseModel):
    challenge: str
    code: str


@app.post("/api/auth/login/2fa")
def login_2fa(req: TwoFactorLogin, response: Response, request: Request = None):
    """Second step of a login with 2FA: the 6-digit code, or a backup code."""
    from features import security_page as _SEC
    email = _SEC.read_challenge(req.challenge)
    user = db.users.find_one({"email": email})
    if not user or user.get("active") is False:
        raise HTTPException(status_code=401, detail="Compte indisponible.")
    _platform_security().before_password(user, request)
    _lg = _login_guard() if not _platform_security().is_team(user) else None
    if _lg:
        _lg.before(email)
    if not _SEC.check_second_factor(user, req.code):
        log_audit("auth.login_failed", actor=email, actor_type="user", tenant_id=user.get("tenant_id"),
                  request=request, meta={"reason": "bad_2fa_code"})
        _platform_security().on_bad_password(user, request)      # a wrong code counts like a wrong password
        if _lg:
            _lg.failed(email)
        raise HTTPException(status_code=400, detail="Code incorrect.")
    if _lg:
        _lg.cleared(email)
    log_audit("auth.login", actor=email, actor_type="user", tenant_id=user.get("tenant_id"),
              request=request, meta={"role": user.get("role"), "2fa": True})
    _platform_security().record_success(user, request, "2fa")
    return _issue_session(response, user, request)


CAISSE_SESSION_DAYS = 180


def _slide_session(response: Response, token_data: TokenData, terms: bool = False) -> Dict[str, Any]:
    """Hand back a token good for another month, and refresh the cookie with
    it. Same session: the `sid` is carried over, so « Déconnecter » still ends
    this device and nothing about revocation changes."""
    if getattr(token_data, "view_by", None) or not getattr(token_data, "sid", None):
        return {}
    try:
        # A till is left on a counter and opened every day; a shop that closes
        # for the summer should not come back to a login screen either, so its
        # window is six months rather than one (user, 2026-10-14).
        life, caisse = None, False
        try:
            from features import security_page as _SEC
            caisse = _SEC.is_caisse(token_data.sid)
            if caisse:
                life = timedelta(days=CAISSE_SESSION_DAYS)
        except Exception:
            life, caisse = None, False
        fresh = create_access_token(data={"sub": token_data.email, "role": token_data.role,
                                          "tenant_id": token_data.tenant_id, "sid": token_data.sid,
                                          **({"terms": 1} if terms else {})},
                                    expires_delta=life)
    except Exception as _e:
        print(f"session not slid (non-fatal): {_e}")
        return {}
    seconds = int(life.total_seconds()) if life else ACCESS_TOKEN_EXPIRE_MINUTES * 60
    if response is not None:              # a direct call (tests) has no response to set
        response.set_cookie(key="access_token", value=fresh, httponly=True,
                            max_age=seconds,
                            expires=seconds,
                            samesite="lax", secure=True, path="/")
    # the Scan page shows « Cet appareil est la caisse » from this
    return {"access_token": fresh, "caisse": caisse}


@app.get("/api/auth/me")
def get_me(token_data: TokenData = Depends(get_current_user_data), response: Response = None):
    """Identity + onboarding state. The route guards in App.jsx read
    onboarding_status to keep a half-registered owner on step 2.

    The app asks this on every start, so this is also where the session slides:
    a fresh token goes back with the answer and the month starts again. Opening
    FidClic is what keeps you signed in — no one is asked for their password
    because yesterday happened (user, 2026-10-14).

    Not for a « Accéder au compte » token: that one is the super admin's view
    of someone else's account, it has its own short life and its own renewal
    (lib/api.renewView). Sliding it here would quietly make it permanent."""
    user = db.users.find_one({"email": token_data.email}) or {}
    # A role lowered or a shop changed since the token was made: sign in again
    # rather than slide the old role for another month (audit 2026-12-21).
    if (user and not getattr(token_data, "view_by", None)
            and (user.get("role") != token_data.role or (user.get("tenant_id") or None) != (token_data.tenant_id or None))):
        raise HTTPException(status_code=401, detail="Votre accès a changé. Reconnectez-vous.")
    if user and user.get("active") is False and not getattr(token_data, "view_by", None):
        raise HTTPException(status_code=401, detail="Ce compte a été désactivé.")
    tenant = db.tenants.find_one({"id": token_data.tenant_id}) if token_data.tenant_id else None
    # A shop the super admin created: its owner accepts the CGU / DPA on
    # the first login (features/onboarding.accept_terms). Never for the
    # super admin's « Accéder au compte » view — they cannot consent.
    needs_terms = bool(user.get("must_accept_terms") and not user.get("terms_accepted_at")
                       and not getattr(token_data, "view_by", None))
    return {
        "email": token_data.email,
        "role": token_data.role,
        "tenant_id": token_data.tenant_id,
        "first_name": user.get("first_name"),
        "last_name": user.get("last_name"),
        "auth_provider": user.get("auth_provider") or "password",
        "has_password": bool(user.get("hashed_password")),
        "terms_accepted": bool(user.get("terms_accepted_at")),
        "needs_terms": needs_terms,
        "onboarding_status": (tenant or {}).get("onboarding_status", "done"),
        "tenant_name": (tenant or {}).get("name"),
        "tenant_slug": (tenant or {}).get("slug"),
        # « Accéder au compte » from the super admin: a read-only view.
        "view_as": ({"by": token_data.view_by, "can_edit": not getattr(token_data, "view_only", False)}
                    if getattr(token_data, "view_by", None) else None),
        # FidClic's own team: the role and what it may see / change.
        **_platform_identity(user),
        # Paramètres › Préférences: applied by the app as soon as it knows who
        # is signed in — the business's currency, this account's choices.
        "currency": ((tenant or {}).get("currency") or "EUR").upper(),
        "preferences": _prefs_for(token_data.email),
        # Team accounts: which establishments they cover, and whether that is
        # all of them ("all") or some ("partial" — data pages not open yet).
        **_team_identity(user),
        **_slide_session(response, token_data, terms=needs_terms),
    }


def _prefs_for(email: str) -> Dict[str, Any]:
    try:
        from features.preferences import prefs_for
        return prefs_for(email)
    except Exception:
        return {}


def _team_identity(user: Dict[str, Any]) -> Dict[str, Any]:
    try:
        from features import team_access
        return team_access.identity(user)
    except Exception:
        return {}

@app.post("/api/auth/logout")
def logout(response: Response, request: Request = None):
    """« Se déconnecter »: the session ends on the server too, so a copy of the
    token (another tab, a stolen cookie) stops working at once — not only the
    cookie of this browser (audit 2026-12-21). Never for a « Accéder au
    compte » token: that is the super admin's view, not this account's session."""
    response.delete_cookie("access_token", path="/")
    try:
        import jwt as _jwt
        from auth import _secret, ALGORITHM as _ALG
        h = (request.headers.get("authorization") or "") if request is not None else ""
        raw = h[7:] if h.startswith("Bearer ") else (request.cookies.get("access_token") if request is not None else None)
        if raw:
            p = _jwt.decode(raw, _secret(), algorithms=[_ALG])
            if p.get("sid") and p.get("sub") and not (p.get("view_only") or p.get("act_by")):
                from features import security_page as _SEC
                _SEC.revoke({"email": p["sub"], "sid": p["sid"]})
    except Exception:
        pass                        # an expired or broken token: nothing to end
    return {"message": "Logged out"}

# ========================
# ADMIN ENDPOINTS
# ========================

@app.get("/api/admin/env-status")
def admin_env_status(token_data: TokenData = Depends(require_admin("parametres"))):
    """Reports which environment variables are configured and which features
    will silently no-op without them. Used by the super-admin dashboard to
    show a "Setup checklist" — way more useful than discovering 6 weeks
    later that push has been silently broken.

    Never returns the actual key values, only boolean presence flags.
    """
    checks = [
        {
            "key": "MONGODB_URI", "present": bool(MONGODB_URI),
            "feature": "Database", "required": True,
            "consequence": "App won't start at all without this.",
        },
        {
            "key": "JWT_SECRET", "present": bool(os.environ.get("JWT_SECRET", "")),
            "feature": "Authentication", "required": True,
            "consequence": (
                "Falls back to the signing key committed to the public repo — "
                "anyone reading it can forge a super_admin token. "
                "Fix: openssl rand -hex 32 -> Vercel env JWT_SECRET -> redeploy."
            ),
        },
        {
            # VAPID_SUBJECT is a contact URI, not a secret — it travels in
            # clear inside every push JWT. Showing the value here is the only
            # way to check it: Vercel hides the value of any variable marked
            # "Sensitive", so the dashboard cannot answer "which address did
            # I set?". Changing it is safe — subscriptions are bound to the
            # public key, never to the subject.
            "key": "VAPID_SUBJECT",
            "present": bool(os.environ.get("VAPID_SUBJECT", "")),
            "value": os.environ.get("VAPID_SUBJECT", "") or "(unset — defaults to mailto:contact@fidclic.com)",
            "feature": "Web Push — contact address sent to Apple/Google/Mozilla",
            "required": False,
            "consequence": (
                "Push still works on the built-in default. Set it to a real "
                "address you read: push providers use it to reach you if your "
                "sends start failing or get flagged."
            ),
        },
        {
            "key": "VAPID_PUBLIC_KEY + VAPID_PRIVATE_KEY",
            "present": bool(os.environ.get("VAPID_PUBLIC_KEY", "")) and bool(os.environ.get("VAPID_PRIVATE_KEY", "")),
            "feature": "Web Push notifications", "required": False,
            "consequence": "Push toggles in the wallet card silently fail. Run `npm run setup-env` to generate keys.",
        },
        {
            "key": "CRON_SECRET", "present": bool(CRON_SECRET),
            "feature": "Daily auto-campaign preparation", "required": False,
            "consequence": "Cron endpoints are unauthenticated (anyone can trigger them). Set this in Vercel — Vercel Cron passes it automatically.",
        },
        {
            "key": "ANTHROPIC_API_KEY",
            "present": bool(ANTHROPIC_API_KEY),
            "value": f"model: {ANTHROPIC_MODEL}" if ANTHROPIC_API_KEY else "(unset)",
            "feature": "AI quality — Claude runs FIRST in both the text and vision chains",
            "required": False,
            "consequence": (
                "Falls through to the free tiers (NVIDIA/Groq/OpenRouter/Gemini). "
                "Those prove a feature is wired up but not that its output is "
                "shippable. Set ANTHROPIC_MODEL to claude-haiku-4-5 for cheap "
                "bulk paths, claude-sonnet-5-5 (default) for quality judgement."
            ),
        },
        {
            "key": "NVIDIA_API_KEY or GROQ_API_KEY or OPENROUTER_API_KEY or GEMINI_API_KEY",
            "present": bool(NVIDIA_API_KEY or GROQ_API_KEY or OPENROUTER_API_KEY or GEMINI_API_KEY),
            "feature": "AI insights, AI campaign analyzer, voice-to-campaign",
            "required": False,
            "consequence": "AI tabs render a 'configure a provider' state. Pick any free tier: NVIDIA NIM (https://build.nvidia.com), Groq (https://console.groq.com/keys), OpenRouter (https://openrouter.ai/keys), or Gemini (https://aistudio.google.com/apikey). Chain tries NVIDIA → Groq → OpenRouter → Gemini in order.",
        },
        {
            "key": "TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN + TWILIO_FROM_NUMBER",
            "present": bool(os.environ.get("TWILIO_ACCOUNT_SID", "")) and bool(os.environ.get("TWILIO_AUTH_TOKEN", "")) and bool(os.environ.get("TWILIO_FROM_NUMBER", "")),
            "feature": "SMS campaigns", "required": False,
            "consequence": "SMS sends are no-op'd silently; campaigns still work over push.",
        },
        {
            "key": "STRIPE_SECRET_KEY + STRIPE_WEBHOOK_SECRET",
            "present": bool(os.environ.get("STRIPE_SECRET_KEY", "")) and bool(os.environ.get("STRIPE_WEBHOOK_SECRET", "")),
            "feature": "Subscription billing", "required": False,
            "consequence": "Tenants cannot subscribe; billing UI is hidden. All tenants are treated as 'active' for now.",
        },
        {
            "key": "GOOGLE_CLIENT_ID",
            "present": bool(os.environ.get("GOOGLE_CLIENT_ID", "")),
            "feature": "Sign in with Google", "required": False,
            "consequence": "The Google button is hidden on /login and /register; email + password still works.",
        },
        {
            "key": "APPLE_CLIENT_ID + APPLE_REDIRECT_URI",
            "present": bool(os.environ.get("APPLE_CLIENT_ID", "")) and bool(os.environ.get("APPLE_REDIRECT_URI", "")),
            "feature": "Sign in with Apple", "required": False,
            "consequence": "The Apple button is hidden on /login and /register; email + password still works.",
        },
    ]
    overall_ok = all(c["present"] for c in checks if c["required"])
    return {
        "overall_ok": overall_ok,
        "checks": checks,
        "deployment_id": os.environ.get("VERCEL_DEPLOYMENT_ID", "local"),
        "region": os.environ.get("VERCEL_REGION", "local"),
    }


@app.get("/api/admin/tenants")
def get_all_tenants(token_data: TokenData = Depends(require_admin("commerces"))):
    tenants = list(db.tenants.find({"is_active": {"$ne": False}}))

    # Bulk per-tenant rollups via aggregation — keeps this endpoint at ~3 round
    # trips total instead of one count() per tenant. Without these the
    # frontend table reads `t.total_visits` undefined for every row, which is
    # why every business was being flagged "Inactive" with 0.0 avg points.
    visits_by_tenant = {
        doc["_id"]: doc["count"]
        for doc in db.visits.aggregate([
            {"$group": {"_id": "$tenant_id", "count": {"$sum": 1}}}
        ])
        if doc.get("_id")
    }
    cust_stats_by_tenant = {
        doc["_id"]: doc
        for doc in db.customers.aggregate([
            {"$group": {
                "_id": "$tenant_id",
                "count": {"$sum": 1},
                "total_points": {"$sum": "$points"},
                "total_amount_paid": {"$sum": "$total_amount_paid"},
            }}
        ])
        if doc.get("_id")
    }

    # "Active" = had ≥1 visit in the last 30 days. Computed once here rather
    # than re-derived on the client from total_visits > 0, which mis-flagged
    # tenants whose visits all predated the rolling window.
    thirty_days_ago = datetime.now(timezone.utc) - timedelta(days=30)
    active_tenant_ids = set(db.visits.distinct(
        "tenant_id",
        {"created_at": {"$gte": thirty_days_ago}}
    ))

    result = []
    for t in tenants:
        t.pop("_id", None)
        tid = t["id"]
        cust = cust_stats_by_tenant.get(tid) or {}
        cust_count = int(cust.get("count", 0) or 0)
        total_points = float(cust.get("total_points", 0) or 0)
        t["customer_count"] = cust_count
        t["total_visits"] = int(visits_by_tenant.get(tid, 0) or 0)
        t["avg_points_per_customer"] = round(total_points / cust_count, 1) if cust_count else 0.0
        t["total_revenue"] = round(float(cust.get("total_amount_paid", 0) or 0), 2)
        t["is_active_30d"] = tid in active_tenant_ids
        result.append(t)

    return result

@app.post("/api/admin/tenants")
def create_tenant(
    req: Dict[str, Any],
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Create new tenant with generated business owner account"""
    tenant_id = str(uuid.uuid4())
    slug = req.get("slug", req.get("name", "").lower().replace(" ", "-"))

    tenant = Tenant(
        id=tenant_id,
        slug=slug,
        name=req.get("name", "New Tenant"),
        plan=req.get("plan", "basic"),
        address=req.get("address", ""),
        phone=req.get("phone", ""),
        website=req.get("website", "")
    )
    db.tenants.insert_one(tenant.model_dump())

    # Create business owner account
    owner_email = req.get("owner_email", f"owner-{slug}@fidclic-generated.com")
    generated_password = str(uuid.uuid4())[:12]

    owner_user = UserInDB(
        email=owner_email,
        role="business_owner",
        tenant_id=tenant_id,
        hashed_password=hash_password(generated_password)
    )
    db.users.insert_one(owner_user.model_dump())

    return {
        "tenant": tenant.model_dump(),
        "owner": {
            "email": owner_email,
            "password": generated_password,
            "message": "Store these credentials securely"
        }
    }

@app.put("/api/admin/tenants/{tenant_id}")
def update_tenant(
    tenant_id: str,
    req: Dict[str, Any],
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Update tenant details"""
    update_data = {}
    if "name" in req:
        update_data["name"] = req["name"]
    if "plan" in req:
        update_data["plan"] = req["plan"]
    if "address" in req:
        update_data["address"] = req["address"]
    if "phone" in req:
        update_data["phone"] = req["phone"]
    if "website" in req:
        update_data["website"] = req["website"]

    result = db.tenants.update_one({"id": tenant_id}, {"$set": update_data})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Tenant not found")

    tenant = db.tenants.find_one({"id": tenant_id})
    tenant.pop("_id", None)
    return tenant

@app.delete("/api/admin/tenants/{tenant_id}")
def delete_tenant(
    tenant_id: str,
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Soft delete tenant"""
    result = db.tenants.update_one({"id": tenant_id}, {"$set": {"is_active": False}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Tenant not found")

    return {"message": "Tenant disabled"}


# ============================================================
# ADMIN PLAN LIMITS — DB-backed overrides for PLAN_FEATURES
#
# Admins use these endpoints to raise / lower limits on any plan
# without redeploying. They also see how many tenants are on each
# plan and how close those tenants are to their current cap. The
# `/api/join` enforcement, AI quota, and multi-branch checks all
# pick up the new value on the next request — no cache to bust.
#
# To change a single tenant's plan, super-admins use the existing
# PUT /api/admin/tenants/{tenant_id} endpoint with {"plan": "vip"}.
# ============================================================

class PlanOverrideReq(BaseModel):
    """Editable plan limit fields. Send only the ones you want to override.

    Pass an empty dict (or omit fields) to fall back to the hardcoded
    baseline for that field. Pass `null` for a field to explicitly clear
    its override (back to baseline).
    """
    max_customers: Optional[int] = None
    campaigns_per_month: Optional[int] = None
    ai_queries_per_day: Optional[int] = None
    csv_export: Optional[bool] = None
    geo_proximity: Optional[bool] = None
    multi_branch: Optional[bool] = None
    trial_duration_days: Optional[int] = None
    trial_reminder_days_before: Optional[int] = None
    price: Optional[int] = None


NEXT_PLAN = {"basic": "gold", "silver": "gold", "gold": "vip", "vip": "franchise", "chain": "franchise", "franchise": None}

FRANCHISE_TERM_FIELDS = ("price", "max_customers", "new_cards_per_month", "push_per_month", "invite_emails_per_month", "campaigns_per_month",
                         "staff_accounts", "establishments", "ai_queries_per_day")


def features_for(tenant: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The limits that apply to THIS business: its plan's, and for a
    franchise (sold on quote) the price and limits agreed with it, which the
    super admin keeps in tenant.franchise_terms."""
    tenant = tenant or {}
    plan = _canonical_plan(tenant.get("plan"))
    f = get_plan_features(plan)
    # « Appliquer automatiquement » off: a business that was already on this
    # plan keeps the limits it had until its next billing cycle.
    pin = tenant.get("limits_pin") or {}
    if pin.get("plan") == plan and isinstance(pin.get("features"), dict):
        until = pin.get("until")
        if isinstance(until, datetime) and until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        if isinstance(until, datetime) and until > datetime.now(timezone.utc):
            f.update({k: v for k, v in pin["features"].items() if k in _PLAN_LIMIT_FIELDS and k != "price"})
    if plan == "franchise":
        terms = tenant.get("franchise_terms") or {}
        for k in FRANCHISE_TERM_FIELDS:
            if terms.get(k) is not None:
                f[k] = terms[k]
        f["on_quote"] = True
    # Services the super admin switched off for this business (user,
    # 2026-11-11 — features/plan_limits.SERVICES): locked whatever the plan.
    off = [k for k in (tenant.get("services_off") or []) if isinstance(k, str)]
    if off:
        for k in off:
            if k == "ai":
                f["ai_level"] = "none"
            else:
                f[k] = False
        f["services_off"] = off
    return f


def tenant_price(tenant: Optional[Dict[str, Any]]) -> float:
    """Monthly price (€ HT) this business pays — a franchise's agreed price."""
    return float(features_for(tenant).get("price") or 0)


def _plan_row(plan: str) -> Dict[str, Any]:
    """Build the row the admin UI renders for one plan: baseline vs effective."""
    plan = _canonical_plan(plan)
    # Build the full baseline shape, including trial + price fields, so the
    # UI can render a uniform table for the 3 plans.
    baseline = dict(PLAN_FEATURES.get(plan) or {})
    baseline["trial_duration_days"] = PLAN_TRIAL_DAYS.get(plan, 30)
    baseline["trial_reminder_days_before"] = TRIAL_REMINDER_DAYS_BEFORE
    baseline["price"] = PLAN_PRICES.get(plan, 0)
    effective = get_plan_features(plan)
    # Diff so the UI can show which fields are overridden vs default.
    overrides = {k: effective.get(k) for k in _PLAN_LIMIT_FIELDS
                 if k in baseline and baseline.get(k) != effective.get(k)}
    # How many tenants are on this plan (active in the last 30d). Counts BOTH
    # canonical `plan` matches AND legacy plan names that map onto this one
    # (e.g. silver also counts old "basic" tenants).
    legacy_matches = [k for k, v in _LEGACY_PLAN_MAP.items() if v == plan]
    plan_filter = {"plan": {"$in": [plan] + legacy_matches}} if legacy_matches else {"plan": plan}
    tenant_count = 0
    try:
        tenant_count = db.tenants.count_documents({**plan_filter, "is_active": {"$ne": False}})
    except Exception:
        pass
    return {
        "plan": plan,
        "price": effective.get("price"),
        "baseline": baseline,
        "effective": effective,
        "overrides": overrides,
        "tenant_count": tenant_count,
    }


@app.get("/api/admin/plans")
def admin_list_plans(token_data: TokenData = Depends(require_admin("plan_limits"))):
    """Return the 3 canonical plans (silver/gold/vip) with their baseline,
    effective (post-override) values, a diff of what's overridden, and how
    many tenants are on each plan."""
    return {"plans": [_plan_row(p) for p in CANONICAL_PLANS]}


@app.put("/api/admin/plans/{plan}")
def admin_update_plan(
    plan: str,
    req: PlanOverrideReq,
    token_data: TokenData = Depends(require_admin("plan_limits"))
):
    """Upsert per-plan limit overrides. Pass null on any field to clear that
    field's override and fall back to the hardcoded baseline."""
    plan = _canonical_plan(plan)
    if plan not in PLAN_FEATURES:
        raise HTTPException(status_code=400, detail=f"Unknown plan '{plan}'")

    # Build the new overrides dict: fields explicitly set to a value override,
    # fields explicitly set to null clear the override, fields omitted from
    # the request preserve whatever was already saved.
    existing = (db.plan_settings.find_one({"plan": plan}) or {}).get("overrides", {}) or {}
    body = req.model_dump(exclude_unset=True)  # only fields the caller actually sent
    new_overrides = dict(existing)
    for k, v in body.items():
        if v is None:
            new_overrides.pop(k, None)
        else:
            new_overrides[k] = v

    db.plan_settings.update_one(
        {"plan": plan},
        {
            "$set": {
                "plan": plan,
                "overrides": new_overrides,
                "updated_at": datetime.now(timezone.utc),
                "updated_by": token_data.email,
            }
        },
        upsert=True,
    )
    log_audit("admin.plan_update", actor=token_data.email, actor_type="user",
              target=plan, meta={"overrides": new_overrides})
    return _plan_row(plan)


@app.get("/api/admin/audit-logs")
def admin_list_audit_logs(
    limit: int = 100,
    action: Optional[str] = None,
    tenant_id: Optional[str] = None,
    token_data: TokenData = Depends(require_admin("securite"))
):
    """RGPD accountability trail. Filterable by action prefix (e.g. 'gdpr.')
    and tenant. Newest first, capped at 500 rows per call."""
    q = {}
    if action:
        q["action"] = {"$regex": f"^{re.escape(action)}"}
    if tenant_id:
        q["tenant_id"] = tenant_id
    limit = max(1, min(int(limit or 100), 500))
    rows = []
    for r in db.audit_logs.find(q).sort("ts", -1).limit(limit):
        r.pop("_id", None)
        if isinstance(r.get("ts"), datetime):
            r["ts"] = r["ts"].isoformat()
        rows.append(r)
    return {"logs": rows, "count": len(rows)}


# ============================================================
# TRIAL STATUS — surfaces the trial countdown to the owner UI.
#
# The dashboard's BillingBanner calls this on every page load; when
# days_left enters the reminder window (<=3 days by default), it
# escalates from a quiet pill to a full "your trial is ending — pick a
# plan" banner. When days_left <= 0, the trial is expired and the UI
# locks paid features until they upgrade.
# ============================================================

def _compute_trial_state(tenant: Dict[str, Any]) -> Dict[str, Any]:
    """Compute the trial countdown for a tenant. Pure / side-effect-free.

    Returns a dict the owner UI consumes:
      is_in_trial          → bool, true while subscription_status='trialing'
      days_left            → int, days until trial_ends_at (negative if expired)
      hours_left           → int, finer granularity for the last day
      trial_ends_at        → ISO 8601 datetime string
      reminder_window      → bool, true if days_left <= reminder_days_before
      is_expired           → bool, true if days_left <= 0
      plan                 → canonical plan name
      plan_price           → euros / month
      reminder_days_before → cutoff from PLAN_FEATURES
    """
    plan = _canonical_plan(tenant.get("plan"))
    features = features_for(tenant)
    status = (tenant.get("subscription_status") or "").lower()
    trial_ends_at = tenant.get("trial_ends_at")
    # Legacy tenants (no trial_ends_at field): derive it from created_at +
    # the plan's trial_duration_days so the countdown still makes sense.
    if not trial_ends_at and tenant.get("created_at"):
        try:
            base = tenant["created_at"]
            if isinstance(base, str):
                base = datetime.fromisoformat(base.replace("Z", "+00:00"))
            trial_ends_at = base + timedelta(days=int(features.get("trial_duration_days", 30)))
        except Exception:
            trial_ends_at = None

    now_utc = datetime.now(timezone.utc)
    days_left = None
    hours_left = None
    is_expired = False
    if trial_ends_at:
        if isinstance(trial_ends_at, str):
            try:
                trial_ends_at = datetime.fromisoformat(trial_ends_at.replace("Z", "+00:00"))
            except Exception:
                trial_ends_at = None
    if trial_ends_at:
        # Ensure UTC for the math.
        if trial_ends_at.tzinfo is None:
            trial_ends_at = trial_ends_at.replace(tzinfo=timezone.utc)
        delta = trial_ends_at - now_utc
        # Days as a person counts them — calendar days in France until the
        # last day (QA UX07: the banner floored the hours and said 26, the
        # Abonnement page counted dates and said 27). 0 = it ends today.
        from zoneinfo import ZoneInfo
        _paris = ZoneInfo("Europe/Paris")
        days_left = (trial_ends_at.astimezone(_paris).date() - now_utc.astimezone(_paris).date()).days
        hours_left = int(delta.total_seconds() // 3600)
        is_expired = delta.total_seconds() <= 0
        if is_expired:
            days_left = min(days_left, 0)

    reminder_days = int(features.get("trial_reminder_days_before", TRIAL_REMINDER_DAYS_BEFORE))
    # the last day (days_left 0, « se termine aujourd'hui ») is the reminder's
    # most urgent day, not outside it (2026-10-24: the banner vanished on it)
    in_reminder = (days_left is not None and not is_expired and 0 <= days_left <= reminder_days)

    return {
        "is_in_trial": status == "trialing" and not is_expired,
        "is_expired": status == "trialing" and is_expired,
        "subscription_status": status or "unknown",
        "days_left": days_left,
        "hours_left": hours_left,
        "trial_ends_at": trial_ends_at.isoformat() if trial_ends_at else None,
        "trial_duration_days": int(features.get("trial_duration_days", 30)),
        "reminder_window": in_reminder,
        "reminder_days_before": reminder_days,
        "plan": plan,
        "plan_price": features.get("price"),
        "available_plans": [
            {
                "plan": p,
                "label": get_plan_features(p).get("label") or p,
                "price": get_plan_features(p).get("price"),
                "max_customers": get_plan_features(p).get("max_customers"),
                "ai_queries_per_day": get_plan_features(p).get("ai_queries_per_day"),
                "geo_proximity": get_plan_features(p).get("geo_proximity"),
            }
            for p in CANONICAL_PLANS
        ],
    }


def _trial_banner_hidden(email: str, tenant: Dict[str, Any]) -> bool:
    """« Masquer » on the quiet trial pill, for good and on every device (user,
    2026-10-16: the cross hid it until the next refresh). Kept per account, so
    the owner's phone and laptop agree. A trial that STARTED after they hid it
    is a new trial: its countdown is shown again."""
    u = db.users.find_one({"email": email}, {"_id": 0, "trial_banner_hidden_at": 1}) or {}
    at = _as_aware(u.get("trial_banner_hidden_at"))
    if not at:
        return False
    started = _as_aware(tenant.get("trial_started_at"))
    return not (started and started > at)


def _expired_banner_hidden(email: str, tenant: Dict[str, Any]) -> bool:
    """The cross on the « essai terminé » banner (user, 2026-11-11: once the
    owner closes it, it stays closed). Kept per account, apart from the quiet
    pill's; a trial that ended AFTER it was closed is told again."""
    u = db.users.find_one({"email": email}, {"_id": 0, "trial_expired_hidden_at": 1}) or {}
    at = _as_aware(u.get("trial_expired_hidden_at"))
    if not at:
        return False
    ended = _as_aware(tenant.get("trial_ends_at"))
    return not (ended and ended > at)


@app.get("/api/owner/trial-status")
def owner_trial_status(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    """Returns the current trial countdown for the logged-in owner's tenant.

    The UI (BillingBanner + Settings) polls this on dashboard load and uses
    the values to render: a discreet pill while there is more than
    trial_reminder_days_before left, a full warning banner inside the reminder
    window, and a blocking modal once `is_expired` flips to true.
    `banner_hidden`: this account asked never to see the quiet pill again —
    the reminder and the expired banner carry no cross and ignore it.
    """
    tenant = db.tenants.find_one({"id": token_data.tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    state = _compute_trial_state(tenant)
    state["banner_hidden"] = _trial_banner_hidden(token_data.email, tenant)
    state["expired_banner_hidden"] = _expired_banner_hidden(token_data.email, tenant)
    return state


@app.post("/api/owner/trial-status/hide-banner")
def owner_hide_trial_banner(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    """The cross on the quiet trial pill: hide it on every device, for good."""
    tenant = db.tenants.find_one({"id": token_data.tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    db.users.update_one({"email": token_data.email},
                        {"$set": {"trial_banner_hidden_at": datetime.now(timezone.utc)}})
    state = _compute_trial_state(tenant)
    state["banner_hidden"] = True
    state["expired_banner_hidden"] = _expired_banner_hidden(token_data.email, tenant)
    return state


@app.post("/api/owner/trial-status/hide-expired-banner")
def owner_hide_expired_banner(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    """The cross on the « essai terminé » banner: closed on every device of this
    account. It locks or unlocks nothing — a trial's end locks nothing (user,
    2026-11-11)."""
    tenant = db.tenants.find_one({"id": token_data.tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    db.users.update_one({"email": token_data.email},
                        {"$set": {"trial_expired_hidden_at": datetime.now(timezone.utc)}})
    state = _compute_trial_state(tenant)
    state["banner_hidden"] = _trial_banner_hidden(token_data.email, tenant)
    state["expired_banner_hidden"] = bool(state.get("is_expired"))
    return state


def _free_plan_switch_ok(environ=None) -> bool:
    """The no-payment plan switch is for local testing only. On Vercel
    (production and previews) a plan changes through payment
    (/api/billing/checkout) or by the super admin (audit 2026-12-21: any
    owner turned VIP for free)."""
    env = os.environ if environ is None else environ
    return not (env.get("VERCEL") or "").strip()


@app.post("/api/owner/upgrade-plan")
def owner_upgrade_plan(
    body: Dict[str, Any],
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Plan switch without payment — LOCAL TESTING ONLY (see
    _free_plan_switch_ok). Online, the trial banner sends the owner to
    /api/billing/checkout; without Stripe it says to contact FidClic."""
    if not _free_plan_switch_ok():
        raise HTTPException(status_code=403, detail="Le changement d'offre passe par le paiement en ligne. "
                                                    "Écrivez-nous depuis « Support » pour changer d'offre.")
    target = _canonical_plan(body.get("plan"))
    if target not in CANONICAL_PLANS:
        raise HTTPException(status_code=400, detail="Pick silver, gold, or vip.")
    now_utc = datetime.now(timezone.utc)
    db.tenants.update_one(
        {"id": token_data.tenant_id},
        {"$set": {
            "plan": target,
            "subscription_status": "active",
            "subscription_started_at": now_utc,
            # Keep the original trial dates for record-keeping; just flip status.
        }},
    )
    log_audit("billing.plan_activated", actor=token_data.email, actor_type="user", tenant_id=token_data.tenant_id,
              target=token_data.tenant_id, meta={"to": target})       # Analytics › Activité récente
    tenant = db.tenants.find_one({"id": token_data.tenant_id})
    return _compute_trial_state(tenant)


@app.get("/api/admin/tenants/{tenant_id}/details")
def get_tenant_details(
    tenant_id: str,
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Get detailed tenant info with customer stats"""
    tenant = db.tenants.find_one({"id": tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    tenant.pop("_id", None)

    # Customer stats
    customer_count = db.customers.count_documents({"tenant_id": tenant_id})
    visit_count = db.visits.count_documents({"tenant_id": tenant_id})

    # Tier distribution
    tier_dist = {}
    for tier in ["bronze", "silver", "gold"]:
        count = db.customers.count_documents({"tenant_id": tenant_id, "tier": tier})
        tier_dist[tier] = count

    tenant["stats"] = {
        "total_customers": customer_count,
        "total_visits": visit_count,
        "tier_distribution": tier_dist,
        "monthly_revenue": tenant_price(tenant)
    }

    return tenant

@app.get("/api/admin/tenants/{tenant_id}/customers")
def admin_get_tenant_customers(
    tenant_id: str,
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Admin: list all customers of a specific tenant."""
    tenant = db.tenants.find_one({"id": tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    customers = list(db.customers.find({"tenant_id": tenant_id}))
    for c in customers:
        c.pop("_id", None)
    return customers

@app.get("/api/admin/tenants/{tenant_id}/analytics")
def admin_get_tenant_analytics(
    tenant_id: str,
    days: int = 30,
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Admin: full analytics snapshot for a specific tenant (mirrors owner analytics)."""
    tenant = db.tenants.find_one({"id": tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    now = datetime.now(timezone.utc)
    period_start = now - timedelta(days=days)

    total_customers = db.customers.count_documents({"tenant_id": tenant_id})
    total_visits_period = db.visits.count_documents({
        "tenant_id": tenant_id,
        "visit_time": {"$gte": period_start}
    })
    all_visits = db.visits.count_documents({"tenant_id": tenant_id})

    # Tier distribution
    tier_dist = {t: db.customers.count_documents({"tenant_id": tenant_id, "tier": t}) for t in ["bronze", "silver", "gold"]}

    # Revenue (sum amount_paid)
    revenue_pipeline = [
        {"$match": {"tenant_id": tenant_id}},
        {"$group": {"_id": None, "total": {"$sum": "$amount_paid"}}}
    ]
    rev = list(db.visits.aggregate(revenue_pipeline))
    total_revenue = rev[0]["total"] if rev else 0.0

    # Top spenders
    top_spenders = list(db.customers.find(
        {"tenant_id": tenant_id},
        {"_id": 0, "id": 1, "name": 1, "email": 1, "tier": 1, "total_amount_paid": 1, "visits": 1}
    ).sort("total_amount_paid", -1).limit(5))

    # Top visitors
    top_visitors = list(db.customers.find(
        {"tenant_id": tenant_id},
        {"_id": 0, "id": 1, "name": 1, "email": 1, "tier": 1, "total_amount_paid": 1, "visits": 1}
    ).sort("visits", -1).limit(5))

    # Acquisition-source breakdown — every source, as services/sources names it
    from services import sources as _src
    acq_breakdown: Dict[str, int] = {}
    for _c in db.customers.find({"tenant_id": tenant_id}, {"_id": 0, "acquisition_source": 1}):
        _k = _src.key_of(_c)
        acq_breakdown[_k] = acq_breakdown.get(_k, 0) + 1

    # Visits per day over the period
    visits_by_day = {}
    for v in db.visits.find({"tenant_id": tenant_id, "visit_time": {"$gte": period_start}}):
        day_key = v["visit_time"].strftime("%Y-%m-%d")
        visits_by_day[day_key] = visits_by_day.get(day_key, 0) + 1

    # Cards filled
    cards_filled = db.customers.count_documents({"tenant_id": tenant_id, "pass_issued": True})

    tenant.pop("_id", None)

    return {
        "tenant": {"id": tenant["id"], "name": tenant["name"], "plan": tenant["plan"], "slug": tenant.get("slug")},
        "period_days": days,
        "total_customers": total_customers,
        "total_visits_period": total_visits_period,
        "total_visits_all_time": all_visits,
        "total_revenue": round(total_revenue, 2),
        "tier_distribution": tier_dist,
        "top_spenders": top_spenders,
        "top_visitors": top_visitors,
        "acquisition_breakdown": acq_breakdown,
        "visits_by_day": visits_by_day,
        "cards_filled": cards_filled,
    }

@app.get("/api/admin/card-template/{tenant_id}")
def get_card_template_admin(
    tenant_id: str,
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Get card template for a tenant (admin only)"""
    t = db.card_templates.find_one({"tenant_id": tenant_id})
    if t:
        t.pop("_id", None)
        return t
    return CardTemplate(tenant_id=tenant_id).model_dump()

@app.post("/api/admin/card-template/{tenant_id}")
def save_card_template_admin(
    tenant_id: str,
    req: CardTemplate,
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Save card template for a tenant (admin only). Mirrors the owner-side
    save: snapshots old rules, writes new ones, and runs a retroactive
    notification sweep when the rules got more permissive."""
    req.tenant_id = tenant_id
    payload = req.model_dump()

    old_tpl = db.card_templates.find_one({"tenant_id": tenant_id}) or {}
    old_threshold = int(old_tpl.get("reward_threshold_stamps", 10) or 10)
    old_notify = int(old_tpl.get("notify_before_reward", 1) or 1)
    from services import sector_rewards
    sector_rewards.on_full_save(db, tenant_id, payload, old_tpl)

    db.card_templates.update_one({"tenant_id": tenant_id}, {"$set": payload}, upsert=True)

    new_threshold = max(int(payload.get("reward_threshold_stamps", 10) or 10), 1)
    new_notify    = max(int(payload.get("notify_before_reward", 1) or 1), 0)
    new_approach  = max(0, new_threshold - new_notify)

    if new_threshold < old_threshold or new_notify > old_notify:
        visits_per_stamp = max(int(payload.get("visits_per_stamp", 1) or 1), 1)
        candidates = list(db.customers.find(
            {"tenant_id": tenant_id, "visits": {"$gte": new_approach * visits_per_stamp}}
        ))
        for cust in candidates:
            try:
                _evaluate_reward_state_and_notify(cust, tenant_id)
            except Exception as e:
                print(f"Reward eval failed for {cust.get('id')}: {e}")

    return payload

def _geo_passes_follow(tid: str) -> None:
    """Géolocalisation switched on / off or its radius changed: every card of
    the account (all its establishments) is sent again, so a pass on a phone
    gains or loses the shop's locations now, not at its next visit (user,
    2026-10-15: switched off, the lock screen still said « Vous êtes près de… »)."""
    try:
        from features import wallet_passes as _WP
        serials = [c["barcode_id"] for c in db.customers.find({"tenant_id": tid, "barcode_id": {"$exists": True}},
                                                               {"_id": 0, "barcode_id": 1}) if c.get("barcode_id")]
        _WP.queue_refresh(tid, serials, design_changed=True)
        _WP.drain_refresh(tid)
    except Exception as exc:                 # a refresh never fails the switch
        print(f"geo: passes not refreshed ({exc})")


@app.put("/api/owner/settings/geo")
def update_owner_geo_settings(
    req: Dict[str, Any],
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Owner-controlled subset of geo settings.
    Owners can adjust radius / cooldown / on-off for their own tenant.
    `vip_geo_only` stays admin-only — owners can't escalate audience scope.
    """
    update_data: Dict[str, Any] = {}
    if "geo_enabled" in req:
        update_data["geo_enabled"] = bool(req["geo_enabled"])
    if "geo_radius_meters" in req:
        try:
            r = int(req["geo_radius_meters"])
            update_data["geo_radius_meters"] = max(50, min(r, 2000))
        except Exception:
            pass
    if "geo_cooldown_days" in req:
        try:
            c = int(req["geo_cooldown_days"])
            update_data["geo_cooldown_days"] = max(1, min(c, 30))
        except Exception:
            pass
    if not update_data:
        raise HTTPException(status_code=400, detail="No editable field provided")
    db.tenants.update_one({"id": token_data.tenant_id}, {"$set": update_data})
    if "geo_enabled" in update_data or "geo_radius_meters" in update_data:
        _geo_passes_follow(token_data.tenant_id)
    tenant = db.tenants.find_one({"id": token_data.tenant_id})
    if tenant:
        tenant.pop("_id", None)
    return tenant or {}


@app.put("/api/admin/tenants/{tenant_id}/geo")
def update_geo_settings(
    tenant_id: str,
    req: Dict[str, Any],
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Update geo settings for a tenant. SUPER ADMIN ONLY.

    Accepts:
      - geo_enabled (bool)         — master switch for proximity pushes
      - geo_radius_meters (int)    — push range around a branch
      - geo_cooldown_days (int)    — min days between pushes per customer
      - vip_geo_only (bool)        — restrict proximity pushes to VIP tier only
                                     (owners CANNOT change this — admin-only)
    """
    update_data = {}
    if "geo_enabled" in req:
        update_data["geo_enabled"] = bool(req["geo_enabled"])
    if "geo_radius_meters" in req:
        update_data["geo_radius_meters"] = req["geo_radius_meters"]
    if "geo_cooldown_days" in req:
        update_data["geo_cooldown_days"] = req["geo_cooldown_days"]
    if "vip_geo_only" in req:
        update_data["vip_geo_only"] = bool(req["vip_geo_only"])

    result = db.tenants.update_one({"id": tenant_id}, {"$set": update_data})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Tenant not found")
    if "geo_enabled" in update_data or "geo_radius_meters" in update_data:
        _geo_passes_follow(tenant_id)

    tenant = db.tenants.find_one({"id": tenant_id})
    tenant.pop("_id", None)
    return tenant

@app.get("/api/admin/analytics")
def get_admin_analytics(token_data: TokenData = Depends(require_admin("analytics"))):
    """Admin analytics dashboard"""
    tenant_count = db.tenants.count_documents({"is_active": {"$ne": False}})
    customer_count = db.customers.count_documents({})
    visit_count = db.visits.count_documents({})

    # Calculate monthly revenue
    tenants = list(db.tenants.find({"is_active": {"$ne": False}}))
    monthly_revenue = sum(tenant_price(t) for t in tenants)

    # Active tenants in last 30 days. Intersect with the active-tenants set
    # so we never count a visit whose tenant_id refers to a deactivated or
    # deleted tenant — that's how we previously got "22 active out of 21
    # total" (an orphan tenant_id in db.visits).
    thirty_days_ago = datetime.now(timezone.utc) - timedelta(days=30)
    active_ids = {t["id"] for t in tenants}
    visited_recently = set(db.visits.distinct(
        "tenant_id",
        {"created_at": {"$gte": thirty_days_ago}}
    ))
    active_count = len(visited_recently & active_ids)

    return {
        "total_tenants": tenant_count,
        "total_customers": customer_count,
        "total_visits": visit_count,
        "monthly_revenue": monthly_revenue,
        "active_tenants_30d": active_count
    }

@app.get("/api/admin/detailed-analytics")
def get_admin_detailed_analytics(token_data: TokenData = Depends(require_admin("analytics"))):
    """Enhanced admin analytics — platform-wide aggregates across ALL tenants.
    Uses MongoDB aggregation to stay at ~3 round-trips total (instead of 1 per tenant)."""
    tenants = list(db.tenants.find({"is_active": {"$ne": False}}))
    all_customers = list(db.customers.find({}))

    # ONE aggregation for per-tenant visit counts (vs one count per tenant)
    visits_by_tenant = {
        doc["_id"]: doc["count"]
        for doc in db.visits.aggregate([
            {"$group": {"_id": "$tenant_id", "count": {"$sum": 1}}}
        ])
    }
    all_visits_count = sum(visits_by_tenant.values())

    # --- Plans distribution (include chain) ---
    plan_counts = {"basic": 0, "gold": 0, "vip": 0, "chain": 0}
    for t in tenants:
        plan = t.get("plan", "basic")
        if plan in plan_counts:
            plan_counts[plan] += 1
    plans_distribution = [
        {"name": "Basic", "value": plan_counts["basic"]},
        {"name": "Gold", "value": plan_counts["gold"]},
        {"name": "VIP", "value": plan_counts["vip"]},
        {"name": "Chain", "value": plan_counts["chain"]},
    ]

    # --- Tier distribution across platform ---
    tier_counts = {"bronze": 0, "silver": 0, "gold": 0}
    for c in all_customers:
        t = (c.get("tier") or "bronze").lower()
        if t in tier_counts:
            tier_counts[t] += 1
    tier_distribution = [
        {"name": "Bronze", "value": tier_counts["bronze"]},
        {"name": "Silver", "value": tier_counts["silver"]},
        {"name": "Gold",   "value": tier_counts["gold"]},
    ]

    # --- Acquisition sources across platform (services/sources) ---
    from services import sources as _src
    acq_counts: Dict[str, int] = {}
    for c in all_customers:
        k = _src.key_of(c)
        acq_counts[k] = acq_counts.get(k, 0) + 1
    acquisition_sources = [
        {"name": _src.label(k), "value": v, "raw": k}
        for k, v in sorted(acq_counts.items(), key=lambda kv: kv[1], reverse=True)
    ]

    # --- GPS breakdown ---
    geo_enabled = sum(1 for t in tenants if t.get("geo_enabled"))
    gps_breakdown = [
        {"name": "GPS Enabled",  "value": geo_enabled},
        {"name": "GPS Disabled", "value": max(len(tenants) - geo_enabled, 0)},
    ]

    # --- Real growth: tenants created per month, last 6 months ---
    now = datetime.now(timezone.utc)
    growth = []
    for back in range(5, -1, -1):
        month_start = (now.replace(day=1) - timedelta(days=back * 30)).replace(day=1)
        next_month = (month_start + timedelta(days=32)).replace(day=1)
        cnt = sum(
            1 for t in tenants
            if t.get("created_at") and month_start <= t["created_at"] < next_month
        )
        growth.append({"month": month_start.strftime("%b"), "tenants": cnt, "iso": month_start.strftime("%Y-%m")})

    # --- Top & bottom performers (all in-memory, NO per-tenant DB calls) ---
    # Bucket customers by tenant ONCE
    customers_by_tenant = {}
    for c in all_customers:
        customers_by_tenant.setdefault(c.get("tenant_id"), []).append(c)

    perf = []
    for t in tenants:
        tid = t["id"]
        t_customers = customers_by_tenant.get(tid, [])
        cust_count = len(t_customers)
        total_visits = visits_by_tenant.get(tid, 0)
        total_rev = round(sum(c.get("total_amount_paid", 0) for c in t_customers), 2)
        avg_pts = round(sum(c.get("points", 0) for c in t_customers) / max(cust_count, 1), 1) if cust_count else 0
        perf.append({
            "id": tid,
            "name": t.get("name"),
            "plan": t.get("plan", "basic"),
            "customers": cust_count,
            "visits": total_visits,
            "revenue": total_rev,
            "avg_points": avg_pts,
            "geo_enabled": bool(t.get("geo_enabled")),
        })
    perf_sorted = sorted(perf, key=lambda x: x["visits"], reverse=True)

    # --- Platform totals ---
    total_revenue_month = sum(tenant_price(t) for t in tenants)
    total_customer_spend = round(sum(c.get("total_amount_paid", 0) for c in all_customers), 2)

    return {
        "totals": {
            "tenants": len(tenants),
            "customers": len(all_customers),
            "visits": all_visits_count,
            "subscription_revenue_month": total_revenue_month,
            "customer_spend_all_time": total_customer_spend,
        },
        "plans_distribution": plans_distribution,
        "tier_distribution": tier_distribution,
        "acquisition_sources": acquisition_sources,
        "gps_breakdown": gps_breakdown,
        "growth": growth,
        "tenant_performance": perf_sorted,
    }

@app.get("/api/admin/tenants-by-plan/{plan}")
def get_tenants_by_plan(
    plan: str,
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Get list of tenants for a specific plan tier"""
    if plan not in ["basic", "gold", "vip", "chain"]:
        raise HTTPException(status_code=400, detail="Invalid plan")

    tenants = list(db.tenants.find({"plan": plan, "is_active": {"$ne": False}}))

    result = []
    for t in tenants:
        t.pop("_id", None)
        customer_count = db.customers.count_documents({"tenant_id": t["id"]})
        total_visits = db.visits.count_documents({"tenant_id": t["id"]})
        t["customer_count"] = customer_count
        t["total_visits"] = total_visits
        # Calculate avg_points from customers
        customers = list(db.customers.find({"tenant_id": t["id"]}))
        avg_points = sum(c.get("points", c.get("visits", 0) * 10) for c in customers) / max(len(customers), 1) if customers else 0
        t["avg_points"] = round(avg_points, 1)
        result.append(t)

    return result

@app.get("/api/admin/tenants-by-tier/{tier}")
def get_tenants_by_tier(
    tier: str,
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Rank tenants by how many customers they have at a given loyalty tier."""
    tier = tier.lower()
    if tier not in ["bronze", "silver", "gold"]:
        raise HTTPException(status_code=400, detail="Invalid tier")

    tenants = list(db.tenants.find({"is_active": {"$ne": False}}))
    out = []
    for t in tenants:
        t.pop("_id", None)
        tier_cust = db.customers.count_documents({"tenant_id": t["id"], "tier": tier})
        if tier_cust == 0:
            continue
        out.append({
            "id": t["id"],
            "name": t.get("name"),
            "plan": t.get("plan", "basic"),
            "tier_customer_count": tier_cust,
            "total_customers": db.customers.count_documents({"tenant_id": t["id"]}),
        })
    return sorted(out, key=lambda x: x["tier_customer_count"], reverse=True)

@app.get("/api/admin/tenants-by-acquisition/{source}")
def get_tenants_by_acquisition(
    source: str,
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """Rank tenants by how many customers they've acquired via a specific channel."""
    tenants = list(db.tenants.find({"is_active": {"$ne": False}}))
    out = []
    for t in tenants:
        t.pop("_id", None)
        cnt = db.customers.count_documents({"tenant_id": t["id"], "acquisition_source": source})
        if cnt == 0:
            continue
        out.append({
            "id": t["id"],
            "name": t.get("name"),
            "plan": t.get("plan", "basic"),
            "acquisition_count": cnt,
            "total_customers": db.customers.count_documents({"tenant_id": t["id"]}),
        })
    return sorted(out, key=lambda x: x["acquisition_count"], reverse=True)

@app.get("/api/admin/tenants-by-geo/{enabled}")
def get_tenants_by_geo(
    enabled: str,
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """List tenants with geolocation enabled/disabled."""
    want_enabled = enabled.lower() in ("1", "true", "yes", "enabled", "on")
    tenants = list(db.tenants.find({"is_active": {"$ne": False}, "geo_enabled": want_enabled}))
    out = []
    for t in tenants:
        t.pop("_id", None)
        out.append({
            "id": t["id"],
            "name": t.get("name"),
            "plan": t.get("plan", "basic"),
            "customer_count": db.customers.count_documents({"tenant_id": t["id"]}),
            "total_visits": db.visits.count_documents({"tenant_id": t["id"]}),
            "geo_radius_meters": t.get("geo_radius_meters"),
        })
    return out

@app.get("/api/admin/tenants-by-month/{iso_month}")
def get_tenants_by_month(
    iso_month: str,
    token_data: TokenData = Depends(require_admin("commerces"))
):
    """List tenants created in a given month (format YYYY-MM)."""
    try:
        year, month = iso_month.split("-")
        year, month = int(year), int(month)
    except Exception:
        raise HTTPException(status_code=400, detail="iso_month must be YYYY-MM")

    month_start = datetime(year, month, 1, tzinfo=timezone.utc)
    next_month = (month_start + timedelta(days=32)).replace(day=1)

    tenants = list(db.tenants.find({
        "is_active": {"$ne": False},
        "created_at": {"$gte": month_start, "$lt": next_month}
    }))
    out = []
    for t in tenants:
        t.pop("_id", None)
        out.append({
            "id": t["id"],
            "name": t.get("name"),
            "plan": t.get("plan", "basic"),
            "customer_count": db.customers.count_documents({"tenant_id": t["id"]}),
            "created_at": t.get("created_at"),
        })
    return out

@app.post("/api/admin/ai-query")
def admin_ai_query(req: AIQueryRequest, token_data: TokenData = Depends(require_admin("ai", write=False))):
    """Mock admin AI assistant"""
    return {
        "reply": "Intel Suggestion: Based on analytics, consider upgrading underperforming tenants to Gold tier. Most growth is coming from the café sector. Would you like me to draft upgrade recommendations?",
        "mode": "mock"
    }

# ========================
# OWNER ENDPOINTS
# ========================

@app.get("/api/owner/tenant")
def get_tenant(token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager", "staff"]))):
    """Return the tenant doc for whoever is authenticated. Available to all
    in-tenant roles so the sidebar can show "you are managing/working at X"
    — no more confusion when an owner has multiple tenants or a staff is
    in the wrong account."""
    t = db.tenants.find_one({"id": token_data.tenant_id})
    if t:
        t.pop("_id", None)
        # Ship the EFFECTIVE limits with the tenant. The dashboard used to
        # carry its own hardcoded {basic:500, gold:2000, vip:10000} table,
        # left over from a plan structure that no longer exists — so the
        # "objectif du plan" gauge showed a ceiling the backend does not
        # enforce, and silver (absent from that table) silently fell back to
        # 2000 while joining is actually blocked at 1000. This is computed by
        # the same get_plan_features() the enforcement uses, admin overrides
        # included, so the number on screen is the number that applies.
        try:
            t["plan_features"] = features_for(t)
        except Exception as _e:
            print(f"get_tenant: plan_features failed: {_e}")
    return t

# What the owner may change through PUT /api/owner/tenant: the shop's contact
# details, nothing else (audit 2026-12-21). The plan changes through payment,
# the link name through Lien d'inscription (its own checks), the stores
# through Établissements, the status through the super admin.
TENANT_CONTACT_FIELDS = {"name": 120, "address": 300, "phone": 40, "website": 300}


@app.put("/api/owner/tenant")
def update_tenant(body: Dict[str, Any], token_data: TokenData = Depends(require_role(["business_owner"]))):
    if body.get("id") not in (None, "", token_data.tenant_id):
        raise HTTPException(status_code=403, detail="Forbidden")
    changes: Dict[str, str] = {}
    for field, most in TENANT_CONTACT_FIELDS.items():
        if field not in body or body[field] is None:
            continue
        value = body[field]
        if not isinstance(value, str):
            raise HTTPException(status_code=400, detail=f"« {field} » doit être un texte.")
        value = value.strip()
        if len(value) > most:
            raise HTTPException(status_code=400, detail=f"« {field} » : {most} caractères au plus.")
        if field == "name" and not value:
            raise HTTPException(status_code=400, detail="Le nom ne peut pas être vide.")
        changes[field] = value
    if changes:
        db.tenants.update_one({"id": token_data.tenant_id}, {"$set": changes})
    t = db.tenants.find_one({"id": token_data.tenant_id}, {"_id": 0, "id": 1, "slug": 1, **{f: 1 for f in TENANT_CONTACT_FIELDS}}) or {}
    return t

# The fields the customer-list pages actually read (Clients legacy table, CSV
# export, campaign composer, analytics). Everything else on the document —
# notes, brain profile, wallet keys, AI fields — stays server-side: on
# 2026-11-12 this endpoint shipped 1.4 MB (828 full docs) per call in
# production, on every composer keystroke.
CUSTOMER_LIST_FIELDS = (
    "id", "barcode_id", "name", "email", "phone", "tier", "visits", "points",
    "total_amount_paid", "acquisition_source", "postal_code", "city",
    "created_at", "join_date", "member_since", "last_visit_date",
    "pass_issued", "branch_id", "birthday",
)

@app.get("/api/owner/customers")
def list_customers(
    response: Response,
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    # Pagination — applied AFTER every filter below, newest customer first.
    # X-Total-Count on the response says how many matched in all. Without
    # `limit` the whole (slim) list still comes, so saved segments, the CSV
    # export and the legacy analytics keep working unchanged.
    limit: Optional[int] = Query(None, ge=1, le=500),
    offset: int = Query(0, ge=0),
    tier: Optional[str] = Query(None),
    tiers: Optional[str] = Query(None),       # CSV of tiers: "silver,gold,vip"
    min_visits: Optional[int] = Query(None),
    max_visits: Optional[int] = Query(None),
    min_amount: Optional[float] = Query(None),
    max_amount: Optional[float] = Query(None),
    min_avg_ticket: Optional[float] = Query(None),
    postal_code: Optional[str] = Query(None),
    postal_codes: Optional[str] = Query(None),  # CSV of postal codes
    city: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    sources: Optional[str] = Query(None),        # CSV of sources
    search: Optional[str] = Query(None),
    branch_id: Optional[str] = Query(None),
    has_wallet_pass: Optional[bool] = Query(None),
    active_30d: Optional[bool] = Query(None),
    created_within_days: Optional[int] = Query(None),
    cards_filled: Optional[bool] = Query(None),
    has_birthday_this_month: Optional[bool] = Query(None),
    redeemed_reward: Optional[bool] = Query(None),  # True → has redeemed at least once
    # Wallet-card state filters (mutually exclusive with each other but combinable with any other filter)
    wallet_state: Optional[str] = Query(None),       # 'active' | 'deleted' | 'never_added'
    # Loyalty rate buckets (driven by customer_status_config visits-per-month)
    loyalty_bucket: Optional[str] = Query(None),     # 'loyal' | 'regular'
    # Pre-built time-of-day segments. Resolves against db.visits timestamps.
    # "lunch"    → majority of visits between 11:00 and 14:30
    # "evening"  → majority of visits between 17:00 and 22:00
    # "weekend"  → majority on Sat/Sun
    # "weekday"  → majority on Mon-Fri
    time_segment: Optional[str] = Query(None),
    # Inactivity window filters — "about to lose" uses min=14 & max=29;
    # "inactive" uses min=30 (no upper bound).
    inactive_days_min: Optional[int] = Query(None),
    inactive_days_max: Optional[int] = Query(None),
):
    """List customers with advanced filtering. Supports branch filtering + click-to-drill segments from the dashboard."""
    # Make sure branch filtering actually returns rows for this tenant.
    if branch_id:
        _ensure_branch_assignments(token_data.tenant_id)
    query = {"tenant_id": token_data.tenant_id}

    # Tiers — either one ("?tier=gold") or many ("?tiers=silver,gold,vip")
    if tiers:
        tier_list = [t.strip().lower() for t in tiers.split(",") if t.strip()]
        if tier_list:
            query["tier"] = {"$in": tier_list}
    elif tier:
        query["tier"] = tier
    if min_visits is not None:
        query.setdefault("visits", {})["$gte"] = min_visits
    if max_visits is not None:
        query.setdefault("visits", {})["$lte"] = max_visits
    if min_amount is not None:
        query.setdefault("total_amount_paid", {})["$gte"] = min_amount
    if max_amount is not None:
        query.setdefault("total_amount_paid", {})["$lte"] = max_amount
    # Postal codes — one ("?postal_code=75001") or many ("?postal_codes=75001,75002")
    if postal_codes:
        pcs = [p.strip() for p in postal_codes.split(",") if p.strip()]
        if pcs:
            query["postal_code"] = {"$in": pcs}
    elif postal_code:
        query["postal_code"] = postal_code
    if city:
        # Case-insensitive partial city match — "par" → Paris
        query["city"] = {"$regex": city, "$options": "i"}
    # Acquisition sources — one or many
    if sources:
        src_list = [s.strip() for s in sources.split(",") if s.strip()]
        if src_list:
            query["acquisition_source"] = {"$in": src_list}
    elif source:
        query["acquisition_source"] = source
    if branch_id:
        # Multi-store: a customer "belongs to" a branch if they've ever visited
        # there — not just because their first scan happened there.
        ids_at_branch = _customer_ids_who_visited_branch(token_data.tenant_id, branch_id)
        if ids_at_branch:
            existing_ids = query.get("id")
            if isinstance(existing_ids, dict) and "$in" in existing_ids:
                # Intersect with any pre-existing id filter
                query["id"] = {"$in": [i for i in existing_ids["$in"] if i in set(ids_at_branch)]}
            else:
                query["id"] = {"$in": ids_at_branch}
        else:
            query["id"] = {"$in": []}     # no visits at this branch yet → empty list
    # Birthday in the current calendar month (owner-facing celebration segment)
    if has_birthday_this_month is True:
        query["birthday"] = {"$regex": f"^{datetime.now(timezone.utc).strftime('%m')}"}
    # Customers who've ever redeemed a reward
    if redeemed_reward is True:
        query["rewards_redeemed_count"] = {"$gte": 1}
    elif redeemed_reward is False:
        query["$or"] = (query.get("$or") or []) + [
            {"rewards_redeemed_count": {"$exists": False}},
            {"rewards_redeemed_count": {"$eq": 0}},
        ]
    if has_wallet_pass is True:
        query["pass_issued"] = True
    elif has_wallet_pass is False:
        query["pass_issued"] = {"$ne": True}
    # Wallet-card state — mutually exclusive 3-bucket split:
    #   active       → pass_issued True  AND  card_deleted_at unset
    #   deleted      → card_deleted_at set (regardless of pass_issued)
    #   never_added  → pass_issued NOT True  AND  card_deleted_at unset
    if wallet_state == 'active':
        query["pass_issued"] = True
        query["card_deleted_at"] = {"$exists": False}
    elif wallet_state == 'deleted':
        query["card_deleted_at"] = {"$exists": True, "$ne": None}
    elif wallet_state == 'never_added':
        query["pass_issued"] = {"$ne": True}
        query["card_deleted_at"] = {"$exists": False}
    if active_30d is True:
        query["last_visit_date"] = {"$gte": datetime.now(timezone.utc) - timedelta(days=30)}
    if created_within_days is not None and created_within_days > 0:
        query["created_at"] = {"$gte": datetime.now(timezone.utc) - timedelta(days=created_within_days)}
    # Inactivity window:
    #   inactive_days_min=30 → last_visit_date <= now-30d (OR never visited)
    #   inactive_days_min=14, inactive_days_max=29 → last_visit_date between 14–29 days ago
    if inactive_days_min is not None and inactive_days_min > 0:
        now_utc = datetime.now(timezone.utc)
        upper = now_utc - timedelta(days=inactive_days_min)
        lv = {"$lte": upper}
        if inactive_days_max is not None and inactive_days_max >= inactive_days_min:
            lv["$gte"] = now_utc - timedelta(days=inactive_days_max)
        query["last_visit_date"] = lv

    projection = {f: 1 for f in CUSTOMER_LIST_FIELDS}
    projection["_id"] = 0
    customers = list(db.customers.find(query, projection))

    # "Cards filled" filter: a customer has filled at least one card (visits >= reward threshold)
    if cards_filled is True:
        tpl = db.card_templates.find_one({"tenant_id": token_data.tenant_id}) or {}
        reward_threshold = tpl.get("reward_threshold_stamps", 10)
        visits_per_stamp = tpl.get("visits_per_stamp", 1)
        needed = max(reward_threshold * visits_per_stamp, 1)
        customers = [c for c in customers if c.get("visits", 0) >= needed]

    # Loyalty-bucket filter — visits-per-month rate vs configured thresholds.
    # Loyal: rate >= loyal_visits_per_month
    # Regular: regular_visits_per_month <= rate < loyal_visits_per_month
    if loyalty_bucket in ('loyal', 'regular'):
        try:
            sc = db.customer_status_config.find_one({"tenant_id": token_data.tenant_id}) or {}
        except Exception:
            sc = {}
        loyal_min = int(sc.get("loyal_visits_per_month") or 4)
        regular_min = int(sc.get("regular_visits_per_month") or 2)
        now_utc = datetime.now(timezone.utc)
        def _vpm(c):
            ca = c.get("created_at")
            visits = int(c.get("visits") or 0)
            if not ca or visits <= 0:
                return 0.0
            days_since = max((now_utc - ca).days, 1)
            return visits * 30.0 / days_since
        if loyalty_bucket == 'loyal':
            customers = [c for c in customers if _vpm(c) >= loyal_min]
        else:
            customers = [c for c in customers if regular_min <= _vpm(c) < loyal_min]

    # Average ticket floor — for spotting "big basket" customers regardless of
    # visit count. Computed from (total_amount_paid / visits).
    if min_avg_ticket is not None and min_avg_ticket > 0:
        customers = [
            c for c in customers
            if (c.get("visits", 0) or 0) > 0 and
               (c.get("total_amount_paid", 0) or 0) / max(c.get("visits", 1), 1) >= min_avg_ticket
        ]

    # Time-of-day / day-of-week segmentation — resolved against each customer's
    # actual visit times. We fetch a mini visit-time histogram once and then
    # require that >= 50% of a customer's visits land in the chosen window.
    if time_segment:
        ts = (time_segment or "").strip().lower()
        cust_ids = [c.get("id") for c in customers if c.get("id")]
        if cust_ids and ts in {"lunch", "evening", "morning", "weekend", "weekday"}:
            # One aggregation: per-customer counts for {total, in_window}.
            # We build window-membership in Python to avoid dialect-specific
            # $expr gymnastics.
            dow_is_weekend = {1, 7}  # Mongo $dayOfWeek: 1=Sun, 7=Sat
            def in_window(dow, hour):
                if ts == "lunch":   return 11 <= hour <= 14
                if ts == "evening": return 17 <= hour <= 22
                if ts == "morning": return 6 <= hour <= 10
                if ts == "weekend": return dow in dow_is_weekend
                if ts == "weekday": return dow not in dow_is_weekend
                return False
            tally = {}  # customer_id -> [in_window_count, total_count]
            for row in db.visits.aggregate([
                {"$match": {"tenant_id": token_data.tenant_id, "customer_id": {"$in": cust_ids},
                            "visit_time": {"$ne": None}}},
                {"$project": {
                    "customer_id": 1,
                    "dow": {"$dayOfWeek": "$visit_time"},
                    "hour": {"$hour": "$visit_time"},
                }},
            ]):
                cid = row["customer_id"]
                t = tally.setdefault(cid, [0, 0])
                t[1] += 1
                if in_window(row.get("dow", 0), row.get("hour", -1)):
                    t[0] += 1
            def qualifies(cid):
                v = tally.get(cid)
                if not v or v[1] == 0:
                    return False
                return (v[0] / v[1]) >= 0.5 and v[1] >= 2  # need ≥ 2 visits to call a pattern
            customers = [c for c in customers if qualifies(c.get("id"))]

    # Client-side search filtering for name/email
    if search:
        search_lower = search.lower()
        customers = [c for c in customers if search_lower in c.get("name", "").lower() or search_lower in c.get("email", "").lower()]

    # Newest first — a stable order, so pages never repeat or skip a customer.
    def _created_ts(c):
        v = c.get("created_at")
        if isinstance(v, datetime):
            return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).timestamp()
        if isinstance(v, str):
            try:
                return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return 0.0
        return 0.0
    customers.sort(key=lambda c: (_created_ts(c), c.get("id") or ""), reverse=True)

    total = len(customers)
    response.headers["X-Total-Count"] = str(total)
    if offset:
        customers = customers[offset:]
    if limit is not None:
        customers = customers[:limit]
    return customers

def _campaign_performance_rollup(t_id: str, c: Dict[str, Any]) -> Dict[str, Any]:
    """Item 22 — compute revenue + lift attributable to a single campaign.

    Logic in plain English:
      • attributed_visits = visits we already credited to this campaign in the
        15-day post-send window (already maintained on the doc).
      • avg_ticket        = tenant-wide average basket from total_amount_paid /
        total_visits across all customers.
      • revenue_attributed = attributed_visits × avg_ticket.
      • baseline_visits   = visits these same recipients made in the 15 days
        BEFORE the campaign was sent. That's the "what would have happened
        anyway" floor.
      • lift_visits       = attributed_visits - baseline_visits. Negative means
        the campaign didn't move the needle.
      • lift_pct          = lift_visits / baseline_visits.
    """
    out = {
        "attributed_visits": int(c.get("visits_from_campaign") or 0),
        "baseline_visits": 0,
        "lift_visits": 0,
        "lift_pct": 0,
        "revenue_attributed": 0,
        "avg_ticket": 0,
    }

    # Tenant-wide avg ticket — quick aggregate, fine to compute on every list call.
    try:
        agg = list(db.customers.aggregate([
            {"$match": {"tenant_id": t_id, "deleted_at": {"$exists": False}}},
            {"$group": {
                "_id": None,
                "total_paid": {"$sum": {"$ifNull": ["$total_amount_paid", 0]}},
                "total_visits": {"$sum": {"$ifNull": ["$visits", 0]}},
            }},
        ]))
        if agg and agg[0].get("total_visits"):
            out["avg_ticket"] = round(float(agg[0]["total_paid"]) / float(agg[0]["total_visits"]), 2)
    except Exception:
        pass

    out["revenue_attributed"] = round(out["attributed_visits"] * out["avg_ticket"], 2)

    # Baseline: visits by the same recipients in the 15 days BEFORE sent_at.
    sent_at = c.get("sent_at")
    recipient_ids = c.get("recipient_ids") or []
    if sent_at and recipient_ids:
        try:
            window_start = sent_at - timedelta(days=15)
            baseline = db.visits.count_documents({
                "tenant_id": t_id,
                "customer_id": {"$in": recipient_ids},
                "visit_time": {"$gte": window_start, "$lt": sent_at},
            })
            out["baseline_visits"] = int(baseline)
        except Exception:
            pass

    out["lift_visits"] = out["attributed_visits"] - out["baseline_visits"]
    if out["baseline_visits"] > 0:
        out["lift_pct"] = round(out["lift_visits"] / out["baseline_visits"] * 100, 1)
    elif out["attributed_visits"] > 0:
        # No prior visits but post-send activity → flag as net-new traffic
        out["lift_pct"] = None  # frontend renders as "net new"

    return out


@app.get("/api/owner/campaigns")
def list_campaigns(token_data: TokenData = Depends(require_role(["business_owner"]))):
    """List campaigns for tenant — each row gets a performance roll-up
    (attributed visits, baseline, lift, revenue) for item 22 cards."""
    t_id = token_data.tenant_id
    campaigns = list(db.campaigns.find({"tenant_id": t_id}))
    for c in campaigns:
        c.pop("_id", None)
        c["performance"] = _campaign_performance_rollup(t_id, c)
        c.pop("holdout_ids", None)       # the groupe témoin: counts only, never who (audit 2026-10-26)
    return campaigns

@app.post("/api/owner/campaigns")
def create_campaign(
    req: Dict[str, Any],
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Create campaign for tenant"""
    # Normalize and validate the channel/source label if provided
    raw_source = (req.get("source") or "").strip().lower() or None
    # FidClic delivers via wallet push and email today. We keep the schema
    # tolerant of legacy / external channel labels, but the composer only
    # surfaces push + email + other to avoid promising channels we don't ship.
    ALLOWED_CAMPAIGN_SOURCES = {"push", "email", "other"}
    source = raw_source if raw_source in ALLOWED_CAMPAIGN_SOURCES else None
    # Accept either `message` (frontend convention) or `content` (canonical)
    body_content = req.get("content") or req.get("message") or ""
    from features.campaigns_page import _trade_rules     # loi Évin, no CBD health claim
    _trade_rules(token_data.tenant_id, req.get("name"), body_content)
    campaign = Campaign(
        id=str(uuid.uuid4()),
        tenant_id=token_data.tenant_id,
        name=req.get("name", "New Campaign"),
        content=body_content,
        filters=req.get("filters", {}),
        status=req.get("status", "draft"),
        source=source,
        image_url=req.get("image_url") or None,
    )
    db.campaigns.insert_one(campaign.model_dump())
    return campaign.model_dump()

@app.put("/api/owner/campaigns/{campaign_id}")
def update_campaign(
    campaign_id: str,
    req: Dict[str, Any],
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Edit an existing campaign — only drafts are editable.

    Once a campaign is sent we lock the document so historical metrics
    (delivered_count, opens_unique, recipient_ids, etc.) can't be rewritten
    after the fact. Mutable fields on a draft: name, content, filters,
    source, image_url. Status is intentionally not editable here — sending
    happens through the dedicated /send endpoint which also recomputes
    targeted_count and delivered_count.
    """
    campaign_dict = db.campaigns.find_one({"id": campaign_id, "tenant_id": token_data.tenant_id})
    if not campaign_dict:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign_dict.get("status") != "draft":
        raise HTTPException(status_code=400, detail="Only draft campaigns can be edited")

    update_doc = {}
    if "name" in req:
        update_doc["name"] = (req.get("name") or "").strip() or "Untitled Campaign"
    # Accept either `message` (frontend convention) or `content` (canonical)
    if "content" in req or "message" in req:
        update_doc["content"] = req.get("content") or req.get("message") or ""
    if "filters" in req:
        update_doc["filters"] = req.get("filters") or {}
    if "source" in req:
        raw_source = (req.get("source") or "").strip().lower() or None
        ALLOWED_CAMPAIGN_SOURCES = {"push", "email", "other"}
        update_doc["source"] = raw_source if raw_source in ALLOWED_CAMPAIGN_SOURCES else None
    if "image_url" in req:
        # Empty string ⇒ user removed the image. Pass through as None.
        update_doc["image_url"] = req.get("image_url") or None

    if not update_doc:
        # Nothing to change — return the current state without touching storage.
        campaign_dict.pop("_id", None)
        campaign_dict.pop("holdout_ids", None)
        return campaign_dict

    db.campaigns.update_one({"id": campaign_id}, {"$set": update_doc})
    refreshed = db.campaigns.find_one({"id": campaign_id})
    refreshed.pop("_id", None)
    refreshed.pop("holdout_ids", None)
    return refreshed

@app.post("/api/owner/campaigns/{campaign_id}/send")
def send_campaign(
    campaign_id: str,
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Send campaign - mark as sent and record metrics"""
    campaign_dict = db.campaigns.find_one({"id": campaign_id, "tenant_id": token_data.tenant_id})
    if not campaign_dict:
        raise HTTPException(status_code=404, detail="Campaign not found")
    # A campaign written by Campagnes (compose) has its audience in
    # recipient_ids and no filters: sent from here it would reach EVERY
    # customer. It is sent from Campagnes only.
    if campaign_dict.get("channels") is not None or campaign_dict.get("audience_label"):
        raise HTTPException(status_code=409, detail="Cette campagne s'envoie depuis la page Campagnes.")

    campaign = Campaign(**campaign_dict)

    # Calculate targeted customers based on filters
    query = {"tenant_id": token_data.tenant_id}
    filters = campaign.filters

    if filters.get("tier"):
        query["tier"] = filters["tier"]
    if filters.get("min_visits"):
        query["visits"] = {"$gte": filters["min_visits"]}
    if filters.get("min_points"):
        query["points"] = {"$gte": filters["min_points"]}
    if filters.get("postal_code"):
        query["postal_code"] = filters["postal_code"]
    if filters.get("min_amount_paid"):
        query["total_amount_paid"] = {"$gte": filters["min_amount_paid"]}
    if filters.get("city"):
        query["city"] = filters["city"]
    # has_wallet_pass is intentionally ignored: the platform is wallet-only.

    targeted_count = db.customers.count_documents(query)

    # Update campaign
    campaign.status = "sent"
    campaign.sent_at = datetime.now(timezone.utc)
    campaign.targeted_count = targeted_count
    # Send real emails via SendGrid if configured. ALL campaign bodies run through
    # render_template() so {name}, {first_name}, {tier}, {points_to_next_reward},
    # {business_name} etc. substitute per-customer. Uses the shared send_email_to_customer
    # helper so all dispatch paths share the same branded wrapper.
    delivered = 0
    tenant = db.tenants.find_one({"id": token_data.tenant_id}) or {}
    tenant_name = tenant.get("campaign_sender_name") or tenant.get("name") or "Your Business"
    campaign_content_raw = campaign.content or campaign.name
    targeted_customers = list(db.customers.find({"$and": [query, _CS_NOT_PAUSED]}))
    for cust in targeted_customers:
        try:
            rendered_body = render_template(campaign_content_raw, cust, tenant)
            rendered_subject = render_template(campaign.name, cust, tenant)
            # In-card feed first: the customer must find the offer when they
            # open their wallet card, whether or not the push reaches them.
            try:
                db.push_notifications.insert_one({
                    "customer_id": cust["id"],
                    "tenant_id": token_data.tenant_id,
                    "campaign_id": campaign.id,
                    "image_url": campaign.image_url,
                    "title": rendered_subject,
                    "body": rendered_body,
                    "type": "campaign",
                    "sent_at": campaign.sent_at,
                })
            except Exception as _e:
                print(f"Campaign card-feed write failed for {cust.get('id')}: {_e}")
            # Then the real push / SMS.
            if dispatch_to_customer(
                token_data.tenant_id, cust, rendered_subject, rendered_body,
                kind="campaign",
            )["sent"]:
                delivered += 1
        except Exception as e:
            print(f"Campaign send failure for {cust.get('id')}: {e}")

    campaign.delivered_count = delivered

    # Populate recipient_ids with customer IDs from targeted query
    targeted_customers = list(db.customers.find({"$and": [query, _CS_NOT_PAUSED]}))
    campaign.recipient_ids = [c["id"] for c in targeted_customers]

    db.campaigns.update_one(
        {"id": campaign_id},
        {"$set": campaign.model_dump()}
    )

    return campaign.model_dump()

@app.post("/api/owner/campaigns/preview-segment")
def preview_campaign_segment(
    req: Dict[str, Any],
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Preview how many customers match campaign filters"""
    query = {"tenant_id": token_data.tenant_id}
    filters = req.get("filters", {})

    if filters.get("tier"):
        query["tier"] = filters["tier"]
    if filters.get("min_visits"):
        query["visits"] = {"$gte": filters["min_visits"]}
    if filters.get("min_points"):
        query["points"] = {"$gte": filters["min_points"]}
    if filters.get("postal_code"):
        query["postal_code"] = filters["postal_code"]
    if filters.get("min_amount_paid"):
        query["total_amount_paid"] = {"$gte": filters["min_amount_paid"]}
    if filters.get("city"):
        query["city"] = filters["city"]
    # has_wallet_pass intentionally ignored (wallet-only platform).

    count = db.customers.count_documents(query)
    return {"matching_customers": count}

_BARCODE_RE = re.compile(r"(FT-[A-Z0-9]+)", re.I)


def barcode_from(scanned: object) -> str:
    """The card id inside whatever was scanned or typed.

    The QR on a customer's card encodes the card's public URL, not the bare
    id: a phone camera can open a URL, and that is what turns a customer's own
    card into an invitation. The till reads the same QR, so it has to find the
    id inside it. A hand-typed "ft-c7eaa131" still works.
    """
    raw = str(scanned or "").strip()
    if not raw:
        return ""
    found = _BARCODE_RE.search(raw)
    if found:
        return found.group(1).upper()
    # EAN-13 / ITF / Codabar carry digits only: « 20 » + the hex id in decimal
    # (+ EAN's check digit, Codabar's A…A guards) — wallet_passes.numeric_code
    digits = re.fullmatch(r"[A-Da-d]?(20\d{10})\d?[A-Da-d]?", raw.replace(" ", ""))
    if digits:
        n = int(digits.group(1)[2:])
        if n <= 0xFFFFFFFF:
            return f"FT-{n:08X}"
    return raw.rstrip("/").rsplit("/", 1)[-1].split("?")[0].strip().upper()


class ScanRequest(BaseModel):
    barcode_id: str
    points: Optional[int] = None
    amount_paid: float = 0.0
    branch_id: Optional[str] = None  # branch where the scan happened
    # Optional product picker payload — list of { item_id, qty }. When
    # present, the server looks up each item in the tenant_catalog,
    # computes total = sum(qty * price), and OVERRIDES amount_paid with
    # that total. Prices in the request are ignored — server is the
    # source of truth, so a tampered client cannot inflate revenue.
    items: Optional[List[Dict[str, Any]]] = None
    # Stamps from the customer's PAPER card, moved onto the digital one at
    # this scan (user, 2026-10-10). Once per customer, never above a full
    # card; they move the card's meter only — not visits, points or palier.
    # Any: validated by _paper_stamps_check (pydantic would turn `true` into 1)
    paper_stamps: Optional[Any] = None
    # The one offer or reward the till put on this visit (user, 2026-10-13):
    # "offer:<campaign id>" · "card" · "defi:<reward id>". One, never several —
    # the staff picks from a single list. An offer's discount comes off the
    # amount here, where the prices are, not in the browser.
    apply: Optional[str] = None
    # The staff typed a final amount over what the catalogue worked out — the
    # till had the last word (a cash rounding, a gesture). Without this the
    # catalogue's own total always wins, so a tampered browser cannot inflate
    # revenue by sending a number of its own.
    amount_manual: bool = False
    # « Plusieurs personnes » (user, 2026-10-30): one client paid for this many
    # people — the card gets the tampons (and the « points par visite ») of
    # each; it stays ONE visit. Any: validated by features/multi_person.persons
    # (pydantic would turn `true` into 1).
    persons: Optional[Any] = None


# ============================================================
# CATALOG — products and services the business sells. Owners enter this
# at signup (or anytime in Settings → Catalogue) and staff pick from it
# at scan time. The catalog is the source of truth for prices, so the
# scan endpoint can compute revenue without trusting client input.
#
# Storage shape:
#   db.tenant_catalog: {
#     tenant_id: "tenant-...",
#     items: [
#       { id: "uuid", name: "Café crème", price: 2.50, category: "Boisson" },
#       ...
#     ],
#     updated_at: datetime
#   }
# ============================================================
class CatalogItemReq(BaseModel):
    id: Optional[str] = None            # missing on new items
    name: str
    price: float
    category: Optional[str] = None

class CatalogReq(BaseModel):
    items: List[CatalogItemReq]


@app.get("/api/owner/catalog")
def get_owner_catalog(token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager", "staff"]))):
    """Return the tenant's catalog. Staff need it to render the scan-page
    item picker; managers/owners use it for editing."""
    doc = db.tenant_catalog.find_one({"tenant_id": token_data.tenant_id})
    if not doc:
        return {"items": [], "updated_at": None}
    return {
        "items": doc.get("items", []),
        "updated_at": doc.get("updated_at"),
    }


@app.put("/api/owner/catalog")
def put_owner_catalog(
    req: CatalogReq,
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Owner-only: replace the catalog. Server assigns UUIDs to new
    rows so the IDs are stable across edits."""
    # This older editor only knows name / price / category. What the
    # Catalogue produits page adds to a row (photo, description, on/off,
    # dates) is carried over by id, so saving here never erases it.
    existing_doc = db.tenant_catalog.find_one({"tenant_id": token_data.tenant_id}) or {}
    before = {it.get("id"): it for it in existing_doc.get("items") or []}
    cleaned: List[Dict[str, Any]] = []
    for raw in req.items:
        name = (raw.name or "").strip()
        if not name:
            continue
        if raw.price is None or raw.price < 0:
            raise HTTPException(status_code=400, detail=f"Prix invalide pour « {name} »")
        row = {k: v for k, v in (before.get(raw.id) or {}).items()
               if k in ("subtitle", "active", "image_id", "created_at")}
        row.update({
            "id": raw.id or str(uuid.uuid4()),
            "name": name,
            "price": round(float(raw.price), 2),
            "category": (raw.category or "").strip() or None,
        })
        row.setdefault("created_at", datetime.now(timezone.utc))
        cleaned.append(row)
    db.tenant_catalog.update_one(
        {"tenant_id": token_data.tenant_id},
        {"$set": {
            "tenant_id": token_data.tenant_id,
            "items": cleaned,
            "updated_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )
    return {"status": "ok", "items": cleaned}


class CatalogParseMenuReq(BaseModel):
    """Owner uploads a photo of their printed menu (paper, blackboard,
    PDF page screenshot) and the server pipes it through a vision-
    capable LLM to extract a structured list of {name, price, category}.
    The owner can then review/edit before saving via PUT /catalog."""
    image_base64: str           # raw base64 (no data: prefix needed; we strip)
    mime: Optional[str] = None  # 'image/jpeg' / 'image/png' / 'image/webp'
    language: Optional[str] = 'fr'  # 'fr' | 'en' | 'ar' — biases the LLM


def _strip_data_url(b64: str) -> str:
    """Allow either a raw base64 string OR a `data:image/...;base64,XXXX`
    data URL — both forms come through depending on the frontend's
    encoder. Returns the bare base64 chunk."""
    if not b64:
        return ''
    if b64.startswith('data:'):
        comma = b64.find(',')
        if comma >= 0:
            return b64[comma + 1:]
    return b64


class _MeterResp:
    """What the provider helpers read off a `requests` response, from the AI meter."""

    def __init__(self, status: int, data: Optional[dict], text: str):
        self.status_code, self._data, self.text = status, data or {}, text

    def json(self) -> dict:
        return self._data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text[:200]}")


def _meter_post(url: str, *, feature: str, headers: Optional[dict] = None, json: Optional[dict] = None,
                timeout: float = 45) -> "_MeterResp":
    """A provider POST through the AI meter (features/ai_meter): billed to the
    shop, refused at its limit (then HTTP 429, « blocked »)."""
    from features import ai_meter as AM
    prov = ("anthropic" if "anthropic.com" in url else "groq" if "groq.com" in url
            else "nvidia" if "nvidia.com" in url else "openrouter" if "openrouter.ai" in url
            else "gemini" if "googleapis.com" in url else "autre")

    def read(d):
        if d.get("candidates"):
            return "".join(p.get("text", "") for p in ((d["candidates"][0].get("content") or {}).get("parts") or []))
        if d.get("content"):
            return "".join(b.get("text", "") for b in d["content"] if b.get("type") == "text")
        return (((d.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
    m = re.search(r"/models/([^:/?]+):", url)
    model = (json or {}).get("model") or (m.group(1) if m else "")
    data, err = AM.call(prov, model, url, headers or {}, dict(json or {}),
                        feature=feature, timeout=timeout, out_text=read)
    if err == "blocked":
        return _MeterResp(429, None, "blocked: " + (AM.blocked_reason() or ""))
    if err:
        st = int(err.split()[1].rstrip(":")) if err.startswith("HTTP ") and err.split()[1].rstrip(":").isdigit() else 502
        return _MeterResp(st or 502, None, err)
    return _MeterResp(200, data, "")


def _route(feature: str) -> str:
    """Claude's model for this job (Super admin › FIDCLIC AI › Routage)."""
    from features import ai_routing
    return ai_routing.model_for(feature)


def _menu_post(url: str, **kw) -> "_MeterResp":
    return _meter_post(url, feature="menu_import", **kw)


def _recap_post(url: str, **kw) -> "_MeterResp":
    return _meter_post(url, feature="campaign_recap", **kw)


def _call_vision_anthropic(image_b64: str, mime: str, prompt: str) -> tuple:
    """Claude vision — used by the menu-photo → catalogue import.
    Returns (output_text_or_none, error_string), same contract as the others.
    """
    if not ANTHROPIC_API_KEY:
        return None, "ANTHROPIC_API_KEY not set"
    # Anthropic accepts only these four; anything else (heic from an iPhone,
    # a mislabelled upload) is rejected at the API rather than here, so pin
    # the media type to a supported value and let the model cope.
    media = (mime or "image/jpeg").lower()
    if media not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        media = "image/jpeg"
    try:
        import requests as _rq
        r = _menu_post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": ANTHROPIC_VERSION,
                "content-type": "application/json",
            },
            json={
                "model": _route("menu_import"),
                "max_tokens": 4000,                 # a long menu; no temperature: Claude 4.7+ refuses it
                **_llm_extras(_route("menu_import")),
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "image", "source": {
                            "type": "base64", "media_type": media, "data": image_b64,
                        }},
                        {"type": "text", "text": prompt},
                    ],
                }],
            },
            timeout=60,
        )
        if r.status_code >= 400:
            return None, f"anthropic HTTP {r.status_code}: {(r.text or '')[:200]}"
        blocks = r.json().get("content") or []
        return "".join(b.get("text", "") for b in blocks if b.get("type") == "text"), None
    except Exception as e:
        return None, f"anthropic error: {e}"


def _call_vision_nvidia(image_b64: str, mime: str, prompt: str) -> tuple:
    """NVIDIA NIM vision — OpenAI-compatible. Tries the Llama 3.2 11B vision
    model by default (free tier). Returns (output_text_or_none, error_string).
    """
    if not NVIDIA_API_KEY:
        return None, "NVIDIA_API_KEY not set"
    try:
        import requests as _rq
        model = os.environ.get("NVIDIA_VISION_MODEL", "meta/llama-3.2-11b-vision-instruct")
        r = _menu_post(
            "https://integrate.api.nvidia.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {NVIDIA_API_KEY}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json={
                "model": model,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {
                            "url": f"data:{mime or 'image/jpeg'};base64,{image_b64}",
                        }},
                    ],
                }],
                "temperature": 0.1,
                "max_tokens": 1500,
            },
            timeout=45,
        )
        if r.status_code >= 400:
            body = (r.text or "")[:200]
            return None, f"nvidia HTTP {r.status_code}: {body}"
        return r.json().get("choices", [{}])[0].get("message", {}).get("content", ""), None
    except Exception as e:
        return None, f"nvidia error: {e}"


def _call_vision_groq(image_b64: str, mime: str, prompt: str) -> tuple:
    """Groq vision. Default model bumped to the current Llama 4 Scout vision
    model — the previous llama-3.2-11b-vision-preview default was deprecated
    by Groq months ago and silently returned errors, which the chain then
    mis-translated as "no provider configured".
    Returns (output_text_or_none, error_string).
    """
    if not GROQ_API_KEY:
        return None, "GROQ_API_KEY not set"
    try:
        import requests as _rq
        # Current Groq vision-capable models (as of 2026):
        #   meta-llama/llama-4-scout-17b-16e-instruct  ← good default
        #   meta-llama/llama-4-maverick-17b-128e-instruct
        # Owner can override via GROQ_VISION_MODEL env var.
        model = os.environ.get("GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct")
        r = _menu_post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {
                            "url": f"data:{mime or 'image/jpeg'};base64,{image_b64}",
                        }},
                    ],
                }],
                "temperature": 0.1,
                "max_tokens": 1500,
            },
            timeout=45,
        )
        if r.status_code >= 400:
            body = (r.text or "")[:200]
            return None, f"groq HTTP {r.status_code}: {body}"
        return r.json().get("choices", [{}])[0].get("message", {}).get("content", ""), None
    except Exception as e:
        return None, f"groq error: {e}"


def _call_vision_openrouter(image_b64: str, mime: str, prompt: str) -> tuple:
    """OpenRouter — fallback. Returns (output_text_or_none, error_string)."""
    if not OPENROUTER_API_KEY:
        return None, "OPENROUTER_API_KEY not set"
    try:
        import requests as _rq
        model = os.environ.get("OPENROUTER_VISION_MODEL", "meta-llama/llama-3.2-11b-vision-instruct:free")
        r = _menu_post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://app.fidclic.com",
                "X-Title": "FidClic",
            },
            json={
                "model": model,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {
                            "url": f"data:{mime or 'image/jpeg'};base64,{image_b64}",
                        }},
                    ],
                }],
                "temperature": 0.1,
                "max_tokens": 1500,
            },
            timeout=45,
        )
        if r.status_code >= 400:
            body = (r.text or "")[:200]
            return None, f"openrouter HTTP {r.status_code}: {body}"
        return r.json().get("choices", [{}])[0].get("message", {}).get("content", ""), None
    except Exception as e:
        return None, f"openrouter error: {e}"


@app.post("/api/owner/catalog/parse-menu")
def parse_menu_from_photo(
    req: CatalogParseMenuReq,
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Vision-LLM OCR of a menu photo → structured catalog items.
    Falls back across configured providers; if all fail OR no provider
    is configured, returns a clear 503 the frontend can surface."""
    image_b64 = _strip_data_url(req.image_base64 or "")
    if not image_b64 or len(image_b64) < 100:
        raise HTTPException(status_code=400, detail="Image vide ou invalide.")
    # an iPhone's HEIC, a 6 MB photo: a JPEG every vision provider reads (services/vision_image)
    from services.vision_image import for_vision
    image_b64, _mime = for_vision(image_b64, req.mime or "image/jpeg")

    lang_word = {'fr': 'french', 'en': 'english', 'ar': 'arabic'}.get((req.language or 'fr').lower(), 'french')
    # any shop's list, not only a café's: a barber's « Coupe + barbe 29€ » too (2026-10-15)
    prompt = (
        f"You are extracting the products and services, with their prices, from a photo of a {lang_word} "
        "shop's menu or price list (restaurant, café, bakery, hairdresser, barber, beauty salon, shop…), "
        "which may be a printed sheet, a board or a screen. "
        "Return ONLY a JSON array — no prose, no markdown fences. Each item in the array MUST "
        "have these fields: name (string, exactly as written), price (number in euros, no symbol), "
        "category (string: the section of the list the item sits in, as written, e.g. 'Coupe / Coiffage / Barbe'; "
        "for a café menu with no visible section, one of Boisson, Pâtisserie, Repas, Snack, Dessert, Café; "
        "otherwise 'Autre'). If the price is missing or unreadable, use 0. Leave durations "
        "(e.g. '30min') out of the name. Keep item names in the original language. "
        "Skip section headers as items, buttons and allergen/ingredient notes. "
        "Example output: "
        "[{\"name\":\"Café crème\",\"price\":2.50,\"category\":\"Boisson\"},"
        "{\"name\":\"Pain au chocolat\",\"price\":1.50,\"category\":\"Pâtisserie\"}]"
    )

    # Vision provider chain. NVIDIA NIM first (the owner's primary key),
    # Groq next (current Llama 4 Scout vision), OpenRouter as last
    # fallback. Each helper now returns (output, error_string) so we can
    # surface the ACTUAL upstream error when every provider fails —
    # before, the message always read "no provider configured" even when
    # the real problem was a deprecated model or a 401 from a stale key.
    raw = None
    provider = None
    errors = []  # collected per-provider errors for the failure response
    for fn, label in [
        (_call_vision_anthropic,  'anthropic-vision'),
        (_call_vision_nvidia,     'nvidia-vision'),
        (_call_vision_groq,       'groq-vision'),
        (_call_vision_openrouter, 'openrouter-vision'),
    ]:
        out, err = fn(image_b64, _mime, prompt)
        if out:
            raw = out
            provider = label
            break
        if err:
            errors.append(f"[{label}] {err}")

    if not raw:
        from features import ai_meter as _AMx
        if _AMx.blocked_reason() in _AMx.LIMITS:        # a limit, not a provider (features/ai_meter)
            raise HTTPException(status_code=429, detail=_AMx.limit_message())
        # If no key at all is set, give the configure-a-provider message.
        # Otherwise (at least one key is set but all failed), surface the
        # actual upstream errors so the owner can see what's wrong (model
        # deprecated, rate limit, bad key, etc).
        any_key_set = bool(ANTHROPIC_API_KEY or NVIDIA_API_KEY or GROQ_API_KEY or OPENROUTER_API_KEY)
        if not any_key_set:
            msg = ("Aucun moteur de vision IA n'est configuré. Ajoutez ANTHROPIC_API_KEY, "
                   "NVIDIA_API_KEY, GROQ_API_KEY ou OPENROUTER_API_KEY sur Vercel et redéployez.")
        else:
            msg = ("Les fournisseurs de vision IA configurés ont tous échoué. "
                   "Détails : " + " | ".join(errors[:3] or ["unknown error"]))
        raise HTTPException(
            status_code=503,
            detail={
                "code": "vision_llm_unavailable",
                "message": msg,
                "errors": errors,
            },
        )

    # Strip code fences if the model wrapped its output in ```json ... ```
    text = raw.strip()
    if text.startswith("```"):
        first_newline = text.find("\n")
        if first_newline > 0:
            text = text[first_newline + 1:]
        if text.endswith("```"):
            text = text[:-3]
    text = text.strip()

    # The model sometimes prefixes JSON with explanatory text; extract
    # the first balanced JSON array we can find.
    items: List[Dict[str, Any]] = []
    try:
        items = json.loads(text)
    except Exception:
        start = text.find('[')
        end = text.rfind(']')
        if start >= 0 and end > start:
            try:
                items = json.loads(text[start:end + 1])
            except Exception:
                items = []

    if not isinstance(items, list):
        raise HTTPException(
            status_code=502,
            detail="Le modèle a renvoyé une réponse non analysable. Réessayez ou éditez manuellement.",
        )

    # Normalise + clamp
    cleaned: List[Dict[str, Any]] = []
    for raw_item in items:
        if not isinstance(raw_item, dict):
            continue
        name = str(raw_item.get('name') or '').strip()
        if not name:
            continue
        try:
            price = float(raw_item.get('price') or 0)
        except (TypeError, ValueError):
            price = 0.0
        category = str(raw_item.get('category') or '').strip() or None
        cleaned.append({
            'name': name[:80],
            'price': max(0.0, round(price, 2)),
            'category': category,
        })

    return {
        "status": "ok",
        "provider": provider,
        "items": cleaned,
        "count": len(cleaned),
    }


def _items_to_amount(tenant_id: str, items: Optional[List[Dict[str, Any]]]) -> tuple[float, List[Dict[str, Any]]]:
    """Resolve a [{item_id, qty}] list against the tenant catalog and
    return (total_amount, normalised_line_items). Ignores any client-sent
    prices — server is the price source of truth."""
    if not items:
        return 0.0, []
    doc = db.tenant_catalog.find_one({"tenant_id": tenant_id})
    catalog = {it["id"]: it for it in (doc.get("items") if doc else [])} if doc else {}
    total = 0.0
    lines: List[Dict[str, Any]] = []
    for row in items:
        item_id = str(row.get("item_id") or row.get("id") or "").strip()
        try:
            qty = int(row.get("qty") or 1)
        except (TypeError, ValueError):
            qty = 1
        if qty < 1 or not item_id or item_id not in catalog:
            continue
        cat_item = catalog[item_id]
        line_total = round(qty * float(cat_item.get("price") or 0), 2)
        total += line_total
        lines.append({
            "item_id": item_id,
            "name": cat_item.get("name"),
            "price": float(cat_item.get("price") or 0),
            "qty": qty,
            "line_total": line_total,
        })
    return round(total, 2), lines

# The same ceiling as the merchant API (features/merchant_api.VisitIn).
MAX_VISIT_AMOUNT = 100000.0


@app.post("/api/owner/scan")
def scan_visit(
    req: ScanRequest,
    # Staff accounts exist SPECIFICALLY to run this endpoint. The owner + manager
    # can of course scan too.
    token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager", "staff"])),
):
    """Scan visit — record timestamp and update customer.

    Top-level try/except below: catches any unhandled exception from the
    scan flow and returns a non-Vercel-boilerplate 500 with the actual
    error class + message + a short traceback. Without this, a crash here
    surfaces only as Vercel's generic 'A server error has occurred' which
    is impossible to debug remotely.
    """
    # QA F20 (2026-10-09): an amount is a payment — never negative. The till
    # refuses it on screen; the server refuses it too, whatever sends it (a
    # negative amount lowered the client's spend and, on a cashback card,
    # took points away).
    try:
        _amount = float(req.amount_paid if req.amount_paid is not None else 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Montant invalide.")
    if _amount != _amount or _amount in (float("inf"), float("-inf")):
        raise HTTPException(status_code=400, detail="Montant invalide.")
    if _amount < 0:
        raise HTTPException(status_code=400, detail="Le montant ne peut pas être négatif.")
    if _amount > MAX_VISIT_AMOUNT:
        raise HTTPException(status_code=400,
                            detail=f"Montant trop élevé (maximum {MAX_VISIT_AMOUNT:,.0f} €).".replace(",", " "))
    # The visit's establishment (user, 2026-10-12): it counts where it is
    # scanned. With several open establishments one must be named — the owner
    # any of them, an administrateur one of its own, a manager / employé its
    # only one (forced) — never untagged, never another shop's. A one-shop
    # account is unchanged (its visits stay on the shop).
    # A till with a code set scans only once the code has been typed on it
    # (user, 2026-10-14). The session is untouched — this is a lock on the
    # counter, not a login — so refusing here is what makes it real rather
    # than a screen anyone can walk past.
    try:
        from features import security_page as _SEC
        if _SEC.till_locked(token_data.tenant_id, getattr(token_data, "sid", None)):
            raise HTTPException(status_code=423, detail={"code": "CAISSE_LOCKED",
                                                         "message": "Saisissez le code de la caisse."})
    except HTTPException:
        raise
    except Exception as _e:
        print(f"till lock check skipped (non-fatal): {_e}")
    from features import store_scope as _S
    from features import team_access as _T
    _open = [st["id"] for st in _T.stores(token_data.tenant_id)]
    if token_data.role == "business_owner":
        _allowed = _open
    else:
        _sc = _S.resolve(token_data, requested="")
        _allowed = [x for x in _open if x in set(_sc.allowed)]
    if len(_open) > 1 or (len(_open) == 1 and _open[0] != _T.MAIN):
        if req.branch_id not in _allowed:
            if len(_allowed) == 1:
                req.branch_id = _allowed[0]
            elif req.branch_id and req.branch_id in _open:
                raise HTTPException(status_code=403, detail="Cet établissement ne fait pas partie de votre accès.")
            else:
                raise HTTPException(status_code=400, detail="Choisissez l'établissement où a lieu le passage.")
    try:
        result = _scan_visit_impl(req, token_data)
        # API & Intégrations: visit.created (and reward.unlocked when this very
        # visit completed the card) to the business's webhooks.
        try:
            from features.merchant_api import emit_customer
            emit_customer("visit.created", token_data.tenant_id, result.get("id"), with_visit=True)
            if result.get("reward_unlocked") and result.get("stamps_in_cycle") == result.get("reward_threshold"):
                emit_customer("reward.unlocked", token_data.tenant_id, result.get("id"))
        except Exception as _e:
            print(f"scan_visit: webhook not sent (non-fatal): {_e}")
        return result
    except HTTPException:
        # Pre-existing intentional HTTP errors (404 tenant mismatch etc.) pass through.
        raise
    except Exception as _e:
        import traceback as _tb
        tb_short = "".join(_tb.format_exception(type(_e), _e, _e.__traceback__))[-600:]
        print(f"scan_visit CRASH:\n{tb_short}")
        raise HTTPException(
            status_code=500,
            detail=(
                f"Crash interne du scan: {type(_e).__name__}: {str(_e)[:120]}. "
                "Détail dans les logs Vercel."
            ),
        )


def _card_rule(tenant_id: str) -> Dict[str, int]:
    """The card's size: stamps for a reward, visits per stamp, and so the
    visits a full card holds."""
    tpl = db.card_templates.find_one({"tenant_id": tenant_id}) or {}
    stamps = max(int(tpl.get("reward_threshold_stamps", 10) or 10), 1)
    per = max(int(tpl.get("visits_per_stamp", 1) or 1), 1)
    return {"stamps": stamps, "per_stamp": per, "visits": stamps * per}


def _paper_done_message(cust: dict) -> str:
    at = cust.get("paper_stamps_at")
    when = ""
    if isinstance(at, datetime):
        try:
            from zoneinfo import ZoneInfo
            when = f" le {(at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(ZoneInfo('Europe/Paris')):%d/%m/%Y}"
        except Exception:
            when = f" le {at:%d/%m/%Y}"
    n = int(cust.get("paper_stamps") or 0)
    return (f"La carte papier de ce client a déjà été transférée{when} ({n} tampon{'s' if n > 1 else ''}). "
            "Une seule fois par client : pour corriger, utilisez « Ajuster points / tampons » sur sa fiche.")


def _stamps_gained(cust: dict, card_template: dict) -> int:
    """Tampons one more visit adds to this card: 1, or 0 / 1 when the card
    takes several visits per tampon. `cust` is the customer before the visit."""
    per = max(int((card_template or {}).get("visits_per_stamp") or 1), 1)
    before = int(cust.get("visits") or 0) - int(cust.get("visits_at_last_redemption") or 0)
    before = max(before, 0)
    return (before + 1) // per - before // per


def _paper_stamps_check(cust: dict, tenant_id: str, value: Any, current_visits: int) -> Optional[Dict[str, int]]:
    """Validate the paper-card stamps sent with a scan (user, 2026-10-10).

    Rules: a whole number from 0 to the card's size; once per customer; and
    the stamps already on the digital card plus the paper ones never exceed a
    full card. 9 paper stamps on a 10-stamp card + this visit = the reward
    today; 10 = a full paper card, banked as « à récupérer », and this visit
    starts the new card. Returns None for nothing to move."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, bool) or isinstance(value, (list, dict)):
            raise ValueError
        text = str(value).strip()
        if not text.lstrip("-").isdigit():          # « 2.5 », « 2,5 », « 3e1 », « abc »
            raise ValueError
        n = int(text)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Tampons de la carte papier : un nombre entier, sans virgule.")
    if n == 0:
        return None
    rule = _card_rule(tenant_id)
    if n < 0:
        raise HTTPException(status_code=400, detail="Tampons de la carte papier : le nombre ne peut pas être négatif.")
    if n > rule["stamps"]:
        raise HTTPException(status_code=400, detail=f"Tampons de la carte papier : {rule['stamps']} au maximum "
                                                    f"(une carte complète).")
    if cust.get("paper_stamps") is not None:
        raise HTTPException(status_code=409, detail=_paper_done_message(cust))
    on_card = max(0, current_visits - int(cust.get("visits_at_last_redemption") or 0))
    room = max(0, rule["visits"] - on_card) // rule["per_stamp"]
    if n > room:
        have = on_card // rule["per_stamp"]
        raise HTTPException(status_code=400, detail=(
            f"Cette carte a déjà {have} tampon{'s' if have > 1 else ''} sur {rule['stamps']} : "
            f"{room} tampon{'s' if room > 1 else ''} de la carte papier au maximum."
            if room else f"Cette carte est déjà complète ({rule['stamps']}/{rule['stamps']}) : "
                         "remettez d'abord la récompense, puis ajoutez les tampons de la carte papier."))
    return {"stamps": n, "visits": n * rule["per_stamp"]}


def _offers_active_for(tenant_id: str, customer_id: str,
                       visit_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """The campaign offers valid for this client at this very moment — dates
    and happy hours included (features/campaign_kinds.active_now).

    « used »: a one-time offer, once used, stays used. One valid at each visit
    is used only on the visit it was given on: pass `visit_id` once that visit
    is written; before it (the scan page), the offer is free again."""
    try:
        from features import campaign_kinds as _K
        now_utc = datetime.now(timezone.utc)
        out = []
        for c in db.campaigns.find({"tenant_id": tenant_id, "status": "sent", "kind": {"$in": list(_K.OFFER_KINDS)},
                                    "recipient_ids": customer_id}, {"_id": 0}):
            if _K.active_now(c, now_utc):
                # « Offre utilisée » (Nouvelle automatisation, 2026-10-11): once
                # per client, or once per visit (user, 2026-12-23)
                key = {"tenant_id": tenant_id, "campaign_id": c.get("id"), "customer_id": customer_id}
                every = _K.every_visit(c)
                if every:
                    key["visit_id"] = visit_id
                used = None if every and not visit_id else db.offer_uses.find_one(key, {"_id": 0, "used_at": 1})
                out.append({"id": c.get("id"), "title": c.get("name"), "label": _K.discount_label(c.get("offer")),
                            "terms": _K.terms_label(c), "used": bool(used)})
        return out
    except Exception as exc:
        print(f"scan: active offers unavailable (non-fatal): {exc}")
        return []


def _defi_rewards_of(customer_id: str) -> List[Dict[str, Any]]:
    try:
        from features import defis as _defis
        return _defis.pending_rewards(customer_id)
    except Exception as exc:
        print(f"scan: defi rewards unavailable (non-fatal): {exc}")
        return []


@app.get("/api/owner/scan/preview")
def scan_preview(barcode: str,
                 token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager", "staff"]))):
    """What the till shows once a card id is typed or scanned, before the
    visit is recorded: whose card, its stamps, and how many paper stamps it
    can still take (none when its paper card was already moved)."""
    bc = barcode_from(barcode)
    cust = db.customers.find_one({"tenant_id": token_data.tenant_id, "barcode_id": bc},
                                 {"_id": 0, "id": 1, "name": 1, "barcode_id": 1, "visits": 1, "deleted_at": 1,
                                  "visits_at_last_redemption": 1, "paper_stamps": 1, "paper_stamps_at": 1})
    if not cust:
        raise HTTPException(status_code=404, detail="Aucun client trouvé avec ce code.")
    if cust.get("deleted_at"):
        raise HTTPException(status_code=410, detail=DELETED_CARD_MSG)
    rule = _card_rule(token_data.tenant_id)
    on_card = max(0, int(cust.get("visits") or 0) - int(cust.get("visits_at_last_redemption") or 0))
    done = cust.get("paper_stamps") is not None
    room = 0 if done else max(0, rule["visits"] - on_card) // rule["per_stamp"]
    return {
        "name": cust.get("name") or "", "barcode_id": cust.get("barcode_id"),
        "stamps": min(on_card // rule["per_stamp"], rule["stamps"]), "threshold": rule["stamps"],
        "paper_max": room, "paper_done": done,
        "paper_stamps": int(cust.get("paper_stamps") or 0) if done else 0,
        "paper_message": _paper_done_message(cust) if done else None,
        # Campagnes (2026-10-10): what the staff must not forget for this client
        "offers_active": _offers_active_for(token_data.tenant_id, cust["id"]),
        "defi_rewards": _defi_rewards_of(cust["id"]),
    }


def _apply_to_visit(choice: str, token_data: "TokenData", cust: dict,
                    branch_id: Optional[str], visit_id: Optional[str] = None) -> Dict[str, Any]:
    """Hand over the one offer or reward the till picked, once the visit is
    written. A card or a balance completed by THIS visit is refused here: its
    reward is for the next visit (user, 2026-11-04, was on the spot 2026-10-13).

    Never raises: the visit happened, and a scan that reported failure because
    a reward could not be handed over would be lying about the visit. The
    answer carries what went wrong instead, and the till shows it."""
    kind, _, ident = (choice or "").partition(":")
    try:
        if kind == "offer":
            from features import custom_rules as _CR
            camp = db.campaigns.find_one({"tenant_id": token_data.tenant_id, "id": ident}, {"_id": 0})
            if not camp:
                return {"kind": "offer", "ok": False, "error": "Offre introuvable."}
            _CR.offer_used(token_data.tenant_id, cust, camp,
                           by=getattr(token_data, "email", None), branch_id=branch_id, visit_id=visit_id)
            return {"kind": "offer", "ok": True, "label": camp.get("name")}
        if kind == "card":
            out = redeem_reward(RedeemRewardRequest(customer_id=cust["id"]), token_data)
            return {"kind": "card", "ok": True, "label": (out or {}).get("reward_name")}
        if kind == "defi":
            from features import defis as _defis
            _defis.redeem(ident, token_data)
            return {"kind": "defi", "ok": True}
    except HTTPException as e:
        return {"kind": kind, "ok": False, "error": str(e.detail)}
    except Exception as e:
        return {"kind": kind, "ok": False, "error": str(e)}
    return {"kind": kind or "?", "ok": False, "error": "Choix inconnu."}


def _scan_visit_impl(req: "ScanRequest", token_data: "TokenData"):
    """MINIMAL fast-path scan — does the essentials inline, defers every
    optional side effect to a best-effort try/except so a single bad
    customer record can't 500 the till."""
    # Normalise the barcode the staff just typed or scanned: trim whitespace and
    # uppercase the FT-XXXX prefix, so "ft-c7eaa131  " and "FT-C7EAA131" both
    # match — and accept the card URL, because the QR on a customer's card now
    # encodes https://…/card/FT-XXXX so that a stranger's camera can open it.
    normalized_barcode = barcode_from(req.barcode_id)

    cust = db.customers.find_one({"tenant_id": token_data.tenant_id, "barcode_id": normalized_barcode})
    if cust and cust.get("deleted_at"):
        # deleted by the business (Clients › Supprimer): the card no longer works here
        raise HTTPException(status_code=410, detail=DELETED_CARD_MSG)
    if cust:                     # the rules of the client's home store, wherever they are scanned
        _SC.set_for_customer(cust)
    if not cust:
        # Be diagnostic: distinguish "barcode doesn't exist anywhere" vs
        # "barcode exists but in a different tenant" so the staff knows
        # whether they're scanning a fake code or whether they're logged
        # into the wrong account. Show both tenant slugs so the user can
        # see the mismatch at a glance.
        elsewhere = db.customers.find_one({"barcode_id": normalized_barcode})
        if elsewhere:
            other_t = db.tenants.find_one({"id": elsewhere.get("tenant_id")}) or {}
            this_t = db.tenants.find_one({"id": token_data.tenant_id}) or {}
            raise HTTPException(
                status_code=404,
                detail=(
                    f"❌ Tenant mismatch. "
                    f"Cette carte ({normalized_barcode}) appartient à : "
                    f"\"{other_t.get('name', '?')}\" (slug: {other_t.get('slug', '?')}). "
                    f"Vous êtes connecté à : \"{this_t.get('name', '?')}\" "
                    f"(slug: {this_t.get('slug', '?')}). "
                    f"Le client doit s'inscrire via VOTRE lien (Settings → Lien d'inscription) "
                    f"pour que vous puissiez scanner sa carte."
                ),
            )
        raise HTTPException(
            status_code=404,
            detail=f"Aucun client trouvé avec le code '{normalized_barcode}'. Vérifiez le code-barres saisi (les caractères doivent correspondre exactement).",
        )

    # Read the customer as a plain dict — DO NOT pass through the pydantic
    # Customer model here. Older customer records may have None / missing
    # required fields (birthday, postal_code) which would make Customer(**cust)
    # raise a ValidationError that escapes everything and nukes the scan.
    cid = cust.get("id")
    previous_tier = (cust.get("tier") or "bronze").lower()
    current_visits = int(cust.get("visits") or 0)
    current_points = int(cust.get("points") or 0)
    current_paid = float(cust.get("total_amount_paid") or 0)

    # ── ONE-SHOT MIGRATION: heal customers broken by the old redemption
    # logic.
    # The old redemption endpoint decremented `visits` by the reward
    # threshold, which corrupted lifetime visits AND demoted tier on the
    # next scan. New redemption logic leaves visits intact and tracks
    # `visits_at_last_redemption` instead. Customers who redeemed BEFORE
    # the fix have a missing `visits_at_last_redemption` AND a deflated
    # `visits` count. Detect that situation and restore:
    #     visits_restored = visits + rewards_redeemed_count * threshold
    # so their tier comes back to where it should be on this scan.
    rewards_count = int(cust.get("rewards_redeemed_count") or 0)
    if rewards_count > 0 and cust.get("visits_at_last_redemption") is None:
        try:
            heal_tpl = db.card_templates.find_one({"tenant_id": token_data.tenant_id}) or {}
            heal_threshold = max(
                int(heal_tpl.get("reward_threshold_stamps", 10) or 10) *
                int(heal_tpl.get("visits_per_stamp", 1) or 1),
                1,
            )
            current_visits = current_visits + rewards_count * heal_threshold
            # Set visits_at_last_redemption to the restored count so
            # stamps display 0/threshold (they just "redeemed" all their
            # old cards). They'll start fresh from this scan.
            db.customers.update_one(
                {"id": cid},
                {"$set": {
                    "visits": current_visits,
                    "visits_at_last_redemption": current_visits,
                    "updated_at": datetime.now(timezone.utc),
                }},
            )
            cust["visits_at_last_redemption"] = current_visits   # read below (paper stamps)
        except Exception:
            pass  # never let a heal failure block a real scan

    # Stamps of a paper card (validated BEFORE anything is written: a refused
    # transfer refuses the whole scan, so the till can correct and resend).
    paper = _paper_stamps_check(cust, token_data.tenant_id, req.paper_stamps, current_visits)

    # If the scan came with a product-picker payload, resolve the items
    # against the tenant catalog and OVERRIDE amount_paid with the
    # server-computed total. We never trust client-sent prices.
    resolved_lines: List[Dict[str, Any]] = []
    if req.items:
        computed_amount, resolved_lines = _items_to_amount(token_data.tenant_id, req.items)
        # Only override if at least one item resolved — otherwise fall
        # back to the client-sent amount_paid so a typo in an item id
        # doesn't silently zero out the visit.
        # `amount_manual` is the till saying it typed the final figure itself
        # (a cash rounding, a gesture): the lines are still recorded, so « Top
        # produits » keeps working, but the amount is the one the staff stands
        # behind. Without that flag the catalogue's own total always wins.
        if resolved_lines and not req.amount_manual:
            req.amount_paid = computed_amount
    # « Appliquer » on an offer takes its discount off the amount (user,
    # 2026-10-13). Done here, on the catalogue's own total — a browser never
    # gets to say what a visit was worth. A staff member who typed a final
    # amount keeps it (amount_manual).
    _applied_offer = None
    if req.apply and str(req.apply).startswith("offer:") and not req.amount_manual:
        _applied_offer = db.campaigns.find_one({"tenant_id": token_data.tenant_id,
                                                "id": str(req.apply).split(":", 1)[1]},
                                               {"_id": 0, "id": 1, "name": 1, "offer": 1})
        off = (_applied_offer or {}).get("offer") or {}
        base, kind, val = float(req.amount_paid or 0), off.get("discount_type"), off.get("discount_value")
        if base > 0 and val:
            cut = base * float(val) / 100 if kind == "percent" else float(val)
            req.amount_paid = round(max(0.0, base - cut), 2)

    # Compute points to add — owner-controlled via card_template.points_mode.
    # The client's `points` is ignored (user, 2026-10-04): the till has no
    # points field any more, and a number sent by a browser must never beat
    # the card's own rules (it gave a cashback card 10 instead of its euros).
    try:
        card_template = db.card_templates.find_one({"tenant_id": token_data.tenant_id}) or {}
    except Exception:
        card_template = {}
    # « Plusieurs personnes »: how many this visit is for — refused, like the
    # paper stamps, before anything of the visit is written.
    from features import multi_person as _MP
    persons = _MP.persons(req.persons,
                          db.tenants.find_one({"id": token_data.tenant_id}, {"_id": 0, "sector": 1, "activity_key": 1}),
                          card_template)
    mode = (card_template.get("points_mode") or "per_visit").lower()
    ppe = float(card_template.get("points_per_euro") or 10)
    ppv = int(card_template.get("points_per_visit", 10) or 10)
    # the programme as the whole app reads it (features/loyalty_card._programme:
    # a card saved before « programme » existed is a tampons card)
    from features import loyalty_card as _LCP
    programme = _LCP._programme(card_template)
    amount = float(req.amount_paid or 0)
    if programme == "stamps":
        # A Tampons programme gives tampons, never points (QA BUG-009, user
        # 2026-10-13: « Haan, sirf tampons »). Points already on a card stay.
        points_to_add = 0
    elif programme == "cashback":
        # The customer builds a euro balance, held in cents so the ledger
        # stays in integers like every other points programme.
        rate = float(card_template.get("cashback_rate") or 5)
        points_to_add = int(round(amount * rate))            # % of euros → cents
    elif programme == "points_euro" or (mode == "per_euro" and programme != "points_visit"):
        # points per euro spent: a visit at 0 € earns nothing (it used to fall
        # back to « points par visite »)
        points_to_add = int(round(ppe * amount)) if amount > 0 else 0
    else:
        # « points par visite »: each person of the visit earns them
        points_to_add = ppv * persons
    # A points or cashback card has no tampons (QA R7 BUG-009): its visits must
    # not fill a stamp card in the background — the stamp baseline moves with
    # them, so nothing shows « 1/10 » if the shop goes back to Tampons, and no
    # stamp reward is banked beside the points.
    stamp_card = programme == "stamps"
    # Each extra person is one more visit on the card's meter — never on
    # `visits` (it stays one visit): the meter is visits − visits_at_last_
    # redemption, so the baseline moves down, in the same write as the visit,
    # as paper stamps and manual adjustments do.
    extra_units = (persons - 1) if stamp_card else 0
    per_stamp_now = max(int(card_template.get("visits_per_stamp") or 1), 1)

    # The same card scanned twice at once — a double tap, two tills (user,
    # 2026-11-01: « race condition waala fix kr do »): the totals are ADDED by
    # the database ($inc), never read, added here and written back — two scans
    # at once each count. What this scan returns is read off its own write.
    now_ts = datetime.now(timezone.utc)
    # an old record's counter left empty (null) cannot be added to: 0 first
    for _f in ("visits", "points", "total_amount_paid", "visits_at_last_redemption"):
        if _f in cust and not isinstance(cust.get(_f), (int, float)):
            db.customers.update_one({"id": cid, _f: cust.get(_f)}, {"$set": {_f: 0}})
    if not isinstance(cust.get("points_lifetime"), (int, float)):
        # what was earned before « points_lifetime » existed is the balance then
        db.customers.update_one({"id": cid, "points_lifetime": cust.get("points_lifetime")},
                                {"$set": {"points_lifetime": current_points}})
    inc: Dict[str, Any] = {
        "visits": 1,
        "points": points_to_add,
        # What was EARNED, never spent: the palier is read from this, so buying
        # a reward with points cannot send the client back down a rung.
        "points_lifetime": points_to_add,
        "total_amount_paid": round(float(req.amount_paid or 0), 2),
    }
    # The card's baseline: a points / cashback card moves it with the visit
    # (no tampons in the background, QA R7 BUG-009); paper stamps and the extra
    # people of « Plusieurs personnes » move it down — the meter is visits −
    # visits_at_last_redemption.
    _base = (0 if stamp_card else 1) - (paper["visits"] if paper else 0) - extra_units
    if _base:
        inc["visits_at_last_redemption"] = _base
    set_now: Dict[str, Any] = {
        "last_visit_date": now_ts,
        # Read by the Apple PassKit web service (passesUpdatedSince) so a
        # wallet pass refreshes after every scan.
        "updated_at": now_ts,
    }
    # Stamp home branch on first scan only.
    if req.branch_id and not cust.get("branch_id"):
        set_now["branch_id"] = req.branch_id
    # A paper-card transfer rides on the SAME write, guarded by « not
    # transferred yet »: two tills scanning the card at once can never move the
    # stamps twice, and the visit and the stamps are written together or not at all.
    _filter: Dict[str, Any] = {"id": cid}
    if paper:
        now_paper = now_ts
        _filter["paper_stamps"] = {"$exists": False}
        set_now.update({"paper_stamps": paper["stamps"], "paper_stamps_at": now_paper,
                        "paper_stamps_by": getattr(token_data, "email", None)})
    # What this very scan brought: what it fills or pays for waits for the next
    # visit (user, 2026-11-04, see _reward_earned_before).
    set_now.update({"last_scan_units": persons, "points_last_earned": points_to_add})
    from pymongo import ReturnDocument as _RD
    after = db.customers.find_one_and_update(_filter, {"$inc": inc, "$set": set_now}, return_document=_RD.AFTER)
    if after is None:
        if paper:
            raise HTTPException(status_code=409, detail=_paper_done_message(db.customers.find_one({"id": cid}) or {}))
        raise HTTPException(status_code=404, detail="Client introuvable.")
    if paper:
        try:
            db.customer_changes.insert_one({
                "id": str(uuid.uuid4()), "tenant_id": token_data.tenant_id, "customer_id": cid,
                "customer_name": cust.get("name"), "kind": "paper_stamps",
                "visits_delta": 0, "points_delta": 0, "stamps": paper["stamps"],
                "text": f"Carte papier transférée : {paper['stamps']} tampon{'s' if paper['stamps'] > 1 else ''}",
                "reason": "Carte papier", "by": getattr(token_data, "email", None), "at": now_paper,
            })
        except Exception as _e:
            print(f"scan_visit: paper stamps not logged (non-fatal): {_e}")

    new_visits = int(after.get("visits") or 0)
    new_points = int(after.get("points") or 0)
    new_paid = float(after.get("total_amount_paid") or 0)
    # The card's meter before this scan, read off this scan's own write (not
    # the read at the start, which another scan may have moved since).
    units_added = (persons + (paper["visits"] if paper else 0)) if stamp_card else 0
    units_before = max(0, new_visits - int(after.get("visits_at_last_redemption") or 0) - units_added) \
        if stamp_card else 0
    visit_stamps = ((units_before + persons) // per_stamp_now - units_before // per_stamp_now) if stamp_card else 0

    # The palier follows the owner's ladder (Carte de fidélité › Récompenses et
    # paliers) and its VIP shortcut — one rule, shown where it is set (QA F21).
    # Read from the client as they are now, so a scan running beside this one
    # is counted too.
    from features import loyalty_card as _LC
    _now_c = db.customers.find_one({"id": cid}, {"_id": 0, "visits": 1, "points": 1,
                                                  "total_amount_paid": 1}) or after
    new_tier = _LC.tier_of({"visits": int(_now_c.get("visits") or 0), "points": int(_now_c.get("points") or 0),
                            "total_amount_paid": float(_now_c.get("total_amount_paid") or 0)},
                           token_data.tenant_id)
    tier_set: Dict[str, Any] = {
        # A rung reached is kept for good (user, 2026-10-13).
        "tier_best": new_tier,
        "tier": new_tier,
    }
    # When the palier actually changes, stamp it: the Push Wallet scenario
    # "Atteinte d'un palier" fires on this, and without a timestamp there was
    # no way to tell a client who just levelled up from one who always was gold.
    if new_tier != previous_tier:
        tier_set["tier_changed_at"] = now_ts
        tier_set["previous_tier"] = previous_tier
    db.customers.update_one({"id": cid}, {"$set": tier_set})

    # Insert visit row — must succeed for analytics.
    # Its id goes back to the caller (the merchant API names THIS visit, not
    # « the client's latest », which a scan beside it may be) and onto any
    # reward it banks, so a refund can take that reward back.
    _visit_id = None
    try:
        visit_doc = {
            "id": str(uuid.uuid4()),
            "tenant_id": token_data.tenant_id,
            "customer_id": cid,
            "points_awarded": points_to_add,
            # the tampons this visit put on the card (Historique shows tampons
            # on a tampons card, user 2026-10-15): one visit is one tampon, or
            # less when the card asks several visits per tampon
            "stamps_awarded": visit_stamps,
            "programme": programme,
            "amount_paid": float(req.amount_paid or 0),
            "visit_time": datetime.now(timezone.utc),
            "branch_id": req.branch_id or cust.get("branch_id"),
        }
        if paper:
            visit_doc["paper_stamps"] = paper["stamps"]
        if persons > 1:                      # « Plusieurs personnes »: one visit for N people
            visit_doc["persons"] = persons
        # Stamp the line items on the visit when a catalog-driven picker
        # was used. This is what powers the real "Top produits" panel
        # going forward (replacing the DEMO data in analyticsExtra.js).
        if resolved_lines:
            visit_doc["items"] = resolved_lines
        # A full pool wrote nothing, so trying again cannot make a second row;
        # the counters are already up, and a lost row would make the figures lie.
        for _left in (2, 1, 0):
            try:
                db.visits.insert_one(visit_doc)
                _visit_id = visit_doc["id"]
                break
            except _mongo_errors.WaitQueueTimeoutError:
                if not _left:
                    raise
    except Exception as _e:
        print(f"scan_visit: visit insert failed (non-fatal): {_e}")

    # FidClic IA learns from this visit at once: habits, rhythm, next visit
    # (features/client_brain). Never stops a scan.
    try:
        from features import client_brain as _CB, brain_journal as _BJ
        _BJ.record_visit(token_data.tenant_id, cid, _CB.refresh(token_data.tenant_id, cid))
    except Exception as _e:
        print(f"scan_visit: client brain not refreshed (non-fatal): {_e}")

    # The visit exists now, so the card counts it: what the till chose is
    # handed over against the figures of AFTER this visit.
    applied = _apply_to_visit(req.apply, token_data, cust, req.branch_id, _visit_id) if req.apply else None

    # ---- ALL OPTIONAL SIDE EFFECTS BELOW — wrapped, never block response ----
    # Parrainage — this may be the visit the referral was waiting for. Points
    # are promised at signup and paid here, on a visit that really happened.
    referral_paid = None
    try:
        from features.referrals import settle as _settle_referral
        referral_paid = _settle_referral(token_data.tenant_id, cust["id"])
    except Exception as _e:
        print(f"scan_visit: referral settle failed (non-fatal): {_e}")

    # Campaign attribution (15-day window)
    try:
        now_utc = datetime.now(timezone.utc)
        window_start = now_utc - timedelta(days=15)
        attributable = db.campaigns.find({
            "tenant_id": token_data.tenant_id,
            "status": {"$in": ["sent", "delivered"]},
            "sent_at": {"$gte": window_start, "$lte": now_utc},
            "recipient_ids": cid,
            "attributed_visit_customer_ids": {"$ne": cid},
        })
        for camp in attributable:
            db.campaigns.update_one(
                {"id": camp["id"]},
                {"$inc": {"visits_from_campaign": 1},
                 "$addToSet": {"attributed_visit_customer_ids": cid}},
            )
    except Exception as _e:
        print(f"scan_visit: campaign attribution failed (non-fatal): {_e}")

    # Défis (Campagnes › Défi): does this visit win one?
    defis_won = []
    fresh_for_goals = db.customers.find_one({"id": cid}, {"_id": 0}) or cust
    try:
        from features import defis as _defis
        defis_won = _defis.after_scan(token_data.tenant_id, fresh_for_goals)
    except Exception as _e:
        print(f"scan_visit: defis failed (non-fatal): {_e}")

    # « Objectifs et récompenses »: the shop's own milestones, read on the
    # customer AFTER this visit, so one that is reached by this very scan is
    # already « à remettre » when the till shows the receipt.
    objectifs_won = []
    try:
        from features import milestones as _ms
        objectifs_won = _ms.after_scan(token_data.tenant_id, fresh_for_goals)
    except Exception as _e:
        print(f"scan_visit: objectifs failed (non-fatal): {_e}")

    # Automatisations after a scan (features/automations): « Avis Google », and
    # « Atteinte d'un palier » when this visit moved the client up.
    try:
        from features import automations as _AU
        _fresh = db.customers.find_one({"id": cid}, {"_id": 0}) or cust
        if new_tier != previous_tier and _tier_up(previous_tier, new_tier):
            _AU.fire("tier_up", token_data.tenant_id, _fresh, {"event": "tier"})     # « Changement de statut »
        _AU.fire("tier_up", token_data.tenant_id, _fresh, {"event": "visit"})        # points / visites / montant
        _AU.fire("google_review", token_data.tenant_id, _fresh,             # the visit's établissement: its Google link
                 {"event": "visit", "branch_id": req.branch_id or cust.get("branch_id")})
        _AU.fire("custom", token_data.tenant_id, _fresh, {                    # « Personnalisée » / Nouvelle automatisation
            "event": "visit", "amount": float(req.amount_paid or 0), "branch_id": req.branch_id or cust.get("branch_id"),
            "points_before": int(cust.get("points") or 0), "visits_before": int(cust.get("visits") or 0)})
    except Exception as _e:
        print(f"scan_visit: automatic messages failed (non-fatal): {_e}")

    # Build success response — tier-up flag for UI celebration.
    tier_rank = {"bronze": 0, "silver": 1, "gold": 2, "vip": 3}

    # Stamps-in-current-cycle math — the staff page used to compute
    # `stampsCurrent = floor(visits)` which, after the visits-never-reset
    # change, kept showing 12/10 / 13/10 etc and re-fired the reward
    # banner on every scan past the first redemption. Now the server
    # computes the right number (visits - visits_at_last_redemption,
    # capped at the threshold) and ships `stamps_in_cycle`,
    # `reward_threshold`, `reward_unlocked` so the frontend just renders.
    try:
        scan_tpl = db.card_templates.find_one({"tenant_id": token_data.tenant_id}) or {}
    except Exception:
        scan_tpl = {}
    per_stamp_scan = max(int(scan_tpl.get("visits_per_stamp", 1) or 1), 1)
    reward_threshold = max(
        int(scan_tpl.get("reward_threshold_stamps", 10) or 10) * per_stamp_scan,
        1,
    )

    # ── the card restarts by itself ────────────────────────────────────────
    # A paper loyalty card fills up, the customer claims the free coffee, and
    # the NEXT purchase starts a fresh card. Ours used to stay at 10/10 for
    # ever unless staff pressed "redeem" — so the wallet pass showed a full
    # meter that never moved again. Now, when a visit lands on a card that was
    # already complete, the finished card is banked as an earned reward and
    # this visit becomes stamp 1 of the new one.
    # Each full card is CLAIMED before it is banked (user, 2026-11-01): the
    # baseline moves only if no other scan moved it since this one read it, so
    # two scans at once never bank the same card twice. Read fresh each round.
    # A card this scan's own visit completed (« Plusieurs personnes » can) waits
    # for a later visit: `available_after_visits`. One already full, or full on
    # paper before today, does not.
    cycles_completed = 0
    card_visits, last_red_visits = new_visits, 0
    for _round in range(500):
        _c = db.customers.find_one({"id": cid}, {"_id": 0, "visits": 1, "visits_at_last_redemption": 1}) or {}
        card_visits = int(_c.get("visits") or 0)
        _raw = _c.get("visits_at_last_redemption")
        last_red_visits = int(_raw or 0)
        if not stamp_card or card_visits - last_red_visits <= reward_threshold:
            break
        claimed = db.customers.update_one(
            {"id": cid, "visits_at_last_redemption": _raw},
            {"$set": {"visits_at_last_redemption": last_red_visits + reward_threshold,
                      "updated_at": datetime.now(timezone.utc)}})
        if not getattr(claimed, "modified_count", 0):
            continue                          # another scan banked it first: read again
        try:
            db.rewards_earned.insert_one({
                "id": str(uuid.uuid4()),
                "tenant_id": token_data.tenant_id,
                "customer_id": cid,
                "threshold": reward_threshold,
                "reward_description": scan_tpl.get("reward_description") or "Récompense fidélité",
                "earned_at": datetime.now(timezone.utc),
                "status": "pending",          # claimed at the counter → "redeemed"
                "visits_at_completion": last_red_visits + reward_threshold,
                **({"visit_id": _visit_id} if _visit_id else {}),
                **({} if card_visits - last_red_visits - persons >= reward_threshold
                   else {"available_after_visits": card_visits}),
            })
        except Exception as _e:
            print(f"scan_visit: could not bank the earned reward: {_e}")
        cycles_completed += 1
        last_red_visits += reward_threshold

    stamps_in_cycle = max(0, card_visits - last_red_visits) if stamp_card else 0
    stamps_capped = min(stamps_in_cycle, reward_threshold)
    reward_unlocked = stamp_card and stamps_in_cycle >= reward_threshold
    # Cards this visit filled (« Plusieurs personnes » can fill one — or more —
    # at once): the meter crossed a full card that many times.
    cards_completed = ((units_before + units_added) // reward_threshold - units_before // reward_threshold) \
        if stamp_card else 0

    # Notification subscription status — drives the staff scan-page prompt
    # ("This customer isn't receiving offers — show enable QR?"). We check
    # the push_subscriptions collection for any active row for this customer.
    try:
        pending_rewards = db.rewards_earned.count_documents({"customer_id": cid, "status": "pending"})
    except Exception:
        pending_rewards = 0

    # Reward eval (near_reward / unlock pushes) — after the card restarted
    # above, so it reads THIS card's stamps. Non-blocking.
    fired = {}
    try:
        fired = _evaluate_reward_state_and_notify({"id": cid}, token_data.tenant_id) or {}
    except Exception as _e:
        print(f"scan_visit: reward evaluator failed (non-fatal): {_e}")
    near = fired.get("near_reward")
    near_google = ({"kind": "near_reward", "header": near["title"], "body": near["body"]}
                   if isinstance(near, dict) and not near.get("deferred") else None)

    # The stamp just changed — wake every Wallet pass now, not on the
    # customer's next pull-to-refresh.
    # « Récompense débloquée » is the scan that fills the card (10/10); the
    # card is banked and restarts on the NEXT visit (the loop above).
    refresh_wallet_pass(cid, reward_earned=((cycles_completed == 0 and stamps_in_cycle == reward_threshold)
                                            if persons == 1 else cards_completed > 0),
                        google_notify=near_google)

    notification_status = "subscribed"
    try:
        has_sub = db.push_subscriptions.count_documents({"customer_id": cid}) > 0
        notification_status = "subscribed" if has_sub else "not_subscribed"
    except Exception:
        notification_status = "unknown"

    return {
        "id": cid,
        "visit_id": _visit_id,
        "barcode_id": cust.get("barcode_id"),
        "name": cust.get("name", ""),
        "email": cust.get("email", ""),
        "visits": new_visits,
        "points": new_points,
        # What this scan added, by the card's rules — the till shows it.
        "points_earned": points_to_add,
        # The offer or reward the till put on this visit, and whether it went
        # through. The visit stands either way; the receipt says if it did not.
        "applied": applied,
        # Objectifs this visit reached — the receipt congratulates, the till
        # hands them over from the « à remettre » list like any other reward.
        "objectifs_won": objectifs_won,
        "amount_paid": round(float(req.amount_paid or 0), 2),
        "total_amount_paid": round(new_paid, 2),
        "tier": new_tier,
        "previous_tier": previous_tier,
        "tier_upgraded": tier_rank.get(new_tier, 0) > tier_rank.get(previous_tier, 0),
        # where this visit counts (the scan's establishment, 2026-10-12)
        "visit_branch_id": req.branch_id or None,
        "branch_id": req.branch_id or cust.get("branch_id"),
        # Cycle-aware stamps math — the staff page renders these directly.
        "stamps_in_cycle":  stamps_capped,
        "reward_threshold": reward_threshold,
        "reward_unlocked":  reward_unlocked,
        "visits_at_last_redemption": last_red_visits,
        # How many completed cards are waiting to be claimed at the counter.
        "rewards_pending": pending_rewards,
        # the card still on the phone? (features/card_status) — the receipt
        # offers to give it back when it is not
        "card_state": _card_state_of(cid),
        # can this scan reach the card in the client's Wallet? (user, 2026-11-07)
        "wallet_link": _wallet_link_of(cid),
        "cycle_restarted": cycles_completed > 0,
        # stamps moved from a paper card at this scan (0 when none)
        "paper_stamps": paper["stamps"] if paper else 0,
        # The receipt in the card's own unit (QA BUG-009): the programme, and
        # for tampons what this scan gave and where the card stands, counted
        # in tampons — « +1 tampon » was written whatever « visites par
        # tampon » said, and 6/20 showed for 3 tampons out of 10.
        "programme": programme,
        "stamps_earned": (visit_stamps + (paper["stamps"] if paper else 0)) if stamp_card else 0,
        # « Plusieurs personnes »: how many this visit was for, and the cards
        # it filled (one person: 0 or 1)
        "persons": persons,
        "cards_completed": cards_completed,
        # the reward the next visit can hand over, once this visit and what it
        # applied are written (user, 2026-11-05)
        "next_visit_reward": _next_visit_reward_of(token_data.tenant_id, cid),
        "stamps_on_card": stamps_capped // per_stamp_scan,
        "stamps_target": reward_threshold // per_stamp_scan,
        # the filleul's parrainage reward, when this visit validated it
        "referral_reward": (referral_paid or {}).get("referee_reward") or "",
        # Campagnes (2026-10-10): défis this visit won, rewards to hand over,
        # and the offers valid right now — the till reminds the staff
        "defis_won": defis_won,
        "defi_rewards": _defi_rewards_of(cid),
        "offers_active": _offers_active_for(token_data.tenant_id, cid, _visit_id),
        # Notification status — drives staff prompt to encourage enable.
        "notification_status": notification_status,
        # the « activer les notifications » QR the till shows is opened by the
        # customer's own phone: it carries the owner key (services/card_owner)
        "card_key": _card_owner.key_for(cust.get("barcode_id", "")),
    }


def _next_visit_reward_of(tenant_id: str, customer_id: str) -> Optional[Dict[str, Any]]:
    """Never fatal: the visit is written, a line on the receipt must not undo that."""
    try:
        from features import scan_page as _SP
        return _SP.next_visit_reward(tenant_id, customer_id)
    except Exception as _e:
        print(f"scan_visit: next visit's reward not read (non-fatal): {_e}")
        return None


@app.get("/api/owner/scan/wallet-link")
def scan_wallet_link(barcode: str = "",
                     token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager", "staff"]))):
    """The receipt asks again while the client adds the card to a Wallet
    (user, 2026-11-11, a client: scanned 20 s before Google saved the
    card, the till kept saying « pas encore ajouté »). The link state only —
    no name, no number; this shop's cards only."""
    from features import wallet_passes as _WP
    bc = barcode_from(barcode)
    if not bc:
        raise HTTPException(status_code=400, detail="Code de carte manquant.")
    cust = db.customers.find_one({"tenant_id": token_data.tenant_id, "barcode_id": bc},
                                 {**_WP.LINK_FIELDS, "deleted_at": 1})
    if not cust:
        raise HTTPException(status_code=404, detail="Aucun client trouvé avec ce code.")
    if cust.get("deleted_at"):
        raise HTTPException(status_code=410, detail=DELETED_CARD_MSG)
    return _WP.link_state(cust)


def _wallet_link_of(customer_id: str) -> Optional[Dict[str, Any]]:
    """Never fatal: the visit is written; a warning on the receipt must not undo that."""
    try:
        from features import wallet_passes as _WP
        return _WP.wallet_link(customer_id)
    except Exception as _e:
        print(f"scan_visit: wallet link not read (non-fatal): {_e}")
        return None


def _card_state_of(customer_id: str) -> Dict[str, Any]:
    try:
        from features import card_status as CS
        return CS.state_of(db.customers.find_one({"id": customer_id}, {"_id": 0, **CS.FIELDS}) or {})
    except Exception:
        return {"state": "active", "label": "Active", "at": None}


def _rewards_pending(customer_id: str) -> int:
    """Full cards waiting at the counter (rewards_earned « pending »)."""
    try:
        return db.rewards_earned.count_documents({"customer_id": customer_id, "status": "pending"})
    except Exception:
        return 0


def _cycle_start_for_customer(customer_id: str, tenant_id: str) -> Optional[datetime]:
    """The boundary that defines a customer's current 'card cycle' — the
    moment of their most recent reward redemption (or None if they've never
    redeemed). Notifications fired before this don't count for dedup."""
    last = db.rewards_redeemed.find_one(
        {"customer_id": customer_id, "tenant_id": tenant_id},
        sort=[("redeemed_at", -1)],
    )
    # …or the moment a full card restarted on its own (banked, unclaimed):
    # without it, « Récompense proche » never came back on the next card.
    banked = db.rewards_earned.find_one(
        {"customer_id": customer_id, "tenant_id": tenant_id},
        sort=[("earned_at", -1)],
    )
    times = [t for t in ((last or {}).get("redeemed_at"), (banked or {}).get("earned_at")) if t]
    times = [t if getattr(t, "tzinfo", None) else t.replace(tzinfo=timezone.utc) for t in times]
    return max(times) if times else None


def _has_recent_notification(customer_id: str, tenant_id: str, notif_type: str,
                              cycle_start: Optional[datetime]) -> bool:
    """Did this customer already get a notification of this type this cycle?"""
    q = {"customer_id": customer_id, "tenant_id": tenant_id, "type": notif_type}
    if cycle_start is not None:
        q["sent_at"] = {"$gt": cycle_start}
    return db.push_notifications.find_one(q) is not None


@_SC.customer_store("customer_doc")
def _evaluate_reward_state_and_notify(customer_doc, tenant_id: str) -> Dict[str, Any]:
    """Compute the customer's current reward state, fire any missing
    near_reward / reward_unlocked notifications, and return what changed.

    Idempotent: calling twice in quick succession is safe — the second call
    sees the just-inserted notification and skips. This is what makes it safe
    to call from BOTH scan_visit (per scan) AND save_card_template (per save).

    Used by:
      • scan_visit — fires when a customer crosses thresholds via a real visit.
      • save_card_template — fires when the owner reduces threshold/notify_before,
        catching customers who were already past the new bar.
    """
    fired = {"near_reward": False, "reward_unlocked": False}

    # Re-fetch a fresh copy of the customer in case the caller passed a stale obj
    cid = customer_doc.id if hasattr(customer_doc, "id") else customer_doc.get("id")
    cust = db.customers.find_one({"id": cid, "tenant_id": tenant_id})
    if not cust:
        return fired

    card_template = db.card_templates.find_one({"tenant_id": tenant_id})
    if not card_template:
        return fired
    # « Carte complète » belongs to a Tampons card only (QA R7 BUG-009): a
    # points card's visits never fill a stamp card. Its « bientôt disponible »
    # (X points to go) is the automation's below, on every programme.
    from features import loyalty_card as _LCE
    stamp_card = _LCE._programme(card_template) == "stamps"

    visits_per_stamp = max(int(card_template.get("visits_per_stamp", 1) or 1), 1)
    threshold_stamps = max(int(card_template.get("reward_threshold_stamps", 10) or 10), 1)
    notify_before    = max(int(card_template.get("notify_before_reward", 1) or 1), 0)
    reward_description = card_template.get("reward_description") or "Une récompense"

    visits = int(cust.get("visits", 0) or 0)
    # this card's stamps: lifetime visits never reset (tiers), the card does
    in_cycle = max(0, visits - int(cust.get("visits_at_last_redemption", 0) or 0))
    stamps_earned = in_cycle // visits_per_stamp
    approach_threshold = threshold_stamps - notify_before

    tenant_doc = db.tenants.find_one({"id": tenant_id}) or {}
    biz = tenant_doc.get("campaign_sender_name") or tenant_doc.get("name") or "votre boutique"
    first_name = (cust.get("name", "").split(" ")[0] or "").strip()

    cycle_start = _cycle_start_for_customer(cid, tenant_id)
    now = datetime.now(timezone.utc)

    # ---- "Récompense proche" ----
    # Automatic, worded and timed by the shop on the Automatisations page
    # (features/auto_messages.py): N visits (2 by default) from the reward,
    # once per card cycle — on a points card too.
    try:
        from features import auto_messages as _AM
        from features import automations as _AU
        # « Récompense bientôt disponible » (2026-10-11): the X points / tampons
        # rule needs no visits estimate; a row saved before reads visits_left
        _left = _AM.visits_to_reward(tenant_id, cust, card_template)
        _said = [x for x in _AU.fire("near_reward", tenant_id, cust,
                                     {"visits_left": _left or -1,
                                      "cycle": cycle_start.isoformat() if cycle_start else "first"})
                 if x.get("title")]
        # the Wallet card was already told by the automation itself
        fired["near_reward"] = ({"title": _said[0]["title"], "body": _said[0]["body"], "deferred": True}
                                if _said else False)
    except Exception as _e:
        print(f"near_reward: not sent (non-fatal): {_e}")

    # ---- "Reward unlocked" push ----
    # Fires when the customer's current state is at-or-over the threshold AND
    # hasn't received an unlock push for this card cycle yet.
    if (stamp_card and stamps_earned >= threshold_stamps
        and not _has_recent_notification(cid, tenant_id, "reward_unlocked", cycle_start)
        and not customer_doc.get("paused_at")):                 # paused by the business: no message
        title = f"🎉 Récompense débloquée, {first_name} !" if first_name else "🎉 Récompense débloquée !"
        body = (
            f"Bravo, votre carte est complète ! Présentez ce message lors de votre prochaine "
            f"visite chez {biz} pour profiter de : {reward_description}."
        )
        db.push_notifications.insert_one({
            "customer_id": cid, "tenant_id": tenant_id,
            "title": title, "body": body, "type": "reward_unlocked",
            "stamps_earned": stamps_earned, "stamps_for_reward": threshold_stamps,
            "reward_description": reward_description,
            "sent_at": now,
        })
        fired["reward_unlocked"] = True
        try:
            dispatch_to_customer(tenant_id, cust, title, body, kind="reward_unlocked")
        except Exception:
            pass

    return fired

@app.get("/api/owner/card-template")
# Read by the Scan page for the points rule — so every account that scans may
# read it; only the owner changes it (PUT below).
def get_card_template(token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager", "staff"]))):
    t = db.card_templates.find_one({"tenant_id": token_data.tenant_id})
    if t:
        t.pop("_id", None)
        return t
    return CardTemplate(tenant_id=token_data.tenant_id).model_dump()

@app.post("/api/owner/card-template")
def save_card_template(req: CardTemplate, token_data: TokenData = Depends(require_role(["business_owner"]))):
    tid = token_data.tenant_id
    req.tenant_id = tid
    # Keep show_meter and show_progress_meter in sync — older renderers read the latter.
    payload = req.model_dump()
    if "show_meter" in payload and "show_progress_meter" not in payload:
        payload["show_progress_meter"] = payload["show_meter"]

    # Snapshot the OLD rule values BEFORE writing — used to detect whether the
    # change made any customer newly eligible (threshold/notify dropped).
    old_tpl = db.card_templates.find_one({"tenant_id": tid}) or {}
    old_threshold = int(old_tpl.get("reward_threshold_stamps", 10) or 10)
    old_notify = int(old_tpl.get("notify_before_reward", 1) or 1)
    from services import sector_rewards
    sector_rewards.on_full_save(db, tid, payload, old_tpl)

    db.card_templates.update_one({"tenant_id": tid}, {"$set": payload}, upsert=True)

    # Retroactive notification sweep — only worth running when the rules
    # got *more permissive* (lower threshold, or earlier notify trigger).
    new_threshold = max(int(payload.get("reward_threshold_stamps", 10) or 10), 1)
    new_notify    = max(int(payload.get("notify_before_reward", 1) or 1), 0)
    new_approach  = max(0, new_threshold - new_notify)

    threshold_dropped = new_threshold < old_threshold
    notify_widened    = new_notify > old_notify
    if threshold_dropped or notify_widened:
        # Sweep candidates: customers who, given new rules, may now be in or
        # past the approach window. Anyone below new_approach can't be eligible
        # for either notification yet, so we skip them — keeps the sweep cheap.
        visits_per_stamp = max(int(payload.get("visits_per_stamp", 1) or 1), 1)
        candidates = list(db.customers.find(
            {"tenant_id": tid, "visits": {"$gte": new_approach * visits_per_stamp}}
        ))
        for cust in candidates:
            try:
                _evaluate_reward_state_and_notify(cust, tid)
            except Exception as e:
                # Sweep must never block the save, even if one customer's
                # email send fails or their record is malformed.
                print(f"Reward eval failed for {cust.get('id')}: {e}")

    # The design (colours, banner, reward rules) changed — refresh every pass.
    try:
        from features.wallet_passes import notify_tenant     # noqa: WPS433
        notify_tenant(tid)
    except Exception as e:
        print(f"wallet notify failed: {e}")

    return payload


# ---------------------------------------------------------------------------
# New card-designer endpoints: promotion, details, typed card notifications
# ---------------------------------------------------------------------------

@app.post("/api/owner/card-template/promotion")
def save_card_promotion(
    req: CardPromotion,
    notify: bool = Query(False),
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Save the promotion block that can replace the logo area on the card.

    If notify=true, emit a push notification ("Nouvelle offre sur votre carte")
    to every customer of this tenant so their card refreshes.
    """
    t_id = token_data.tenant_id
    promo_payload = req.model_dump()
    promo_payload["updated_at"] = datetime.now(timezone.utc)
    db.card_templates.update_one(
        {"tenant_id": t_id},
        {"$set": {"promotion": promo_payload, "tenant_id": t_id}},
        upsert=True,
    )

    sent = 0
    if notify and req.enabled:
        tenant_doc = db.tenants.find_one({"id": t_id}) or {}
        biz = tenant_doc.get("campaign_sender_name") or tenant_doc.get("name") or "votre boutique"
        now = datetime.now(timezone.utc)
        title = (req.title or "Nouvelle offre disponible").strip()
        body = (req.subtitle or req.body or "Ouvrez votre carte pour en savoir plus.").strip()
        cursor = db.customers.find({"tenant_id": t_id, **_CS_NOT_PAUSED}, {"id": 1, "name": 1})
        rows = []
        for c in cursor:
            rows.append({
                "customer_id": c["id"],
                "tenant_id": t_id,
                "title": title,
                "body": body,
                "type": "promotion_update",
                "link": req.link,
                "sent_at": now,
                "sender_name": biz,
            })
        if rows:
            db.push_notifications.insert_many(rows)
            sent = len(rows)

    return {"promotion": promo_payload, "notified": sent}


@app.post("/api/owner/card-template/details")
def save_card_details(
    req: CardDetails,
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Save the tap-to-expand details section (about / hours / address / ...)."""
    t_id = token_data.tenant_id
    payload = req.model_dump()
    db.card_templates.update_one(
        {"tenant_id": t_id},
        {"$set": {"details": payload, "tenant_id": t_id}},
        upsert=True,
    )
    return {"details": payload}


@app.post("/api/owner/card-notifications")
def send_card_notification(
    req: CardTypedNotification,
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Send a typed push notification to this tenant's customers.

    Types: news | offer | flash_sale | voucher_expiry | event |
           order_status | safety | custom. Filters may narrow the audience:
      - tier: bronze | silver | gold
      - sector: matches tenant (noop here; owner endpoints are always tenant-scoped)
      - customer_ids: [..]  (specific recipients)
      - birthday_month: bool
    """
    t_id = token_data.tenant_id
    tenant_doc = db.tenants.find_one({"id": t_id}) or {}
    biz = tenant_doc.get("campaign_sender_name") or tenant_doc.get("name") or "votre boutique"

    flt: Dict[str, Any] = {"tenant_id": t_id}
    f = req.filters or {}
    if f.get("tier"):
        flt["tier"] = (f["tier"] or "").lower()
    if f.get("customer_ids"):
        flt["id"] = {"$in": list(f["customer_ids"])}
    if f.get("birthday_month"):
        today = datetime.now(timezone.utc)
        mm = f"{today.month:02d}"
        flt["birthday"] = {"$regex": f"^{mm}-"}

    now = datetime.now(timezone.utc)
    rows = []
    # Every matching customer is a recipient — the old code only collected the
    # ones with an email address, on a platform where email is switched off.
    # The projection carries what render_template() and the SMS fallback need.
    recipients = []
    for c in db.customers.find({"$and": [flt, _CS_NOT_PAUSED]}, {
        "id": 1, "tenant_id": 1, "name": 1, "email": 1, "phone": 1,
        "tier": 1, "points": 1, "visits": 1, "total_amount_paid": 1,
        "visits_at_last_redemption": 1,
    }):
        body_rendered = render_template(req.body, c, tenant_doc)
        title_rendered = render_template(req.title, c, tenant_doc)
        rows.append({
            "customer_id": c["id"],
            "tenant_id": t_id,
            "title": title_rendered,
            "body": body_rendered,
            "type": req.type,
            "link": req.link,
            "expires_at": req.expires_at,
            "sent_at": now,
            "sender_name": biz,
        })
        recipients.append((c, title_rendered, body_rendered))

    if rows:
        db.push_notifications.insert_many(rows)

    # Real delivery — push first, SMS fallback. Writing the row above only
    # puts the message in the card's inbox; without this loop the customer
    # never learns it arrived, which made flash sales useless.
    pushed = 0
    for c, title, body in recipients:
        try:
            if dispatch_to_customer(t_id, c, title, body, kind=req.type)["sent"]:
                pushed += 1
        except Exception:
            pass

    return {
        "sent": len(rows),          # written to the card inbox
        "delivered": pushed,        # actually reached a device
        "emails_sent": 0,           # email channel is disabled platform-wide
        "type": req.type,
        "title": req.title,
    }

def _customer_ids_who_visited_branch(tenant_id: str, branch_id: str) -> List[str]:
    """Returns every customer_id who has at least one visit at `branch_id`.

    This is the multi-store sharing primitive: a salon with 3 branches has ONE
    customer record per person (tenant-wide), but each branch wants to see
    'their' customers. A customer is 'a customer of branch B' if they've
    EVER visited branch B — not just because they happened to first scan there.

    Used by analytics endpoints / customer-list / map / alerts when filtering
    by a specific branch.
    """
    if not branch_id:
        return []
    cursor = db.visits.find(
        {"tenant_id": tenant_id, "branch_id": branch_id},
        {"customer_id": 1, "_id": 0},
    )
    seen = set()
    for v in cursor:
        cid = v.get("customer_id")
        if cid:
            seen.add(cid)
    return list(seen)


def _branch_customer_filter(tenant_id: str, branch_id: Optional[str]) -> dict:
    """Build a customer-collection MongoDB filter that respects 'visited at
    least once at this branch' semantics. Falls back to plain tenant filter
    when no branch is selected.

    ALWAYS excludes soft-deleted customers (those with `deleted_at` set by the
    purge tool). Use `_branch_customer_filter_with_trash` if you need to see
    them (the trash view).
    """
    base = {"tenant_id": tenant_id, "deleted_at": {"$exists": False}}
    if not branch_id:
        return base
    ids = _customer_ids_who_visited_branch(tenant_id, branch_id)
    if not ids:
        # No visits yet at this branch → return a filter that matches nothing
        # (so endpoints return empty lists rather than the whole tenant).
        return {**base, "id": {"$in": []}}
    return {**base, "id": {"$in": ids}}


# ════════════════════════════════════════════════════════════════════
# Owner-side customer cleanup — soft-delete inactive customers,
# restore from trash, hard-purge after a 30-day grace period.
# Item 31. Two-step confirm enforced on the frontend.
# ════════════════════════════════════════════════════════════════════

class PurgeInactiveRequest(BaseModel):
    days: int = 365            # threshold (days since last visit)
    dry_run: bool = True       # if True, only return what *would* be purged
    branch_id: Optional[str] = None
    include_never_visited: bool = False  # also include customers who never scanned


@app.post("/api/owner/customers/purge-inactive")
def purge_inactive_customers(
    req: PurgeInactiveRequest,
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Soft-delete customers inactive for at least `days`.

    SOFT delete — sets `deleted_at` + `delete_reason`, hides them from every
    analytics + customer-list endpoint, but keeps the row so it can be restored
    within 30 days. After 30 days a separate cleanup hard-deletes them.

    Pass dry_run=true first to preview the count, then dry_run=false to commit.
    """
    t_id = token_data.tenant_id
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=max(int(req.days), 1))

    # Build the match: tenant + (optional branch) + inactive
    match: Dict[str, Any] = {
        "tenant_id": t_id,
        "deleted_at": {"$exists": False},  # don't double-delete
    }
    if req.branch_id:
        ids_at_branch = _customer_ids_who_visited_branch(t_id, req.branch_id)
        if not ids_at_branch:
            return {"would_delete": 0, "deleted": 0, "candidates": []}
        match["id"] = {"$in": ids_at_branch}

    # Inactive = last_visit_date older than cutoff. Optionally also include
    # never-visited (no last_visit_date and created_at older than cutoff).
    if req.include_never_visited:
        match["$or"] = [
            {"last_visit_date": {"$lt": cutoff}},
            {"$and": [
                {"last_visit_date": {"$exists": False}},
                {"created_at": {"$lt": cutoff}},
            ]},
            {"$and": [
                {"last_visit_date": None},
                {"created_at": {"$lt": cutoff}},
            ]},
        ]
    else:
        match["last_visit_date"] = {"$lt": cutoff}

    candidates = list(db.customers.find(
        match,
        {"id": 1, "name": 1, "phone": 1, "email": 1, "tier": 1,
         "visits": 1, "last_visit_date": 1, "_id": 0}
    ).limit(500))

    if req.dry_run:
        return {
            "would_delete": db.customers.count_documents(match),
            "deleted": 0,
            "candidates": candidates,
            "cutoff_date": cutoff.isoformat(),
            "grace_period_days": 30,
        }

    # Commit the soft delete
    result = db.customers.update_many(
        match,
        {"$set": {
            "deleted_at": now,
            "delete_reason": f"Inactive ≥ {req.days}d (purged by owner)",
            "delete_grace_until": now + timedelta(days=30),
        }},
    )
    return {
        "would_delete": 0,
        "deleted": result.modified_count,
        "grace_period_days": 30,
        "restorable_until": (now + timedelta(days=30)).isoformat(),
    }


@app.post("/api/owner/customers/{customer_id}/restore")
def restore_customer(
    customer_id: str,
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Undo a soft-delete. Allowed any time within the 30-day grace window."""
    res = db.customers.update_one(
        {"id": customer_id, "tenant_id": token_data.tenant_id},
        {"$unset": {"deleted_at": "", "delete_reason": "", "delete_grace_until": ""}},
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Customer not found")
    return {"restored": True, "id": customer_id}


@app.get("/api/owner/customers/trash")
def list_trashed_customers(
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """List soft-deleted customers still within the 30-day grace window."""
    rows = list(db.customers.find(
        {"tenant_id": token_data.tenant_id, "deleted_at": {"$exists": True}},
        {"_id": 0, "id": 1, "name": 1, "phone": 1, "email": 1, "tier": 1,
         "visits": 1, "last_visit_date": 1, "deleted_at": 1, "delete_reason": 1,
         "delete_grace_until": 1},
    ))
    return {"trash": rows, "count": len(rows)}


def _ensure_branch_assignments(tid: str) -> None:
    """Make sure every customer and visit for this tenant has a valid `branch_id`.

    This is the single reason "All branches" shows real numbers but a specific
    branch shows 0 everywhere: customers are seeded without a branch_id, and
    public signups don't set one either. We deterministically hash each
    customer's id onto one of the tenant's branches so every customer belongs
    to exactly one real branch. Running again is a no-op — idempotent.

    Also re-fixes any customer whose branch_id doesn't match a current branch
    (stale value from a removed/renamed branch), so the fix survives edits.
    """
    tenant = db.tenants.find_one({"id": tid})
    if not tenant:
        return
    branches = tenant.get("branches") or []
    if not branches:
        return
    branch_ids = [b.get("id") for b in branches if b.get("id")]
    if not branch_ids:
        return
    valid_branch_ids = set(branch_ids)
    n = len(branch_ids)

    # Find customers that either (a) have no branch_id at all, or (b) have a
    # branch_id that doesn't correspond to any current branch. Both need fixing.
    needs_fix = list(db.customers.find(
        {"tenant_id": tid, "$or": [
            {"branch_id": None},
            {"branch_id": {"$exists": False}},
            {"branch_id": ""},
            {"branch_id": {"$nin": list(valid_branch_ids)}},
        ]},
        {"id": 1},
    ))
    if not needs_fix:
        # Still backfill visits whose branch_id is invalid, since visit records
        # are created separately and could drift.
        _backfill_visits_from_customers(tid, branch_ids)
        return

    # Multi-store (user, 2026-10-12): never a random store, never a visit
    # moved — a visit counts where it was scanned. A customer from before the
    # store links (no home store) belongs to the store of their first tagged
    # visit, else the main store.
    open_ids = [b.get("id") for b in branches if b.get("id") and b.get("status") != "closed"] or branch_ids
    main = next((b.get("id") for b in branches if b.get("is_main") and b.get("id") in open_ids), None) or open_ids[0]
    for cust in needs_fix:
        cid = cust.get("id") or ""
        first = db.visits.find_one({"tenant_id": tid, "customer_id": cid, "branch_id": {"$in": open_ids}},
                                   {"_id": 0, "branch_id": 1}, sort=[("visit_time", 1)])
        db.customers.update_one({"id": cid}, {"$set": {"branch_id": (first or {}).get("branch_id") or main}})


def _backfill_visits_from_customers(tid: str, branch_ids: list) -> None:
    """Ensure every visit carries the same branch_id as its customer. Cheap
    post-check for drift; only touches visits with a missing/invalid branch_id."""
    valid = set(branch_ids)
    bad_visits = db.visits.find(
        {"tenant_id": tid, "$or": [
            {"branch_id": None},
            {"branch_id": {"$exists": False}},
            {"branch_id": ""},
            {"branch_id": {"$nin": list(valid)}},
        ]},
        {"customer_id": 1},
    )
    # Resolve per unique customer_id to keep it tight (~1 lookup per customer).
    seen = {}
    for v in bad_visits:
        cid = v.get("customer_id")
        if not cid or cid in seen:
            continue
        cust = db.customers.find_one({"id": cid}, {"branch_id": 1})
        bid = cust.get("branch_id") if cust else None
        if bid in valid:
            seen[cid] = bid
    # only the untagged / stale visits — a visit tagged with the store where it
    # was scanned keeps it (multi-store, 2026-10-12)
    tagged = 0
    for cid, bid in seen.items():
        tagged += db.visits.update_many(
            {"tenant_id": tid, "customer_id": cid, "$or": [
                {"branch_id": None}, {"branch_id": {"$exists": False}}, {"branch_id": ""},
                {"branch_id": {"$nin": list(valid)}}]},
            {"$set": {"branch_id": bid}},
        ).modified_count
    if tagged:                   # old visits changed store: the warehouse's copy is rebuilt before any read
        from features import warehouse as _WH
        _WH.mark_dirty(tid, "store_tagging")


@app.get("/api/owner/analytics")
def owner_analytics(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    branch_id: Optional[str] = Query(None),
    period_days: Optional[int] = Query(None),
):
    """Comprehensive owner analytics.
    Uses MongoDB aggregation ($group by day/week/tier) so the whole response
    is computed in ~6 DB round-trips instead of 100+. This is the canonical
    numbers source — OwnerDashboard, AnalyticsPage, and Insights all agree.
    """
    t_id = token_data.tenant_id
    now = datetime.now(timezone.utc)
    ninety_days_ago = now - timedelta(days=90)
    twelve_weeks_ago = now - timedelta(weeks=12)

    # Ensure every customer and visit for this tenant has a branch_id, so that
    # the "By branch" filter shows real, non-overlapping slices instead of 0.
    _ensure_branch_assignments(t_id)

    # Branch-aware base filter. When branch_id is provided:
    #  - VISITS scope to that branch (one visit = one branch)
    #  - CUSTOMERS scope to "anyone who has ever visited that branch"
    #    (visit-derived membership rather than fixed home_branch).
    customer_filter = _branch_customer_filter(t_id, branch_id)
    visit_filter = {"tenant_id": t_id}
    if branch_id:
        visit_filter["branch_id"] = branch_id

    # --- Pull customers once (needed for repeat_rate, tiers, wallet count) ---
    customers = list(db.customers.find(
        customer_filter,
        {"tier": 1, "visits": 1, "pass_issued": 1}
    ))
    total_customers = len(customers)
    repeat_customers = sum(1 for c in customers if c.get("visits", 0) > 1)
    repeat_rate = (repeat_customers / total_customers * 100) if total_customers > 0 else 0
    wallet_passes_issued = sum(1 for c in customers if c.get("pass_issued"))

    tier_distribution = {"bronze": 0, "silver": 0, "gold": 0, "vip": 0}
    for c in customers:
        tier = (c.get("tier") or "bronze").lower()
        if tier in tier_distribution:
            tier_distribution[tier] += 1

    # --- Visits aggregated by day ($dateToString) — ONE round-trip ---
    visits_by_day = {}
    # Seed empty buckets so graph shows 0-days, not gaps
    for i in range(90):
        d = (now - timedelta(days=i)).strftime("%Y-%m-%d")
        visits_by_day[d] = 0
    total_visits = 0
    heatmap_raw = []
    for doc in db.visits.aggregate([
        {"$match": visit_filter},
        {"$facet": {
            "total": [{"$count": "count"}],
            "by_day": [
                {"$match": {"visit_time": {"$gte": ninety_days_ago}}},
                {"$group": {
                    "_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$visit_time"}},
                    "count": {"$sum": 1}
                }}
            ],
            "by_weekday_hour": [
                {"$match": {"visit_time": {"$ne": None}}},
                {"$project": {
                    # IMPORTANT: visit_time is stored in UTC, but the heatmap needs
                    # to read in the *shop's* local time. Hardcoded to Europe/Paris
                    # since this is a French platform — switch to a per-tenant
                    # timezone setting if non-FR shops onboard later.
                    "dow":  {"$dayOfWeek": {"date": "$visit_time", "timezone": "Europe/Paris"}},
                    "hour": {"$hour":      {"date": "$visit_time", "timezone": "Europe/Paris"}},
                }},
                {"$group": {"_id": {"dow": "$dow", "hour": "$hour"}, "count": {"$sum": 1}}}
            ]
        }}
    ]):
        total_visits = (doc.get("total") or [{"count": 0}])[0].get("count", 0) if doc.get("total") else 0
        for row in doc.get("by_day") or []:
            if row["_id"] in visits_by_day:
                visits_by_day[row["_id"]] = row["count"]
            else:
                visits_by_day[row["_id"]] = row["count"]
        heatmap_raw = doc.get("by_weekday_hour") or []

    # --- New customers aggregated by ISO week — ONE round-trip ---
    new_customers_by_week = {f"Week {i+1}": 0 for i in range(12)}
    week_filter = dict(customer_filter)
    week_filter["created_at"] = {"$gte": twelve_weeks_ago}
    for doc in db.customers.aggregate([
        {"$match": week_filter},
        {"$group": {
            "_id": {"$isoWeek": "$created_at"},
            "count": {"$sum": 1},
            "min_date": {"$min": "$created_at"}
        }},
        {"$sort": {"min_date": 1}}
    ]):
        pass  # we fill below by bucketing created_at distance from now
    # Bucket by weeks-back using already-loaded customers (small cost; already in memory elsewhere)
    week_customers = list(db.customers.find(
        week_filter,
        {"created_at": 1}
    ))
    for c in week_customers:
        ca = c.get("created_at")
        if not ca:
            continue
        weeks_back = int((now - ca).days // 7)
        if 0 <= weeks_back < 12:
            label = f"Week {12 - weeks_back}"
            new_customers_by_week[label] = new_customers_by_week.get(label, 0) + 1

    # --- Campaign performance (at most ~20 campaigns, fine to keep) ---
    # Campaigns aren't branch-scoped, but if a branch_id is set we leave
    # campaign performance empty so that UI doesn't misattribute totals.
    if branch_id:
        campaigns = []
    else:
        campaigns = list(db.campaigns.find({"tenant_id": t_id, "status": "sent"}))
    campaign_performance = [
        {
            "id": camp.get("id"),
            "name": camp.get("name", ""),
            "source": camp.get("source") or "push",
            "visits_after_send": camp.get("visits_from_campaign", 0),
            "delivered_count": camp.get("delivered_count", 0),
            "opens": camp.get("opens", 0),
            "opens_unique": camp.get("opens_unique", 0),
            "offer_clicks": camp.get("offer_clicks", 0),
            "sent_at": camp.get("sent_at"),
        }
        for camp in campaigns
    ]

    # --- Visit time heatmap from aggregation ---
    days_labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    hours = list(range(7, 20))
    visit_heatmap = {d: {str(h): 0 for h in hours} for d in days_labels}
    for row in heatmap_raw:
        # MongoDB dayOfWeek: 1=Sun, 2=Mon, ..., 7=Sat
        dow = row["_id"]["dow"]
        python_wd = (dow + 5) % 7  # convert to Mon=0..Sun=6
        day_name = days_labels[python_wd]
        h = row["_id"]["hour"]
        if 7 <= h < 20:
            visit_heatmap[day_name][str(h)] += row["count"]

    return {
        "total_customers": total_customers,
        "total_visits": total_visits,
        "repeat_rate": f"{repeat_rate:.1f}%",
        "repeat_rate_pct": round(repeat_rate, 1),
        "wallet_passes_issued": wallet_passes_issued,
        "visits_by_day": visits_by_day,
        "new_customers_by_week": new_customers_by_week,
        "tier_distribution": tier_distribution,
        "campaign_performance": campaign_performance,
        "visit_time_heatmap": visit_heatmap
    }

@app.post("/api/owner/ai-query")
def ai_query(
    req: AIQueryRequest,
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Owner AI assistant with query limits per plan"""
    t_id = token_data.tenant_id
    tenant = db.tenants.find_one({"id": t_id})
    plan = tenant.get("plan", "basic")

    # Check daily limit
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today_start + timedelta(days=1)

    daily_limit = features_for(tenant).get("ai_queries_per_day", 0)
    today_queries = db.ai_queries.count_documents({
        "tenant_id": t_id,
        "created_at": {"$gte": today_start, "$lt": today_end}
    })

    if today_queries >= daily_limit:
        raise HTTPException(
            status_code=429,
            detail=f"Daily AI query limit reached ({daily_limit} queries). Upgrade your plan for more access."
        )

    # Record query
    query_record = {
        "id": str(uuid.uuid4()),
        "tenant_id": t_id,
        "message": req.message,
        "created_at": datetime.now(timezone.utc)
    }
    db.ai_queries.insert_one(query_record)

    # Generate contextual mock response
    tenant_name = tenant.get("name", "your business")
    response_templates = [
        f"Based on {tenant_name}'s data, I recommend focusing on your Gold tier customers this month.",
        f"Your customer retention rate is strong! Consider launching a referral program to accelerate growth.",
        f"{tenant_name} shows peak engagement on weekends. Consider weekend promotions.",
        "Your average customer lifetime value is increasing. Retention strategies are working well."
    ]

    reply = random.choice(response_templates)

    return {
        "reply": reply,
        "mode": "mock",
        "daily_usage": f"{today_queries + 1}/{daily_limit}"
    }

# ========================
# PUBLIC ENDPOINTS
# ========================

# ============================================================
# PER-CARD PWA MANIFEST
#
# Why: the static /manifest.webmanifest at the site root has
# start_url="/" and scope="/". When a customer hits "Add to Home Screen"
# from /card/FT-XXXXXXXX, iOS/Android read THAT manifest, so tapping the
# home-screen icon launches the landing page — not the card they
# actually wanted to bookmark.
#
# This endpoint returns a per-card manifest with start_url set to that
# specific card's URL. The MyWalletCardPage injects a <link rel="manifest"
# href="/api/manifest/FT-XXXXXXXX"> tag dynamically when the page mounts,
# so the OS picks up the right start_url at "Add to Home Screen" time.
#
# Scope = "/card/" so the installed PWA can navigate between cards if the
# customer joins multiple programmes. Anything outside /card/ opens in the
# browser as normal.
# ============================================================
@app.get("/api/manifest/{barcode_id}")
def per_card_manifest(barcode_id: str, k: Optional[str] = None):
    bc = (barcode_id or "").strip().upper()
    # The installed app opens on the owner's link only when the page that
    # installed it had the owner key (an iPhone home-screen app keeps its own
    # storage, so the key has to travel in start_url — services/card_owner).
    start_url = f"/card/{bc}?k={k.strip().lower()}" if _card_owner.valid(bc, k) else f"/card/{bc}"
    # Best-effort enrichment: look up the customer + tenant so we can
    # personalise the PWA name to the business. If the customer doesn't
    # exist we still return a valid manifest — just with generic labels.
    name = "FidClic"
    short_name = "FidClic"
    try:
        cust = db.customers.find_one({"barcode_id": bc}) if db is not None else None
        if cust:
            t = db.tenants.find_one({"id": cust.get("tenant_id")})
            if t and t.get("name"):
                name = f"{t['name']} · Fidélité"
                short_name = t["name"][:12]
    except Exception:
        pass

    body = {
        "name": name,
        "short_name": short_name,
        "description": "Votre carte de fidélité.",
        "start_url": start_url,
        "scope": "/card/",
        "display": "standalone",
        "orientation": "portrait",
        # no theme / background colour (user, 2026-10-30): the device paints its own bars
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
        "categories": ["lifestyle", "shopping"],
        "lang": "fr",
        "dir": "ltr",
    }
    return Response(
        content=json.dumps(body),
        media_type="application/manifest+json",
        # NO cache. iOS Safari aggressively caches PWA manifests — if the
        # browser hands the OS a stale start_url the home-screen icon
        # opens the wrong page. Forcing a fresh fetch every time the
        # link is read costs us nothing (it's a tiny JSON blob) and
        # eliminates the cache-staleness class of bugs entirely.
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


def _tenant_by_slug(slug: str):
    """A signup link names a shop by its current slug — or by one it had
    before a rename, so a QR code already printed on a counter keeps working."""
    return db.tenants.find_one({"slug": slug}) or db.tenants.find_one({"previous_slugs": slug})


@app.get("/api/join/{slug}")
def get_join_info(slug: str, store: Optional[str] = None):
    t = _tenant_by_slug(slug)
    if not t:
        raise HTTPException(status_code=404, detail="Tenant not found")
    _st = None
    if store:                    # an establishment's link: its own card (logo, reward…)
        from features import store_links as _SL
        _st = _SL.store_by(t, store)
        if _st:
            _SC.set_store(t["id"], _st["id"])
    t.pop("_id", None)
    # « Cartes » switched off by the super admin: the page says it is closed
    from features import plan_limits as _pl
    t["signups_closed"] = not _pl.allows_tenant(t.get("id"), "cards")
    # The shop's own consent sentence, privacy policy and cookie notice
    # (Paramètres › Données & confidentialité) — naming the establishment
    # the customer joins, not the account (2026-10-14: « ROYAL TRIM LIBÉRTÉ »
    # on a PALISSY signup)
    try:
        from features.privacy_page import public_view
        t["privacy_public"] = public_view({**t, "name": _st.get("name") or t.get("name")} if _st else t)
    except Exception:
        pass
    # Public: anyone with the link reads this. Only what the signup page
    # shows — never the shop's payment, PIN, SIRET or team fields (audit
    # 2026-12-21: the whole tenant record went out).
    return {k: t.get(k) for k in JOIN_INFO_FIELDS if k in t}


JOIN_INFO_FIELDS = ("id", "slug", "name", "signups_closed", "privacy_public")

# kept for older imports; the list itself lives in services/sources.py
ALLOWED_ACQUISITION_SOURCES = {"instagram", "facebook", "whatsapp", "tiktok", "google", "qr_store", "website", "autre"}

class JoinRequest(BaseModel):
    name: str
    # the full date of birth, set by _check_join_fields (YYYY-MM-DD)
    _birth_date: Optional[str] = PrivateAttr(default=None)
    # Email is OPTIONAL — many walk-in customers don't have one handy,
    # and forcing it kills conversion. When blank, dedup falls back to
    # phone-only and email-based campaigns (drips, receipts) silently
    # skip this customer with no error.
    email: Optional[str] = ""
    phone: str
    postal_code: str
    # Kept for imports and older clients that still send one; the signup form
    # no longer asks, because the postal code says it more precisely.
    city: Optional[str] = ""
    birthday: str
    acquisition_source: Optional[str] = None
    # (« étudiant » is no longer asked nor kept — user, 2026-10-30; an old form
    # still sending it is ignored.)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    # Multi-touch attribution: every URL ?src=... the visitor landed on
    # before signing up, in chronological order. Frontend collects via
    # localStorage and sends the full chain on submit.
    touchpoints_history: Optional[list] = None
    # RGPD consent (Art. 6/7): must be explicitly True for NEW signups.
    # Optional+False default keeps old cached frontends from 500ing on
    # the dedup path (existing customers), but new customer creation is
    # refused without it.
    consent: Optional[bool] = False
    consent_policy_version: Optional[str] = None
    # The loyalty card whose QR brought this person here. There is no referral
    # link and no second QR: an existing customer's own card IS the invitation.
    # Recorded as a PENDING referral — nobody is credited until this new
    # customer actually comes in, because a signup is free to fake and a visit
    # is not.
    parrain_barcode: Optional[str] = None
    # Multi-store (2026-10-12): the establishment of the link (its slug) or the
    # one chosen on the form — the customer's home store (features/store_links)
    store: Optional[str] = None
    # « Oui, je veux aussi la carte de cet établissement » — the answer to the
    # 409 « other_store_card » below. Without it a person who already has a
    # card somewhere in this account is never given a second one silently.
    confirm_other_store: Optional[bool] = False

def _check_join_fields(req: "JoinRequest", profile_optional: bool = False, by_field: bool = False) -> None:
    """What the signup form says, checked by the server too (QA UX10,
    2026-10-08: « abc », « ABCDE » and « 13-99 » were never refused here —
    only the browser stood in the way). French messages naming the field;
    the same rules as the shop's « Modifier la fiche » (services/customer_fields).

    `profile_optional`: the merchant API (POST /api/v1/customers) documents
    postal code and birthday as optional — a till rarely has them. They are
    still checked when given. Requiring them there broke every API signup
    without a postal code (found 2026-10-09).

    `by_field`: the signup page shows each refusal under its own field
    (detail {code: "invalid_field", field, message})."""
    from services import customer_fields as CF

    def field(name, fn, *a, **k):
        try:
            return fn(*a, **k)
        except HTTPException as e:
            if not by_field:
                raise
            raise HTTPException(status_code=400, detail={"code": "invalid_field", "field": name, "message": e.detail})

    req.name = field("name", CF.name, req.name)
    req.phone = field("phone", CF.phone, req.phone)
    if req.postal_code or not profile_optional:
        req.postal_code = field("postal_code", CF.postal_code, req.postal_code)
    if req.birthday or not profile_optional:
        # the full date on the signup page (user, 2026-10-09: the age shows in
        # Clients); the merchant API may still send day and month only
        b = field("birth", CF.birth, req.birthday, need_year=not profile_optional)
        req.birthday = b["birthday"]
        req._birth_date = b["birth_date"]
    req.email = field("email", CF.email, req.email)


def _card_in_another_store(tid: str, home: str, phone_key: str, email: str) -> Optional[dict]:
    """This person's live card at another establishment of the same account,
    or None. Matched the way the signup matches inside one store: the phone
    first, then the e-mail. Clients from before the establishments (no store)
    belong to the main one, so they count as « another » everywhere else."""
    from services import customer_fields as _CF
    main = _SC.main_store(tid)
    mine = [home, None, ""] if home == main else [home]
    flt = {"tenant_id": tid, "branch_id": {"$nin": mine},
           "$or": [{"deleted_at": {"$exists": False}}, {"deleted_at": None}]}
    rows = list(db.customers.find(flt, {"_id": 0, "id": 1, "barcode_id": 1, "phone": 1, "email": 1, "branch_id": 1}))
    if phone_key:
        hit = next((c for c in rows if _CF.phone_digits(c.get("phone")) == phone_key), None)
        if hit:
            return hit
    if email:
        return next((c for c in rows if (c.get("email") or "").strip().lower() == email), None)
    return None


@app.post("/api/join/{slug}")
def join_program(slug: str, req: JoinRequest, request: Request = None):
    # « Cartes » switched off by the super admin (2026-11-11): closed, before
    # anything typed is even read
    from features import plan_limits as _pl
    _t0 = _tenant_by_slug(slug)
    if _t0 and not _pl.allows_tenant(_t0["id"], "cards"):
        raise HTTPException(status_code=403, detail=_pl.locked(_pl.tenant_features(_t0["id"]), "cards"))
    # Only in-process callers (the merchant API) come without a request: the
    # public page always has one, so it can never skip the profile fields.
    _check_join_fields(req, profile_optional=request is None, by_field=request is not None)
    # Where they came from (services/sources): the channel of the link they
    # opened, or their own answer — never a guess. An unknown word used to be
    # filed as « QR code en magasin », so a WhatsApp signup read as an in-store
    # one (user, 2026-10-08). Unknown now stays unknown.
    from services import sources as _src
    raw_src = req.acquisition_source
    src_key = _src.normalize(raw_src)
    t = _tenant_by_slug(slug)
    if not t:
        raise HTTPException(status_code=404, detail="Tenant not found")
    tid = t["id"]
    # 100 new cards per hour per internet address and shop (user, 2026-12-22):
    # a shop's wifi carries many real customers, a script making fake cards
    # stops there. The merchant API (no request) answers to its own limits.
    _signup_ip = ""
    if request is not None:
        from features import login_guard as _LG
        _signup_ip = _client_ip(request)
        _LG.check_signup(tid, _signup_ip)
    # An employee's own link or QR (/inscription/<compte>/e-marie): the word is
    # read HERE, against this account — a word is never an id, and an archived
    # or unknown word brings no employee at all rather than someone else's
    # (user, 2026-10-16: « ek employee k qr se signup kiya and woh dusre
    # employee k hisse mein dikha » must be impossible).
    agent = None
    try:
        from features import signup_agents as _SA
        if _src.is_agent(src_key):
            found = _SA.agent_by_id(tid, _src.agent_id(src_key))
            agent = found if found and not found.get("archived_at") else None
        elif not src_key and raw_src:
            agent = _SA.resolve_word(tid, raw_src)
        if agent:
            src_key = _SA.source_key(agent)
    except Exception as _e:                 # noqa: BLE001 — a signup never fails on this
        print(f"join: employee link not read ({_e})")
        agent = None
    req.acquisition_source = src_key if (agent or src_key in _src.SIGNUP_SOURCES) else None
    # the employee's own establishment decides, not the address the link was
    # pasted into: a client brought by Marie of Palissy is a Palissy client
    if agent and agent.get("store_id"):
        req.store = agent["store_id"]

    # Who is already a customer here (user, 2026-10-09).
    #   • A phone number is one customer (« 06 12… », « +33 6 12… » alike —
    #     services/customer_fields.phone_digits).
    #   • An e-mail is one customer too (QA F16): a new phone with someone
    #     else's e-mail is refused, as « Modifier la fiche » already does.
    # Erased customers (deleted_at) no longer count.
    #   • Per establishment (user, 2026-10-14): a client of Liberté who signs
    #     up at Palissy is a new client there, with a card of his own. The
    #     home store is known first (the link, the form, the parrain's).
    from services import customer_fields as _CF
    from features import store_links as _SL
    _parrain = db.customers.find_one({"tenant_id": tid, "barcode_id": str(req.parrain_barcode or "").strip().upper()},
                                     {"_id": 0, "branch_id": 1}) if req.parrain_barcode else None
    home = _SL.home_for_signup(t, req.store, _parrain, strict=request is not None,
                               parrain_link=bool(str(req.parrain_barcode or "").strip()))
    norm_email = (req.email or "").strip().lower()
    phone_key = _CF.phone_digits(req.phone)
    live = {"tenant_id": tid, "$or": [{"deleted_at": {"$exists": False}}, {"deleted_at": None}]}
    if home:
        # the main store's clients include those never given a store
        live = {"$and": [live, {"branch_id": {"$in": [home, None, ""]} if home == _SC.main_store(tid) else home}]}
    phone_match = next((c for c in db.customers.find(live, {"_id": 1, "id": 1, "barcode_id": 1, "phone": 1})
                        if phone_key and _CF.phone_digits(c.get("phone")) == phone_key), None)
    email_match = None
    if norm_email and not phone_match:
        email_match = db.customers.find_one(
            {**live, "email": {"$regex": f"^{re.escape(norm_email)}$", "$options": "i"}},
            {"_id": 1, "id": 1, "barcode_id": 1})
    existing = phone_match or email_match
    if existing and request is None:
        # The merchant API (signed in as the shop) gets the existing card back,
        # as documented: « same phone or e-mail → the existing card ».
        return {"barcode_id": existing["barcode_id"], "message": "Already joined",
                "card_key": _card_owner.key_for(existing["barcode_id"]), "already_member": True}
    if existing:
        # The public page never hands over a card it did not create (user,
        # 2026-10-09): typing someone's number used to open THEIR card, owner
        # key included — points, « Télécharger / Supprimer mes données ».
        # Their own card is in their Wallet, or shown at the counter.
        shop = (_SC.store_name(tid, home) if home else None) or t.get("name") or "ce commerce"
        if phone_match:
            code = "already_member"
            message = (f"Ce numéro a déjà une carte chez {shop}. "
                       "Ouvrez-la depuis votre Wallet ou demandez-la en caisse.")
        else:
            code = "email_taken"
            message = f"Cet e-mail est déjà utilisé pour une carte chez {shop}."
        if req.parrain_barcode and phone_match:
            message += " Le parrainage est réservé aux nouveaux clients."
        raise HTTPException(status_code=409, detail={"code": code, "message": message})

    # A card at ANOTHER establishment of the same account. Each one keeps its
    # own card — that is the rule (2026-10-14) — but a second card is never
    # made behind the person's back: they came for ONE shop and would find a
    # stranger's name in their Wallet (user, 2026-10-22: « khud se card add n
    # ho jaaye jab tak customer ne n kiya ho khud se »). The page says where
    # their card already is and asks; `confirm_other_store` is the yes.
    if request is not None and home and not req.confirm_other_store:
        other = _card_in_another_store(tid, home, phone_key, norm_email)
        if other:
            there = _SC.store_name(tid, other.get("branch_id")) or t.get("name") or "ce commerce"
            here = _SC.store_name(tid, home) or t.get("name") or "cet établissement"
            raise HTTPException(status_code=409, detail={
                "code": "other_store_card", "store_name": there, "here": here,
                "message": (f"Vous avez déjà une carte chez {there}. Chaque établissement a la sienne : "
                            f"voulez-vous aussi celle de {here} ?")})

    # ─── Plan cap enforcement ───────────────────────────────────────────
    # Block new customer creation once the tenant reaches the cap defined
    # in PLAN_FEATURES for their current plan. Soft-deleted customers are
    # NOT counted, so a business that purges inactives frees up slots.
    # Existing customers (dedup hit above) bypass this check — never
    # block someone who's already in the programme from updating their
    # record.
    plan = t.get("plan", "basic")
    features = features_for(t)
    plan_cap = features.get("max_customers", 500)

    # The plan counts ACTIVE customers: someone who has come at least once in
    # the last year. A client who stopped coming two years ago stays in the
    # merchant's database — visible, exportable, campaignable — and simply
    # does not count. The merchant pays for the base they actually work with.
    current_count = count_active_customers(tid)

    # Second, narrower limit: how many NEW cards can be created this calendar
    # month. This is the growth valve, and it resets on the 1st.
    monthly_cap = int(features.get("new_cards_per_month") or 0)
    if monthly_cap > 0:
        month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        issued_this_month = db.customers.count_documents({"tenant_id": tid, "created_at": {"$gte": month_start}})
        if issued_this_month >= monthly_cap:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "monthly_cards_limit_reached",
                    "message": ("Ce programme a atteint son nombre de nouvelles cartes pour ce mois-ci. "
                                "Réessayez le 1er du mois prochain, ou demandez au commerçant de passer "
                                "à la formule supérieure."),
                    "plan": plan,
                    "monthly_cap": monthly_cap,
                    "issued_this_month": issued_this_month,
                },
            )

    if current_count >= plan_cap:
        next_plan = NEXT_PLAN.get(plan)
        next_plan_cap = get_plan_features(next_plan).get("max_customers") if next_plan else None
        next_plan_price = (PLAN_PRICES.get(next_plan) or None) if next_plan else None     # None = sur devis
        raise HTTPException(
            status_code=403,
            detail={
                "code": "plan_limit_reached",
                "message": (
                    f"Ce programme de fidélité est temporairement complet "
                    f"({plan_cap} clients actifs). Le commerçant doit augmenter "
                    f"sa limite avant que vous puissiez vous inscrire."
                ),
                "plan": plan,
                "plan_cap": plan_cap,
                "current_count": current_count,
                "next_plan": next_plan,
                "next_plan_cap": next_plan_cap,
                "next_plan_price": next_plan_price,
            },
        )

    # ─── RGPD consent gate (Art. 7 — proof of consent) ─────────────────
    # New customer creation REQUIRES an explicit consent tick. The consent
    # record (timestamp, policy version, IP, source) is stored on the
    # customer document — that record is the CNIL-facing proof.
    if not req.consent:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "consent_required",
                "message": ("Vous devez accepter l'utilisation de vos données "
                            "pour le programme de fidélité avant de vous inscrire."),
            },
        )

    barcode_id = "FT-" + str(uuid.uuid4().hex[:8]).upper()
    c = Customer(
        id=str(uuid.uuid4()),
        tenant_id=tid,
        barcode_id=barcode_id,
        name=req.name,
        email=req.email,
        phone=req.phone,
        postal_code=req.postal_code,
        birthday=req.birthday,
        acquisition_source=req.acquisition_source,
        latitude=req.latitude,
        longitude=req.longitude
    )
    cust_doc = c.model_dump()
    # The home store: the store of the link / the form, or the parrain's
    # (features/store_links) — found above, before anything is written.
    cust_doc["branch_id"] = home
    if getattr(req, "_birth_date", None):
        cust_doc["birth_date"] = req._birth_date           # YYYY-MM-DD → the age in Clients
    # Brought by a friend's card: « Parrainage », whatever link or answer came
    # with it — « QR code en magasin » is only for customers who came on their
    # own, so the two never overlap (user, 2026-10-08).
    if req.parrain_barcode and db.customers.find_one(
            {"tenant_id": tid, "barcode_id": str(req.parrain_barcode).strip().upper()}, {"_id": 1}):
        cust_doc["acquisition_source"] = "referral"
    # Signed up through the page itself — what "Taux de conversion" on
    # Paramètres › Lien d'inscription compares with the page's visits.
    cust_doc["signup_channel"] = "join_page"
    # The place comes from the postal code — finer than a town name, and one
    # less field between a customer and their card. An import that supplies a
    # city is still honoured.
    typed_city = (req.city or "").strip()
    if typed_city:
        cust_doc["city"] = typed_city[:80]
    else:
        try:
            from services import communes
            resolved = communes.label_for(req.postal_code)
            if resolved and resolved != str(req.postal_code).strip():
                cust_doc["city"] = resolved
        except Exception as exc:
            print(f"commune lookup failed (non-fatal): {exc}")
    # Multi-touch attribution: store the full chain of touchpoints (every
    # ?src= the visitor passed through) plus first-touch + last-touch
    # convenience fields. This makes "joined via QR but originally found
    # us on Instagram" reportable.
    if req.touchpoints_history and isinstance(req.touchpoints_history, list):
        clean_chain = []
        seen = set()
        for tp in req.touchpoints_history:
            if not isinstance(tp, dict):
                continue
            src = _src.normalize(tp.get("source"))
            ts = tp.get("ts")
            if src and src in _src.SIGNUP_SOURCES:
                key = f"{src}|{ts or ''}"
                if key not in seen:
                    seen.add(key)
                    clean_chain.append({"source": src, "ts": ts})
        if clean_chain:
            cust_doc["touchpoints_history"] = clean_chain
            cust_doc["first_touch_source"] = clean_chain[0]["source"]
            cust_doc["last_touch_source"] = clean_chain[-1]["source"]
    # RGPD consent proof — immutable record of what was accepted and when.
    cust_doc["consent"] = {
        "accepted": True,
        "ts": datetime.now(timezone.utc),
        "policy_version": req.consent_policy_version or CURRENT_PRIVACY_POLICY_VERSION,
        "source": "join_page",
        "ip": _client_ip(request),
    }
    db.customers.insert_one(cust_doc)
    if _signup_ip:
        _LG.count_signup(tid, _signup_ip)
    log_audit("gdpr.consent_given", actor=barcode_id, actor_type="customer",
              tenant_id=tid, target=cust_doc["id"], request=request,
              meta={"policy_version": cust_doc["consent"]["policy_version"]})
    # Parrainage. Wrapped: a referral that cannot be recorded must never cost
    # someone their loyalty card.
    parrainage = None
    if req.parrain_barcode:
        try:
            from features import plan_limits as _pl
            if not _pl.allows_tenant(tid, "referral"):     # Parrainage not in the business's plan
                raise RuntimeError("referral not in plan")
            from features.referrals import record as _record_referral
            parrainage = _record_referral(tid, req.parrain_barcode, cust_doc)
        except Exception as _e:
            print(f"join: referral not recorded (non-fatal): {_e}")
    # Bienvenue points (Carte de fidélité). The Bienvenue MESSAGE waits for
    # the card to land in Apple / Google Wallet (features/automations
    # .wallet_added, user 2026-10-11: « sirf Wallet add pe »).
    welcome = None
    try:
        from features import auto_messages as _AM
        from features import automations as _AU
        _pts = _AM.credit_welcome_points(tid, cust_doc)       # Carte de fidélité › points de bienvenue
        _fresh = db.customers.find_one({"id": cust_doc["id"]}, {"_id": 0}) or cust_doc
        _AU.fire("custom", tid, _fresh, {"event": "signup"})                    # « Personnalisée »
        if _pts:
            welcome = {"title": None, "message": None, "points": _pts}
    except Exception as _e:
        print(f"join: welcome not sent (non-fatal): {_e}")
    # API & Intégrations: the business's webhooks hear about the new card.
    try:
        from features.merchant_api import emit_customer
        emit_customer("customer.created", tid, cust_doc.get("id"))
    except Exception as _e:
        print(f"join: webhook not sent (non-fatal): {_e}")
    return {"barcode_id": barcode_id, "message": "Welcome!",
            # this phone now holds the card (services/card_owner)
            "card_key": _card_owner.key_for(barcode_id),
            "parrainage": bool(parrainage), "welcome": welcome}

# ========================
# WALLET CARD (public, barcode-keyed) — Captain Wallet style
# Rich customer-facing card view with offers, push notifications,
# auto-update toggle, and delete-card action.
# ========================

CAMPAIGN_OFFER_DAYS = 7       # without a date of its own, as on the Wallet pass (campaign_kinds.DEFAULT_LIVE_DAYS)


def _as_aware(v) -> Optional[datetime]:
    """A stored date (datetime or ISO text), with UTC when it has no zone."""
    if not v:
        return None
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(v, datetime):
        return None
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


# What a campaign shown on the card needs (offers, « Vos offres », notifications):
# its text, photo, link, kind and dates — campaign_kinds.window / is_live / labels.
CARD_CAMPAIGN_FIELDS = {"_id": 0, "id": 1, "name": 1, "content": 1, "image_url": 1, "link_url": 1, "link": 1,
                        "sent_at": 1, "status": 1, "kind": 1, "details": 1, "offer": 1, "event": 1, "defi": 1,
                        "visible_until": 1}


def _derive_offers_for_tenant(tenant_id: str, customer_id: Optional[str] = None) -> List[dict]:
    """Offers = active card-template offer + campaigns still valid.

    With a customer (the card, the « Vos offres » page), a campaign shows only
    to the customers it was sent to, and only while it is valid — sent less
    than 30 days ago, the « Valable jusqu'au » the page prints (2026-10-09:
    every campaign of the last 45 days used to reach every card, a birthday
    or VIP-only offer included, and some read as already expired).

    Each campaign-kind offer now also carries `image_url`, `body`, and
    `link` so the wallet card's tap-to-open detail modal can render the
    full content (hero image, full message, CTA link) — previously these
    fields were missing from the payload and the image the merchant
    uploaded at compose time never reached the customer's screen.
    """
    offers = []
    tpl = db.card_templates.find_one({"tenant_id": tenant_id})
    if tpl and tpl.get("active_offer_active") and tpl.get("active_offer_title"):
        until = _as_aware(tpl.get("active_offer_expires_at") or tpl.get("offer_expires_at"))
        if until and until < datetime.now(timezone.utc):
            tpl = dict(tpl, active_offer_active=False)
    if tpl and tpl.get("active_offer_active") and tpl.get("active_offer_title"):
        offers.append({
            "id": "offer-main",
            "title": tpl.get("active_offer_title"),
            "description": tpl.get("active_offer_description") or "",
            "body": tpl.get("active_offer_description") or "",
            "image_url": tpl.get("active_offer_image_url"),
            "link": tpl.get("active_offer_link"),
            "kind": "primary",
            # the shop's own offer runs until the owner stops it, or its end date
            "valid_until": until.isoformat() if until else None,
        })
    from features import campaign_kinds as _K
    now_utc = datetime.now(timezone.utc)
    # a campaign with its own end (offer, event) can run past 30 days: read a
    # year back, then keep only what is live today (features/campaign_kinds)
    cutoff = now_utc - timedelta(days=365 if customer_id else 45)
    query = {"tenant_id": tenant_id, "status": "sent", "sent_at": {"$gte": cutoff}}
    if customer_id:
        query["recipient_ids"] = customer_id
    # the fields the card shows, never recipient_ids (one shop-wide send = every
    # client's id: 60 of them made ~20 MB per card open, load review 2026-11-25);
    # served by the tenant + recipient + sent_at index (features/card_page)
    camps = list(db.campaigns.find(query, CARD_CAMPAIGN_FIELDS).sort("sent_at", -1).limit(60 if customer_id else 5))
    if customer_id:
        # live on the card, défis apart (they have their own « Défi en cours »)
        camps = [c for c in camps if c.get("kind") != "defi" and _K.is_live(c, now_utc)][:10]
    for c in camps:
        offers.append({
            "id": c.get("id"),
            "title": c.get("name"),
            "description": c.get("content", ""),
            # New fields surfaced for the detail modal.
            "body": c.get("content", ""),
            "image_url": c.get("image_url"),
            # Campagnes saves « link_url »; older senders « link » (the
            # composer's link never reached the card before, QA 2026-10-08)
            "link": _campaign_link(c),
            "sent_at": c.get("sent_at").isoformat() if c.get("sent_at") else None,
            "kind": "campaign",
            "valid_until": (_K.window(c)[1].isoformat() if c.get("sent_at") and _K.window(c)[1] else None),
            # the redesign's terms (Campagnes, 2026-10-10)
            "campaign_kind": c.get("kind"),
            "details": c.get("details"),
            "discount_label": _K.discount_label(c.get("offer")),
            "hours_label": _K.hours_label(c.get("offer")),
            "terms": _K.terms_label(c),
            "valid_from": ((s := _K.window(c)[0]) and s > now_utc and s.isoformat()) or None,
        })
    return offers


def _card_prefs_for(customer_id: str) -> dict:
    rec = db.card_prefs.find_one({"customer_id": customer_id})
    if not rec:
        return {"auto_update": True, "push_enabled": True, "deleted": False}
    rec.pop("_id", None)
    return rec


# --- Per-customer card overrides (filtered "send offer over the card") ---
# A row in db.customer_card_overrides means: for THIS specific customer in
# THIS tenant, override these middle-band fields on the card until expires_at.
# Used to push promotional overlays to a filtered segment without changing
# the global card_template seen by everyone else.
def _active_override_for(customer_id: str, tenant_id: str) -> dict:
    """Return the active (non-expired) override for one customer, or {}."""
    now = datetime.now(timezone.utc)
    row = db.customer_card_overrides.find_one({
        "customer_id": customer_id,
        "tenant_id": tenant_id,
        "is_active": True,
    })
    if not row:
        return {}
    # Expiry check: if expires_at is set and in the past, soft-deactivate it
    # so the next read is a clean miss.
    exp = row.get("expires_at")
    if exp and isinstance(exp, datetime) and exp <= now:
        db.customer_card_overrides.update_one(
            {"_id": row["_id"]},
            {"$set": {"is_active": False}},
        )
        return {}
    row.pop("_id", None)
    return row


@_SC.customer_store("cust")
def _serialize_card_payload(cust: dict) -> dict:
    """The card as every surface reads it (pass, Google, the web card), with
    the programme deciding points OR tampons (wallet_passes.apply_programme_rules,
    user 2026-10-12)."""
    payload = _serialize_card_payload_raw(cust)
    card = payload.get("card") if isinstance(payload, dict) else None
    if isinstance(card, dict):
        try:
            from features import wallet_passes as _WP
            _WP.apply_programme_rules(card)
        except Exception as exc:
            print(f"card payload: programme rules not applied (non-fatal): {exc}")
    if isinstance(payload, dict):
        # whose card: the pass / Google build reads it (a preview sample: the menu's)
        payload["store_id"] = (cust.get("branch_id") or _SC.store_for(cust.get("tenant_id"))
                               or _SC.main_store(cust.get("tenant_id")))
        _sn = _SC.store_name(cust.get("tenant_id"), payload["store_id"])
        if _sn and isinstance(payload.get("tenant"), dict):     # the client's shop is their establishment
            payload["tenant"] = {**payload["tenant"], "account_name": payload["tenant"].get("name"), "name": _sn}
        # …and its own address and phone, on the web card's « À propos » and the pass's back
        _contact = _SC.store_contact(cust.get("tenant_id"), payload["store_id"])
        if _contact:
            if isinstance(payload.get("tenant"), dict):
                payload["tenant"] = {**payload["tenant"], **_contact}
            if isinstance(card, dict):
                card["details"] = {**(card.get("details") or {}), **_contact}
    return payload


_DAYS_FR = [("monday", "Lundi"), ("tuesday", "Mardi"), ("wednesday", "Mercredi"), ("thursday", "Jeudi"),
            ("friday", "Vendredi"), ("saturday", "Samedi"), ("sunday", "Dimanche")]


def _hours_text(weekly) -> str:
    """« Lundi – Vendredi : 09:00 – 19:00 / Samedi : 10:00 – 18:00 / Dimanche :
    fermé », from Paramètres › Établissement's opening hours (days in a row
    with the same hours on one line)."""
    if not isinstance(weekly, list) or len(weekly) != 7:
        return ""
    by_day = {str(d.get("day") or "").lower(): d for d in weekly if isinstance(d, dict)}
    rows = []
    for key, label in _DAYS_FR:
        d = by_day.get(key) or {}
        rows.append((label, "fermé" if d.get("closed") else
                     f"{str(d.get('open_from') or '')[:5]} – {str(d.get('open_to') or '')[:5]}"))
    lines, i = [], 0
    while i < 7:
        j = i
        while j + 1 < 7 and rows[j + 1][1] == rows[i][1]:
            j += 1
        days = rows[i][0] if i == j else f"{rows[i][0]} – {rows[j][0]}"
        lines.append(f"{days} : {rows[i][1]}")
        i = j + 1
    return "\n".join(lines)


def _card_details(t: dict, tpl: dict) -> dict:
    """The card's « À propos » (user, 2026-10-22: « à propos établissement se
    auto aur back lines bhi »): filled by Paramètres › Établissement — its
    description, opening hours, phone, website — what was written there wins
    over the card's old details; the card's « Informations complémentaires »
    (the back of the Wallet pass) follow as sections. An establishment's own
    address and phone are laid over by _serialize_card_payload."""
    old = dict(tpl.get("details") or {})
    out = dict(old)
    if (t.get("description") or "").strip():
        out["about"] = t["description"].strip()
    if t.get("weekly_schedule"):                       # saved by the owner, not the defaults
        out["hours"] = _hours_text(t.get("weekly_schedule"))
    if (t.get("phone") or "").strip():
        out["phone"] = t["phone"].strip()
    if (t.get("website") or "").strip():
        w = t["website"].strip()
        out["website"] = w if w.startswith(("http://", "https://")) else f"https://{w}"
    if not (old.get("address") or "").strip() and (t.get("address") or "").strip():
        out["address"] = t["address"].strip()
    back = [{"title": str(r.get("label") or "").strip(), "body": str(r.get("value") or "").strip()}
            for r in (tpl.get("back_fields") or []) if isinstance(r, dict)
            and str(r.get("label") or "").strip() and str(r.get("value") or "").strip()]
    if back:
        out["custom_sections"] = list(old.get("custom_sections") or []) + back
    return out


@_SC.customer_store("cust")
def _serialize_card_payload_raw(cust: dict) -> dict:
    from features import loyalty_card as _LCK
    t = db.tenants.find_one({"id": cust["tenant_id"]}) or {}
    tpl = db.card_templates.find_one({"tenant_id": cust["tenant_id"]}) or {}
    prefs = _card_prefs_for(cust["id"])
    offers = _derive_offers_for_tenant(cust["tenant_id"], cust["id"])
    # Per-customer override (active, non-expired) — promotional overlay for a
    # filtered segment. Replaces the matching fields on the global template.
    override = _active_override_for(cust["id"], cust["tenant_id"])
    # Whitelist the override fields that may overlay on the card so a
    # corrupted/malicious row can't replace unrelated fields.
    _OVERRIDE_KEYS = {
        "strip_title", "strip_subtitle", "strip_color", "strip_text_color",
        "strip_type", "hero_image_url",
        "show_offer_box", "offer_box_text", "offer_box_subtext",
        "offer_box_color", "offer_box_ink_color",
    }
    for k in _OVERRIDE_KEYS:
        if k in override:
            tpl[k] = override[k]

    # Tier-aware design
    tier = (cust.get("tier") or "bronze").lower()
    design = tpl.get(f"{tier}_design") or tpl.get("bronze_design") or {}

    reward_threshold = tpl.get("reward_threshold_stamps", 10)
    # Stamps on the wallet card = visits SINCE the last redemption, capped
    # at the reward threshold. `visits` itself is the lifetime counter and
    # is never decremented — that's what drives tier promotion. The
    # `visits_at_last_redemption` field is set by the redemption endpoint
    # (POST /api/owner/rewards/redeem) and marks where in the visit
    # history the customer cashed in their last card.
    lifetime_visits = int(cust.get("visits", 0) or 0)
    last_redemption_visits = int(cust.get("visits_at_last_redemption", 0) or 0)
    stamps_in_cycle = max(0, lifetime_visits - last_redemption_visits)
    stamps = min(stamps_in_cycle, reward_threshold)

    # ── Merge brand_fields into the top-level template view ──────────────
    # The Card Designer save endpoint writes the merchant's design tweaks
    # under `brand_fields` (a sub-document on the template). It also
    # mirrors a HANDFUL of those fields to the top level (primary_color,
    # hero_image_url, etc) for backward-compat — but NOT the strip /
    # offer-box / greeting / QR fields. Without this merge, every
    # designer edit to strip_title, strip_subtitle, strip_color,
    # offer_box_text, etc was being saved but invisibly dropped on the
    # customer's card.
    #
    # Strategy: any key inside brand_fields that isn't already at the
    # top level wins. Top-level wins where it exists, so existing setups
    # that wrote top-level fields directly keep working.
    brand_fields = tpl.get("brand_fields") or {}
    if isinstance(brand_fields, dict):
        for k, v in brand_fields.items():
            if v is None:
                continue
            if k not in tpl or tpl.get(k) in (None, "", [], {}):
                tpl[k] = v

    return {
        "customer": {
            "id": cust["id"],
            "name": cust.get("name"),
            "email": cust.get("email"),
            "barcode_id": cust.get("barcode_id"),
            "tier": tier,
            "visits": cust.get("visits", 0),
            # THIS card's visits — the meter restarts after a full card
            # (user, 2026-10-09); `visits` stays the lifetime count
            "cycle_visits": stamps_in_cycle,
            # full cards not yet handed over: still valid (user, 2026-10-09)
            "rewards_pending": _rewards_pending(cust["id"]),
            "points": cust.get("points", 0),
            "total_amount_paid": cust.get("total_amount_paid", 0),
            "birthday": cust.get("birthday"),
            "member_since": cust.get("created_at"),
        },
        "tenant": {
            "id": t.get("id"),
            "slug": t.get("slug"),
            "name": t.get("name"),
            "phone": t.get("phone"),
            "address": t.get("address"),
            "website": t.get("website"),
            "sector": t.get("sector"),      # « Vos offres » pictures per trade
        },
        "card": {
            # Everything the Card Designer persists goes in FIRST, then the
            # explicit entries below overwrite it.
            #
            # Why: this object used to be a hand-maintained whitelist, and it
            # had drifted 25 fields behind the designer. tier_badge_bronze /
            # silver / gold / vip, show_tier, show_points, show_title,
            # show_greeting, show_barcode, show_card_number, show_back_link,
            # the whole stamp_* group, the meter_* colours and use_full_name
            # were all saved to the database, read by PremiumLoyaltyCard, and
            # never put on the wire — so the merchant changed them, the save
            # succeeded, and the customer's card rendered defaults. Any new
            # toggle added to the designer would have joined them silently.
            #
            # Spreading first (not last) is deliberate: the explicit entries
            # read from `tpl`, which already carries the per-customer override
            # overlay applied above. Raw brand_fields must never clobber that.
            **{k: v for k, v in brand_fields.items() if v is not None},
            "logo_url": tpl.get("logo_url"),
            "reward_description": tpl.get("reward_description", "Une récompense fidélité"),
            # the programme (points OR tampons) and the reward's place on the card
            "programme": tpl.get("programme"),
            # the programme as the scan applies it, and its rates — the web card
            # describes what the shop really set (QA R7 F28)
            "programme_kind": _LCK._programme(tpl),
            "points_per_euro": tpl.get("points_per_euro"),
            "cashback_rate": tpl.get("cashback_rate"),
            "points_mode": tpl.get("points_mode"),
            "reward_points": tpl.get("reward_points"),
            "reward_on_card": tpl.get("reward_on_card"),
            "reward_place": tpl.get("reward_place"),
            "reward_threshold": reward_threshold,
            "stamps_earned": stamps,
            "points_per_visit": tpl.get("points_per_visit", 10),
            "design": design,
            "active_offer": {
                "title": tpl.get("active_offer_title"),
                "description": tpl.get("active_offer_description"),
                "active": bool(tpl.get("active_offer_active")),
            },
            # --- New modern-designer fields ---
            "elements": tpl.get("elements") or {},
            "stamp_style": tpl.get("stamp_style") or tpl.get("design_mode") or "hexagon",
            "show_meter": tpl.get("show_meter") if tpl.get("show_meter") is not None else tpl.get("show_progress_meter", True),
            "promotion": tpl.get("promotion") or {"enabled": False},
            "details": _card_details(t, tpl),
            # Auchan fixed-layout (primary design path going forward)
            "auchan_layout": tpl.get("auchan_layout"),
            # Surface flat brand colors too (modern designer writes these via `elements`
            # and keeps these for legacy/fallback rendering).
            "primary_color": tpl.get("primary_color"),
            "secondary_color": tpl.get("secondary_color"),
            "accent_color": tpl.get("accent_color"),
            "background_image_url": tpl.get("background_image_url"),
            # 3-band wallet-pass layout fields — may have been overridden
            # per-customer by an active card override (filtered offer overlay).
            "layout_style":         tpl.get("layout_style"),
            # Wallet-anatomy render inputs (layout_style == "wallet"). The
            # merchant picks brand_color + surface + code_type; every other
            # colour is derived client-side in cardTheme.js. CardTemplate has
            # extra="allow", so these persist through the save endpoints
            # without model changes.
            "brand_color":          tpl.get("brand_color"),
            # Optional lifecycle set by the merchant (seasonal / campaign card).
            "pass_expiration_date":  tpl.get("pass_expiration_date"),
            # Advanced wallet options edited on the Carte de fidélité page.
            "show_card_number":      tpl.get("show_card_number"),
            "use_full_name":         tpl.get("use_full_name"),
            "back_fields":           tpl.get("back_fields"),
            "location_reminder":     tpl.get("location_reminder"),
            "location_radius_m":     tpl.get("location_radius_m"),
            "location_text":         tpl.get("location_text"),
            "header_field":          tpl.get("header_field"),
            "code_content":          tpl.get("code_content"),
            "points_change_message": tpl.get("points_change_message"),
            "stamps_change_message": tpl.get("stamps_change_message"),
            "google_links":          tpl.get("google_links"),
            "allow_sharing":         tpl.get("allow_sharing"),
            "strip_shine":           tpl.get("strip_shine"),
            # iOS 27: the poster style (default on) and the two tiles under it.
            "poster_style":          tpl.get("poster_style"),
            "featured_actions":      tpl.get("featured_actions"),
            "poster_image_url":      tpl.get("poster_image_url"),
            "offer_expires_at":      tpl.get("offer_expires_at"),
            # Onboarding step 3: "Nom sur la carte" + "Slogan" — read by
            # WalletCard / WalletPassPreview and the native pass builder.
            "card_name":            tpl.get("card_name"),
            # « Texte d'accueil sur la carte » (Carte de fidélité) first: a text
            # saved there before the two were kept in step still reaches the
            # back of the card (user, 2026-10-12), else the onboarding slogan
            "tagline":              (tpl.get("welcome_text") or "").strip() or tpl.get("tagline"),
            "surface":              tpl.get("surface"),
            "surface_color":        tpl.get("surface_color"),
            "code_type":            tpl.get("code_type"),
            "code_fallback":        tpl.get("code_fallback"),
            "logo_round":           tpl.get("logo_round"),
            "logo_ring":            tpl.get("logo_ring"),
            "logo_ring_color":      tpl.get("logo_ring_color"),
            "poster_footer_color":  tpl.get("poster_footer_color"),
            # the shop's name beside the logo, in that colour (wallet_passes.name_logo)
            "logo_text_color":      tpl.get("logo_text_color"),
            "name_logo_size":       tpl.get("name_logo_size"),   # « Taille du logo » beside the name
            "name_font":            tpl.get("name_font"),        # « Police du nom »
            "name_style":           tpl.get("name_style"),     # « Nom stylé » (wallet_passes.name_logo)
            "stamp_shape":          tpl.get("stamp_shape"),
            "google_design":        tpl.get("google_design"),
            "hero_mode":            tpl.get("hero_mode"),
            "visits_label":         tpl.get("visits_label"),
            "stamps_label":         tpl.get("stamps_label"),
            "show_stamps":          tpl.get("show_stamps"),
            "show_visits":          tpl.get("show_visits"),
            "card_bg_color":        tpl.get("card_bg_color"),
            "card_ink_color":       tpl.get("card_ink_color"),
            "strip_type":           tpl.get("strip_type"),
            "strip_color":          tpl.get("strip_color"),
            "strip_text_color":     tpl.get("strip_text_color"),
            "strip_title":          tpl.get("strip_title"),
            "strip_subtitle":       tpl.get("strip_subtitle"),
            "hero_image_url":       tpl.get("hero_image_url"),
            "hero_front_url":       tpl.get("hero_front_url"),
            "show_offer_box":       tpl.get("show_offer_box"),
            "offer_box_text":       tpl.get("offer_box_text"),
            "offer_box_subtext":    tpl.get("offer_box_subtext"),
            "offer_box_color":      tpl.get("offer_box_color"),
            "offer_box_ink_color":  tpl.get("offer_box_ink_color"),
            # Remaining PremiumLoyaltyCard knobs — without these the
            # customer card always rendered defaults even though the
            # merchant configured them in the designer.
            "logo_position":             tpl.get("logo_position"),
            "show_points_top_right":     tpl.get("show_points_top_right"),
            "points_top_right_label":    tpl.get("points_top_right_label"),
            "bottom_greeting_label":     tpl.get("bottom_greeting_label"),
            "show_qr":                   tpl.get("show_qr"),
            "qr_size":                   tpl.get("qr_size"),
            "show_birthday":             tpl.get("show_birthday"),
            "birthday_label":            tpl.get("birthday_label"),
            "show_tier_badge":           tpl.get("show_tier_badge"),
            "title_label":               tpl.get("title_label"),
            "points_label":              tpl.get("points_label"),
            "greeting_label":            tpl.get("greeting_label"),
            "back_label":                tpl.get("back_label"),
            "back_value":                tpl.get("back_value"),
            "title_font":                tpl.get("title_font"),
            "title_italic":              tpl.get("title_italic"),
            "text_on_brand":             tpl.get("text_on_brand"),
            "back_link_color":           tpl.get("back_link_color"),
            "strip_title":               tpl.get("strip_title"),
            "strip_subtitle":            tpl.get("strip_subtitle"),
            "strip_color":               tpl.get("strip_color"),
            "strip_text_color":          tpl.get("strip_text_color"),
            "strip_type":                tpl.get("strip_type"),
            # Tell the client whether this card currently has a personalised
            # overlay running (so it can show "Offre spéciale réservée" badge).
            "has_personalised_overlay": bool(override),
        },
        "offers": offers,
        # Campagnes › Défi (features/defis.py): running and won
        "defis": _defis_of(cust),
        # Automatisations: the latest message and its action button, shown at
        # the top of the card (a Wallet notification can't carry a button)
        "auto_message": _auto_message_of(cust),
        "prefs": prefs,
        "notifications": _recent_push_notifications_for(cust["id"], cust["tenant_id"]),
    }


def _defis_of(cust: dict) -> dict:
    try:
        from features import defis as _D
        return _D.card_view(cust)
    except Exception as exc:
        print(f"card: defis unavailable (non-fatal): {exc}")
        return {"running": [], "won": []}


def _campaign_link(c: dict) -> Optional[str]:
    """The campaign's link for the customer's card: http(s) only."""
    from features.campaigns_page import safe_link
    return safe_link(c.get("link_url") or c.get("link"))


def _recent_push_notifications_for(customer_id: str, tenant_id: str) -> List[dict]:
    # The campaigns sent to THIS customer (2026-10-09: every card used to list
    # every campaign of the shop, VIP-only or birthday ones included)
    cutoff = datetime.now(timezone.utc) - timedelta(days=45)
    items = []
    for c in db.campaigns.find({"tenant_id": tenant_id, "status": "sent", "sent_at": {"$gte": cutoff},
                                "recipient_ids": customer_id}, CARD_CAMPAIGN_FIELDS).sort("sent_at", -1).limit(6):
        items.append({
            "id": c.get("id"),
            "title": c.get("name"),
            "body": c.get("content", ""),
            # Surface the merchant-uploaded hero image + any CTA link so
            # the wallet card's detail modal can show them. Previously
            # these were dropped and the image at compose time was
            # effectively invisible to customers.
            "image_url": c.get("image_url"),
            "link": _campaign_link(c),
            "sent_at": c.get("sent_at").isoformat() if c.get("sent_at") else None,
            "kind": "campaign",
        })
    return items


def _log_card_open(cust: dict) -> None:
    """Record that this customer opened their card — every opening, kept on
    one row per customer per day (services/card_opens). It is what the
    Campagnes and Automatisations pages count as an "ouverture": a wallet push
    returns no read receipt."""
    try:
        from services import card_opens
        card_opens.log(db, cust)
    except Exception as exc:
        print(f"card open log failed (non-fatal): {exc}")


def _log_card_message_view(cust: dict, payload: dict) -> None:
    """The merchant writes a message on the card; this records that a customer
    actually opened the card while it was showing. It is what the Historique's
    "Messages affichés" counts — an impression, not a send.

    Deduped to one row per customer per message per day: the card is a PWA and
    gets reopened all day long, and fifty rows for one customer would tell the
    merchant nothing.
    """
    message = (payload.get("offer_box_text") or payload.get("card_message") or "").strip()
    if not message:
        return
    try:
        now = datetime.now(timezone.utc)
        day = now.strftime("%Y-%m-%d")
        db.card_message_views.update_one(
            {"customer_id": cust["id"], "day": day, "message": message[:200]},
            {"$setOnInsert": {"tenant_id": cust.get("tenant_id"), "customer_id": cust["id"],
                              "day": day, "message": message[:200], "at": now},
             "$inc": {"opens": 1}},
            upsert=True,
        )
    except Exception as exc:
        print(f"card message view log failed (non-fatal): {exc}")


SHOP_CARD_ROLES = ("business_owner", "administrateur", "manager", "staff")


def _shop_login_may_use_card(p: dict, cust: dict, request: Request, owner_only: bool) -> bool:
    """A shop or FidClic login on a customer's card. A disabled account or a
    suspended shop has no access, and a look-only account changes nothing.
    `owner_only`: the customer's data, exported or erased, follows the rule of
    Paramètres › Données & confidentialité."""
    if p.get("view_only") and (owner_only or request.method not in auth.READ_METHODS):
        return False
    role = p.get("role")
    if role == "super_admin":
        return True
    if role not in SHOP_CARD_ROLES or p.get("tenant_id") != cust.get("tenant_id"):
        return False
    if not p.get("view_by") and auth._tenant_check is not None and auth._tenant_check(p.get("tenant_id")):
        return False
    if owner_only:
        return role == "business_owner"
    if role in auth.TEAM_ROLES and auth._team_status is not None:
        status = auth._team_status(p.get("sub")) or {}
        if not status or status.get("active") is False:
            return False
    return True


def _card_customer(barcode_id: str, request: Optional[Request], with_actor: bool = False,
                   owner_only: bool = False):
    """The customer behind a card, for whoever may act on it (2026-10-09).

    A card's number is printed in its QR — shown at the counter, to friends,
    in photos — so the number alone proves nothing. Reading the card (name,
    e-mail, birthday, spend), its prefs, deleting it, exporting or erasing
    the data, or downloading the Wallet pass needs one of:
      • the owner key (services/card_owner): header X-Card-Key or ?k=, which
        only the customer's own phone holds;
      • an active shop login of that business (owner, admin, manager, staff —
        the dashboard's « Voir sa carte »), or a FidClic super admin. See
        _shop_login_may_use_card for what each may do.
    Failed lookups are counted per IP (services/card_probe): 429 past the limit.
    """
    cust, who, _stores = _card_access(barcode_id, request, owner_only=owner_only)
    # `with_actor`: who is acting — « client » when the card's own phone holds
    # the key, else the shop account's e-mail. Deleting a card can be either
    # (user, 2026-10-23: « supprimée » did not say which), so the Historique
    # and the Clients list need to know.
    return (cust, who) if with_actor else cust


def _login_stores(p: dict, tenant_id: str) -> Optional[List[str]]:
    """The establishments a shop login covers — None when it covers them all
    (the owner, a super admin, an account covering every store, or made
    before stores were assigned). features/team_access._covered's rule."""
    if p.get("role") in ("business_owner", "super_admin"):
        return None
    from features import team_access as _TA
    all_ids = [s["id"] for s in _TA.stores(tenant_id)]
    user = db.users.find_one({"email": p.get("sub")}, {"_id": 0, "role": 1, "branch_ids": 1}) or {}
    covered = _TA._covered(user, all_ids) if user else []
    return None if set(all_ids) <= set(covered) else covered


def _card_access(barcode_id: str, request: Optional[Request], owner_only: bool = False):
    """_card_customer, plus whose eyes: (customer, actor, stores) — `stores`
    the establishments a shop login covers, None for everything (the card's
    own phone, the owner, a super admin, an in-process call). Another store's
    euros are hidden from a login that does not cover it (features/card_page)."""
    from services import card_probe as _CP
    ip = _client_ip(request) if request is not None else ""
    if ip and _CP.blocked(db, ip):
        raise HTTPException(status_code=429, detail=_CP.MESSAGE)
    bc = (barcode_id or "").strip().upper()
    cust = db.customers.find_one({"barcode_id": bc})
    if not cust:
        if ip:
            _CP.fail(db, ip)
        raise HTTPException(status_code=404, detail="Carte introuvable.")
    if request is None:                       # an in-process call (tests, other features)
        return cust, None, None
    key = request.headers.get("x-card-key") or request.query_params.get("k")
    if _card_owner.valid(bc, key):
        return cust, "client", None
    token = auth._view_token(request) or request.cookies.get("access_token")
    if not token:
        header = request.headers.get("authorization") or ""
        token = header[7:] if header.startswith("Bearer ") else None
    own_shop = False          # a session of this card's own business, refused for its rights: no probe
    if token:
        p = None
        try:
            p = jwt.decode(token[7:] if token.startswith("Bearer ") else token, auth._secret(),
                           algorithms=[auth.ALGORITHM])
            ok_session = auth._session_check is None or auth._session_check(p.get("sub"), p.get("sid"))
            own_shop = bool(not p.get("purpose") and ok_session and p.get("role") in SHOP_CARD_ROLES
                            and p.get("tenant_id") == cust.get("tenant_id"))
            if not (not p.get("purpose") and ok_session and _shop_login_may_use_card(p, cust, request, owner_only)):
                p = None
        except Exception:
            p = None
        if p is not None:
            return cust, (p.get("view_by") or p.get("sub") or "l'équipe"), _login_stores(p, cust.get("tenant_id"))
    if ip and not own_shop:
        _CP.fail(db, ip)
    raise HTTPException(status_code=403, detail="Cette carte n'est pas enregistrée sur cet appareil.")


@app.get("/api/card/{barcode_id}")
def get_wallet_card(barcode_id: str, request: Request = None):
    cust, _who, stores = _card_access(barcode_id, request)
    payload = _serialize_card_payload(cust)
    # a login that does not cover the client's home store sees no euros
    # (user rule: managers see that a client exists, not another store's €)
    if stores is not None and isinstance(payload.get("customer"), dict):
        home = cust.get("branch_id") or _SC.main_store(cust.get("tenant_id"))
        if home not in stores:
            payload["customer"]["total_amount_paid"] = None
    # « Ma carte en ligne » (2026-11-25): first name, socials, the poster's photo
    from features import card_page as _CPG
    _CPG.enrich(payload, cust)
    _log_card_message_view(cust, payload)
    # The only observable "open" a wallet push has: the customer came and
    # looked at their card (also sets customers.last_card_open_at).
    _log_card_open(cust)
    return payload


class CardPrefsRequest(BaseModel):
    auto_update: Optional[bool] = None
    push_enabled: Optional[bool] = None


@app.put("/api/card/{barcode_id}/prefs")
def update_card_prefs(barcode_id: str, req: CardPrefsRequest, request: Request = None):
    cust = _card_customer(barcode_id, request)
    update = {"customer_id": cust["id"], "tenant_id": cust["tenant_id"]}
    if req.auto_update is not None:
        update["auto_update"] = req.auto_update
    if req.push_enabled is not None:
        update["push_enabled"] = req.push_enabled
    db.card_prefs.update_one({"customer_id": cust["id"]}, {"$set": update}, upsert=True)
    return _card_prefs_for(cust["id"])


def log_card_event(cust: Dict[str, Any], text: str, by: Optional[str] = None,
                   at: Optional[datetime] = None) -> None:
    """One line in Historique when a card is lost or found again (services/card_events)."""
    from services import card_events as _CE
    _CE.log(db, cust, text, by=by, at=at)


@app.delete("/api/card/{barcode_id}")
def delete_wallet_card(barcode_id: str, request: Request = None):
    cust, who = _card_customer(barcode_id, request, with_actor=True)
    now = datetime.now(timezone.utc)
    # 1) Flip pass_issued back so dashboard 'Active wallet passes' is accurate
    # 2) Stamp card_deleted_at so we can surface 'Deleted cards' as its own KPI
    db.customers.update_one(
        {"id": cust["id"]},
        {"$set": {
            "pass_issued": False,
            "card_deleted_at": now,
            # « par le client » ou le compte du commerce : les deux peuvent
            # supprimer une carte, et jusqu'ici rien ne disait lequel
            "card_deleted_by": who or "client",
        }},
    )
    log_card_event(cust, "Carte supprimée depuis la page de la carte",
                   by="le client" if (who or "client") == "client" else who, at=now)
    # Persist the prefs row too — keeps backwards compatibility with anything
    # that reads card_prefs.deleted
    db.card_prefs.update_one(
        {"customer_id": cust["id"]},
        {"$set": {
            "customer_id": cust["id"],
            "tenant_id": cust["tenant_id"],
            "deleted": True,
            "deleted_at": now,
        }},
        upsert=True
    )
    # Clean up any web-push subscriptions so we never push to a deleted device
    try:
        db.push_subscriptions.delete_many({
            "tenant_id": cust["tenant_id"],
            "customer_id": cust["id"],
        })
    except Exception:
        pass
    return {"status": "ok", "message": "Card removed from wallet"}


@app.post("/api/card/{barcode_id}/wallet-readded")
def mark_wallet_readded(barcode_id: str, request: Request = None):
    """Customer re-added the card after a previous delete. Clears card_deleted_at
    and flips pass_issued back to True so the wallet-state KPIs reflect reality."""
    cust = _card_customer(barcode_id, request)
    db.customers.update_one(
        {"id": cust["id"]},
        {"$set": {"pass_issued": True}, "$unset": {"card_deleted_at": ""}},
    )
    return {"status": "ok"}


# ─────────────────────────────────────────────────────────────────────
# RGPD — Droits des personnes (Sprint 1)
# Barcode-keyed like every other /api/card/* endpoint: possessing the
# barcode IS the customer's authentication (same model as prefs/delete).
# ─────────────────────────────────────────────────────────────────────

def _strip_mongo(doc: dict) -> dict:
    """Remove _id and make datetimes JSON-serializable."""
    if not doc:
        return {}
    doc = dict(doc)
    doc.pop("_id", None)
    for k, v in list(doc.items()):
        if isinstance(v, datetime):
            doc[k] = v.isoformat()
        elif isinstance(v, dict):
            doc[k] = _strip_mongo(v)
    return doc


def _gdpr_actor(barcode_id: str, who: Optional[str]) -> str:
    return barcode_id if who in (None, "client") else who


def _gdpr_actor_type(who: Optional[str]) -> str:
    return "customer" if who in (None, "client") else "user"


@app.get("/api/card/{barcode_id}/my-data")
def export_my_data(barcode_id: str, request: Request = None):
    """RGPD Art. 15 (accès) + Art. 20 (portabilité).

    Returns EVERYTHING we hold on this customer as one JSON document:
    profile, consent proof, visits, notifications received, reviews left,
    rewards redeemed, card prefs, and push-subscription count (endpoints
    themselves are secrets — we expose the count, not the URLs).
    """
    cust, who = _card_customer(barcode_id, request, with_actor=True, owner_only=True)
    cid, tid = cust["id"], cust["tenant_id"]
    t = db.tenants.find_one({"id": tid}) or {}

    visits = [_strip_mongo(v) for v in
              db.visits.find({"customer_id": cid}).sort("visit_time", -1)]
    notifications = [_strip_mongo(n) for n in
                     db.notifications.find({"customer_id": cid}).sort("created_at", -1).limit(500)]
    reviews = [_strip_mongo(r) for r in db.reviews.find({"customer_id": cid})]
    redemptions = [_strip_mongo(r) for r in db.rewards_redeemed.find({"customer_id": cid})]
    # visits refunded through the API (features/merchant_api): no longer counted, still held
    cancelled = [_strip_mongo(v) for v in
                 db.visits_cancelled.find({"customer_id": cid}).sort("cancelled_at", -1)]
    prefs = _card_prefs_for(cid)
    push_count = db.push_subscriptions.count_documents({"customer_id": cid})

    log_audit("gdpr.export", actor=_gdpr_actor(barcode_id, who), actor_type=_gdpr_actor_type(who),
              tenant_id=tid, target=cid, request=request,
              meta={"visits": len(visits), "notifications": len(notifications)})

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "format_version": "1.0",
        "business": {"name": t.get("name"), "slug": t.get("slug")},
        "profile": _strip_mongo(cust),
        "consent": _strip_mongo(cust.get("consent") or {}),
        "visits": visits,
        "visits_cancelled": cancelled,
        "notifications_received": notifications,
        "reviews": reviews,
        "rewards_redeemed": redemptions,
        "card_preferences": prefs,
        "push_subscriptions_count": push_count,
        "rights_notice": (
            "Conformément au RGPD, vous pouvez demander la rectification ou "
            "la suppression de vos données à tout moment depuis votre carte "
            "(section Confidentialité) ou auprès du commerçant."
        ),
    }


class ForgetMeRequest(BaseModel):
    confirm: bool = False


@app.post("/api/card/{barcode_id}/forget-me")
def forget_me(barcode_id: str, req: ForgetMeRequest, request: Request = None):
    """RGPD Art. 17 (droit à l'effacement).

    Anonymizes all personal data while keeping the aggregate business
    stats (visit counts, amounts) that the merchant may retain under
    legitimate interest — the visit rows carry no personal data once the
    customer document is anonymized.

    Irreversible. Requires confirm=true.
    """
    if not req.confirm:
        raise HTTPException(status_code=422, detail={
            "code": "confirmation_required",
            "message": "Confirmation requise pour supprimer vos données.",
        })
    cust, who = _card_customer(barcode_id, request, with_actor=True, owner_only=True)
    cid, tid = cust["id"], cust["tenant_id"]
    now = datetime.now(timezone.utc)

    # 1) Anonymize the customer document — PII wiped, aggregates kept.
    db.customers.update_one({"id": cid}, {
        "$set": {
            "name": "Client supprimé",
            "email": "",
            "phone": "",
            "postal_code": "",
            "birthday": "",
            "gdpr_erased_at": now,
            "deleted_at": now,          # frees a plan-cap slot too
            "pass_issued": False,
        },
        "$unset": {
            "latitude": "", "longitude": "",
            "touchpoints_history": "", "first_touch_source": "",
            "last_touch_source": "",
        },
    })
    # 2) Kill every push channel to this person's devices.
    push_deleted = db.push_subscriptions.delete_many({"customer_id": cid}).deleted_count
    # 3) Per-customer notification log = personal data → delete.
    notif_deleted = db.notifications.delete_many({"customer_id": cid}).deleted_count
    # 4) Free-text reviews may identify the author → delete.
    reviews_deleted = db.reviews.delete_many({"customer_id": cid}).deleted_count
    # 5) Card prefs + overrides cleanup.
    db.card_prefs.delete_many({"customer_id": cid})
    db.customer_card_overrides.delete_many({"customer_id": cid})
    # refunds sent by an API keep their figures; the free text a caisse wrote may name the client
    db.visits_cancelled.update_many({"customer_id": cid}, {"$unset": {"cancel_reason": ""}})

    log_audit("gdpr.forget_me", actor=_gdpr_actor(barcode_id, who), actor_type=_gdpr_actor_type(who),
              tenant_id=tid, target=cid, request=request,
              meta={"push_deleted": push_deleted,
                    "notifications_deleted": notif_deleted,
                    "reviews_deleted": reviews_deleted})

    return {
        "status": "erased",
        "message": ("Vos données personnelles ont été supprimées. "
                    "Cette carte n'est plus utilisable."),
    }


# ─────────────────────────────────────────────────────────────────────
# Q7 — Per-customer card overrides ("send an offer over the card")
# Owner can target a filter (tier, min_visits, etc.) and write a temporary
# middle-band overlay on every matching customer's card. When the customer
# opens their wallet PWA the override is merged into the card payload until
# expires_at. The overlay is purely additive — it doesn't touch the
# global card_template and is isolated per-tenant + per-customer.
# ─────────────────────────────────────────────────────────────────────
class CardOverrideFields(BaseModel):
    strip_title:         Optional[str]  = None
    strip_subtitle:      Optional[str]  = None
    strip_color:         Optional[str]  = None
    strip_text_color:    Optional[str]  = None
    strip_type:          Optional[str]  = None     # 'color' | 'image'
    hero_image_url:      Optional[str]  = None
    show_offer_box:      Optional[bool] = None
    offer_box_text:      Optional[str]  = None
    offer_box_subtext:   Optional[str]  = None
    offer_box_color:     Optional[str]  = None
    offer_box_ink_color: Optional[str]  = None


class PushCardOverrideRequest(BaseModel):
    # Same filter shape as a campaign — keeps the targeting language consistent.
    filters: Dict[str, Any] = {}
    override: CardOverrideFields
    expires_in_days: Optional[int] = 14        # default: overlay lasts 2 weeks
    send_push: Optional[bool]     = True       # also fire a web-push notification
    push_title: Optional[str]     = None
    push_body:  Optional[str]     = None


@app.post("/api/owner/card-overrides/push")
def push_card_override(
    req: PushCardOverrideRequest,
    request: Request = None,
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Write a middle-band overlay onto every customer matching `filters`.

    Returns how many customers got the overlay and how many push pings fired.
    The overlay merges into _serialize_card_payload at read time, so the
    wallet PWA's next fetch (the page polls on focus) shows the new banner.
    """
    tenant_id = token_data.tenant_id
    f = req.filters or {}

    # Build the same filter query as /api/owner/campaigns/{id}/send.
    query: Dict[str, Any] = {"tenant_id": tenant_id}
    if f.get("tier"):              query["tier"] = f["tier"]
    if f.get("min_visits"):        query["visits"] = {"$gte": int(f["min_visits"])}
    if f.get("min_points"):        query["points"] = {"$gte": int(f["min_points"])}
    if f.get("postal_code"):       query["postal_code"] = f["postal_code"]
    if f.get("city"):              query["city"] = f["city"]
    if f.get("min_amount_paid"):   query["total_amount_paid"] = {"$gte": float(f["min_amount_paid"])}
    # Inactivity slice (same shape as the customers endpoint)
    now_utc = datetime.now(timezone.utc)
    if f.get("inactive_days_min"):
        upper = now_utc - timedelta(days=int(f["inactive_days_min"]))
        lv: Dict[str, Any] = {"$lte": upper}
        if f.get("inactive_days_max"):
            lv["$gte"] = now_utc - timedelta(days=int(f["inactive_days_max"]))
        query["last_visit_date"] = lv

    # the members of the establishment chosen in the menu (multi-store PR5)
    from features import store_scope as _S
    _home = _S.home_customer_ids(_S.sending_scope(token_data, request))
    if _home is not None:
        query["id"] = {"$in": list(_home)}
    targets = list(db.customers.find({"$and": [query, _CS_NOT_PAUSED]}, {
        "id": 1, "name": 1, "first_name": 1, "tenant_id": 1,
        "phone": 1, "tier": 1, "points": 1, "visits": 1,
    }))
    if not targets:
        return {"status": "ok", "overlaid": 0, "pushed": 0, "skipped": 0}

    expires_at = None
    if req.expires_in_days and req.expires_in_days > 0:
        expires_at = now_utc + timedelta(days=int(req.expires_in_days))

    # Strip None values so we don't overwrite global template with empties.
    override_payload = {k: v for k, v in req.override.model_dump().items() if v is not None}

    overlaid = 0
    for cust in targets:
        db.customer_card_overrides.update_one(
            {"customer_id": cust["id"], "tenant_id": tenant_id},
            {
                "$set": {
                    "customer_id": cust["id"],
                    "tenant_id":   tenant_id,
                    "is_active":   True,
                    "created_at":  now_utc,
                    "expires_at":  expires_at,
                    **override_payload,
                }
            },
            upsert=True,
        )
        overlaid += 1

    pushed = 0
    skipped = 0
    if req.send_push:
        push_title = req.push_title or (override_payload.get("strip_title") or "Une offre vous attend")
        push_body  = req.push_body  or (override_payload.get("offer_box_text") or override_payload.get("strip_subtitle") or "Ouvrez votre carte fidélité pour la découvrir.")
        for cust in targets:
            # Was calling _send_web_push_to_customer(), which is defined
            # nowhere in this codebase — every call fell into `except
            # NameError` and reported pushed: 0 with no error at all.
            try:
                if dispatch_to_customer(tenant_id, cust, push_title, push_body,
                                        kind="card_override")["sent"]:
                    pushed += 1
                else:
                    skipped += 1
            except Exception as _e:
                print(f"card override push failed for {cust.get('id')}: {_e}")
                skipped += 1

    # The overlay changed the banner and the OFFRE field of these customers'
    # cards. Wallet only learns about it when we say so — and because the
    # offer field carries a changeMessage, iOS raises a lock-screen alert.
    wallet = {"devices": 0, "sent": 0}
    try:
        from features.wallet_passes import notify_tenant          # noqa: WPS433
        wallet = notify_tenant(tenant_id, [c["id"] for c in targets])
    except Exception as _e:
        print(f"wallet notify (override) failed: {_e}")

    return {
        "status": "ok",
        "overlaid": overlaid,
        "pushed": pushed,
        "skipped": skipped,
        "wallet_passes_updated": wallet.get("sent", 0),
        "wallet_devices": wallet.get("devices", 0),
        "expires_at": expires_at.isoformat() if expires_at else None,
    }


@app.delete("/api/owner/card-overrides/customer/{customer_id}")
def clear_card_override(
    customer_id: str,
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Clear an active overlay for one customer (e.g. they unsubscribed, or
    the owner wants the global template back on this customer's card)."""
    res = db.customer_card_overrides.update_one(
        {"customer_id": customer_id, "tenant_id": token_data.tenant_id},
        {"$set": {"is_active": False}},
    )
    refresh_wallet_pass(customer_id)      # put the normal card back in Wallet
    return {"status": "ok", "cleared": res.modified_count}


@app.delete("/api/owner/card-overrides/all")
def clear_all_card_overrides(
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Wipe every active overlay for this tenant. Useful "kill switch"."""
    res = db.customer_card_overrides.update_many(
        {"tenant_id": token_data.tenant_id, "is_active": True},
        {"$set": {"is_active": False}},
    )
    try:
        from features.wallet_passes import notify_tenant          # noqa: WPS433
        notify_tenant(token_data.tenant_id)
    except Exception as _e:
        print(f"wallet notify (clear) failed: {_e}")
    return {"status": "ok", "cleared": res.modified_count}


@app.get("/api/owner/card-overrides/active-count")
def count_active_card_overrides(
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """How many customers currently have an active overlay on their card?
    Powers the small badge in the Campaigns UI."""
    now_utc = datetime.now(timezone.utc)
    n = db.customer_card_overrides.count_documents({
        "tenant_id": token_data.tenant_id,
        "is_active": True,
        "$or": [
            {"expires_at": None},
            {"expires_at": {"$gt": now_utc}},
        ],
    })
    return {"active_count": n}


# ========================
# NEW OWNER ENDPOINTS (TRACKING & MAP)
# ========================

@app.post("/api/owner/customers/map")
def get_customers_map(
    token_data: TokenData = Depends(require_role(["business_owner"])),
    branch_id: Optional[str] = Query(None),
):
    """Get customers with approximated lat/lng + department for France-wide map display.

    Honors optional `branch_id` so the map reflects only that branch's customers.
    Calls the branch backfill once so filtering to a branch returns real rows
    even when customers were created without one (seed data, old signups).
    """
    # Backfill branch assignments on the first call — idempotent.
    _ensure_branch_assignments(token_data.tenant_id)

    q = _branch_customer_filter(token_data.tenant_id, branch_id)
    customers = list(db.customers.find(q))
    result = []

    for cust in customers:
        postal_code = cust.get("postal_code", "75001")

        # Prefer real GPS if captured, else resolve from postal code
        real_lat = cust.get("latitude")
        real_lng = cust.get("longitude")
        if real_lat is not None and real_lng is not None:
            lat, lng = real_lat, real_lng
        else:
            base_lat, base_lng = get_postal_coords(postal_code)
            hash_val = int(hashlib.md5(cust["id"].encode()).hexdigest(), 16)
            jitter_lat = ((hash_val % 200) - 100) / 5000   # ±0.02° ≈ ±2km
            jitter_lng = (((hash_val // 200) % 200) - 100) / 5000
            lat = base_lat + jitter_lat
            lng = base_lng + jitter_lng

        dept_code, dept_name = get_department_info(postal_code)

        result.append({
            "id": cust["id"],
            "name": cust.get("name", ""),
            "email": cust.get("email", ""),
            "phone": cust.get("phone", ""),
            "postal_code": postal_code,
            "address": cust.get("address", ""),
            "city": cust.get("city", ""),
            "lat": lat,
            "lng": lng,
            "department_code": dept_code,
            "department_name": dept_name,
            "tier": cust.get("tier", "bronze"),
            "points": cust.get("points", 0),
            "total_visits": cust.get("visits", 0),
            "total_amount_paid": cust.get("total_amount_paid", 0),
            "acquisition_source": cust.get("acquisition_source"),
            "has_real_gps": real_lat is not None and real_lng is not None,
            "pass_issued": bool(cust.get("pass_issued", False)),
            "birthday": cust.get("birthday"),
            "created_at": cust.get("created_at"),
            "last_visit_date": cust.get("last_visit_date"),
            "branch_id": cust.get("branch_id"),
            "notes": cust.get("notes", ""),
        })

    return result

@app.post("/api/owner/campaigns/send-to-group")
def send_campaign_to_group(
    req: Dict[str, Any],
    request: Request = None,
    token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager"], partial_ok=True))
):
    """Create and send campaign to specific group of customers.
    Accepts either explicit customer_ids or a segment descriptor (resolved server-side).
    Segment shapes:
      {type: 'tier', value: 'gold'}
      {type: 'inactive_days', value: 30}
      {type: 'recovered', window_days: 30, inactive_days: 30}
      {type: 'top_paying_n', n: 20}
      {type: 'least_paying_n', n: 20}
      {type: 'max_visits_n', n: 20}
      {type: 'least_visits_n', n: 20}
      {type: 'birthday_month', value: 'MM'}
      {type: 'acquisition', value: 'instagram'}
      {type: 'postal_code', value: '37000'}
      {type: 'department_code', value: '37'}
      {type: 'all'}
    """
    tid = token_data.tenant_id
    from features.campaigns_page import _trade_rules     # loi Évin, no CBD health claim
    _trade_rules(tid, req.get("name"), req.get("content"), req.get("message"), req.get("title"))
    tenant = db.tenants.find_one({"id": tid}) or {}
    customer_ids = req.get("customer_ids") or []
    segment = req.get("segment") or None
    now = datetime.now(timezone.utc)

    # Resolve segment → customer list (if no explicit customer_ids given).
    if not customer_ids and segment:
        stype = (segment.get("type") or "").lower()
        q = {"tenant_id": tid}
        cursor = None
        if stype == "tier" and segment.get("value"):
            q["tier"] = segment["value"]
        elif stype == "inactive_days":
            days = int(segment.get("value") or 30)
            q["last_visit_date"] = {"$lt": now - timedelta(days=days)}
        elif stype == "recovered":
            inactive = int(segment.get("inactive_days") or 30)
            window = int(segment.get("window_days") or 30)
            q["last_visit_date"] = {"$gte": now - timedelta(days=window)}
            candidates = list(db.customers.find(q))
            filtered = []
            for c in candidates:
                last = c.get("last_visit_date")
                if not last:
                    continue
                # Need a >= inactive-day gap before the recent visit.
                visits_before_recent = list(db.visits.find({
                    "tenant_id": tid, "customer_id": c["id"],
                    "visit_time": {"$lt": last},
                }).sort("visit_time", -1).limit(1))
                if not visits_before_recent:
                    filtered.append(c)
                else:
                    gap = (last - visits_before_recent[0]["visit_time"]).days
                    if gap >= inactive:
                        filtered.append(c)
            customer_ids = [c["id"] for c in filtered]
        elif stype == "top_paying_n":
            n = int(segment.get("n") or 20)
            cursor = db.customers.find({"tenant_id": tid}).sort("total_amount_paid", -1).limit(n)
        elif stype == "least_paying_n":
            n = int(segment.get("n") or 20)
            cursor = db.customers.find({"tenant_id": tid, "total_amount_paid": {"$gt": 0}}).sort("total_amount_paid", 1).limit(n)
        elif stype == "max_visits_n":
            n = int(segment.get("n") or 20)
            cursor = db.customers.find({"tenant_id": tid}).sort("visits", -1).limit(n)
        elif stype == "least_visits_n":
            n = int(segment.get("n") or 20)
            cursor = db.customers.find({"tenant_id": tid, "visits": {"$gt": 0}}).sort("visits", 1).limit(n)
        elif stype == "birthday_month" and segment.get("value"):
            mm = str(segment["value"]).zfill(2)
            cursor = db.customers.find({"tenant_id": tid, "birthday": {"$regex": f"^{mm}"}})
        elif stype == "acquisition" and segment.get("value"):
            q["acquisition_source"] = segment["value"]
        elif stype == "postal_code" and segment.get("value"):
            q["postal_code"] = segment["value"]
        elif stype == "department_code" and segment.get("value"):
            dept = str(segment["value"])
            cursor = db.customers.find({"tenant_id": tid, "postal_code": {"$regex": f"^{dept}"}})
        elif stype == "all":
            cursor = db.customers.find({"tenant_id": tid})
        elif stype == "one_visit_only":
            cursor = db.customers.find({"tenant_id": tid, "visits": {"$lte": 1}})

        if not customer_ids:
            if cursor is None:
                cursor = db.customers.find(q)
            customer_ids = [c["id"] for c in cursor]

    if not customer_ids:
        raise HTTPException(status_code=400, detail="No recipients: provide customer_ids or a non-empty segment.")

    name = req.get("name") or "Campagne ciblée"
    content = req.get("content") or ""
    image_url = req.get("image_url") or None
    sender_name = (tenant.get("campaign_sender_name") or tenant.get("name") or "FidClic")

    # Only the clients of the establishments the sender may see: an
    # administrateur or a manager never writes to another shop's clients.
    from features import store_scope as _S
    # each establishment writes to its own members only (multi-store PR5)
    _scope = _S.sending_scope(token_data, request)
    _mine = _S.home_customer_ids(_scope)
    if _mine is not None:
        customer_ids = [c for c in customer_ids if c in _mine]
        if not customer_ids:
            raise HTTPException(status_code=400, detail="Aucun de ces clients n'appartient à vos établissements.")
    # « Déjà contactés »: the clients the owner chose not to message again
    # (features/resend_guard.py).
    _drop = set(req.get("exclude_ids") or [])
    if _drop:
        customer_ids = [c for c in customer_ids if c not in _drop]
        if not customer_ids:
            raise HTTPException(status_code=400, detail="Aucun client à contacter : tous ont été retirés de l'envoi.")

    # Dispatch per-customer with template rendering.
    delivered = 0
    targeted_customers = list(db.customers.find({"id": {"$in": customer_ids}, "tenant_id": tid, **_CS_NOT_PAUSED}))
    # groupe témoin (user, 2026-10-25: Clients › « Contacter (N) » too): 15 %
    # at random get nothing, to measure what the message really brought in
    _camp_id = str(uuid.uuid4())
    from features import temoin as _T
    targeted_customers, _held = _T.split(tid, targeted_customers, _camp_id)

    raw_source = (req.get("source") or "").strip().lower() or None
    ALLOWED = {"push", "email", "other"}
    src = raw_source if raw_source in ALLOWED else None

    campaign = Campaign(
        id=_camp_id,
        tenant_id=tid,
        name=name,
        content=content,
        status="sent",
        filters={"segment": segment or {"type": "custom"}},
        sent_at=now,
        targeted_count=len(targeted_customers),
        delivered_count=0,
        recipient_ids=[c["id"] for c in targeted_customers],
        image_url=image_url,
        source=src,
    )
    _doc = campaign.model_dump()
    # Which establishments this campaign was sent for (None = the whole shop).
    _doc["store_ids"] = _scope.ids
    _doc["sent_by"] = token_data.email
    _doc["sent_by_admin"] = getattr(token_data, "view_by", None)   # « Accéder au compte »
    _doc["holdout_ids"] = [c["id"] for c in _held]
    # saved first, its delivery « pending »: a send cut half-way is finished by
    # the tick (features/campaigns_page.resume_due); the card row and the push
    # go together, a hundred clients at a time, in one batch (audit 2026-10-26)
    _doc["channels"] = {"push": True, "wallet": False}
    _doc["delivery"] = {"done": False, "at": now}
    db.campaigns.insert_one(dict(_doc))
    from features import campaigns_page as _CPG
    _res = _CPG._deliver(tid, _doc, targeted_customers)
    delivered = _res["delivered"]
    _CPG.finish(_camp_id, _res, now)          # cut by the time limit: « pending », the tick finishes it
    _CPG._habit_snapshot(tid, _doc)          # nobody held: the habit, frozen at the send (PR B)
    campaign.delivered_count = delivered

    return {**campaign.model_dump(), "temoin": len(_held)}


# ════════════════════════════════════════════════════════════════════
# Item 23 — AI campaign analyzer. POST /api/owner/campaigns/{id}/ai-analyze
# Sends campaign body + audience descriptors + result rows to a free LLM
# (Gemini Flash by default) and returns 3 plain-English bullets.
# ════════════════════════════════════════════════════════════════════

def _audience_descriptor(t_id: str, recipient_ids: list) -> Dict[str, Any]:
    """One-shot audience profile: tier mix, age band, top day-of-week, weekend share."""
    if not recipient_ids:
        return {"size": 0, "summary": "no recipients on this campaign"}
    custs = list(db.customers.find(
        {"tenant_id": t_id, "id": {"$in": recipient_ids}},
        {"_id": 0, "tier": 1, "visits": 1, "total_amount_paid": 1, "last_visit_date": 1}
    ))
    if not custs:
        return {"size": 0, "summary": "recipients not found"}
    n = len(custs)
    tier_counts: Dict[str, int] = {}
    for c in custs:
        t = (c.get("tier") or "bronze").lower()
        tier_counts[t] = tier_counts.get(t, 0) + 1
    dominant_tier = max(tier_counts.items(), key=lambda x: x[1])[0] if tier_counts else "bronze"
    avg_visits = round(sum(c.get("visits", 0) for c in custs) / max(n, 1), 1)
    avg_paid = round(sum(c.get("total_amount_paid", 0) for c in custs) / max(n, 1), 2)
    return {
        "size": n,
        "dominant_tier": dominant_tier,
        "tier_mix": tier_counts,
        "avg_visits_per_customer": avg_visits,
        "avg_lifetime_spend": avg_paid,
        "summary": (
            f"{n} customers, mostly {dominant_tier} tier, "
            f"average {avg_visits} visits and €{avg_paid:.2f} lifetime spend"
        ),
    }


def _heuristic_campaign_recap(campaign: Dict[str, Any], audience: Dict[str, Any], perf: Dict[str, Any]) -> list:
    """Local fallback when no LLM key is set. Generates 3 sane bullets so the
    endpoint always returns something useful."""
    bullets = []
    sent_hour = None
    if campaign.get("sent_at"):
        try:
            sent_hour = _paris_time(campaign["sent_at"]).hour
        except Exception:
            pass

    # Bullet 1 — open rate / lift
    op = perf.get("lift_pct")
    if op is None:
        bullets.append("Net-new traffic — these recipients had no prior visits in the previous 15 days, so every attributed visit is incremental.")
    elif op >= 30:
        bullets.append(f"Strong lift of {op}% over the 15-day baseline. The combination of audience and timing worked.")
    elif op >= 0:
        bullets.append(f"Modest lift of {op}%. Some impact, but the campaign isn't yet outpacing baseline traffic.")
    else:
        bullets.append(f"Negative lift ({op}%). These recipients visited LESS in the post-send window than they did before — try a different angle.")

    # Bullet 2 — audience fit
    dom = audience.get("dominant_tier", "bronze")
    if dom in ("gold", "vip"):
        bullets.append("Audience skews toward your top tiers — these customers respond to exclusivity, not discounts. Keep messaging premium.")
    elif dom == "silver":
        bullets.append("Silver-heavy audience — they're already engaged. A small push (free item, double points) usually moves them up to Gold.")
    else:
        bullets.append("Bronze-heavy audience — these are early-stage customers. Welcome-style offers and 'get to your first reward' nudges convert best.")

    # Bullet 3 — timing
    if sent_hour is not None:
        if sent_hour < 11:
            bullets.append("Sent before 11am — fine for breakfast spots, weak for cafés / restaurants whose customers decide where to go closer to noon.")
        elif sent_hour >= 18:
            bullets.append("Evening send — good visibility but most customers can't act until tomorrow. Test sending at 11am for same-day impact.")
        else:
            bullets.append("Mid-day send is solid for hospitality. If lift is low, the message itself (offer + clarity) is the next thing to test.")
    else:
        bullets.append("No send time recorded. Consistently sending at the same hour (e.g. 11am Friday) lets you measure whether timing or content drives results.")
    return bullets


def _parse_bullets(text: str) -> list:
    """Strip bullet prefixes / numbering and return up to 3 lines."""
    if not text:
        return []
    lines = [
        re.sub(r"^[\s\-\*•]+|^\d+[\.\)]\s*", "", ln).strip()
        for ln in text.splitlines() if ln.strip()
    ]
    return [ln for ln in lines if len(ln) > 12][:3]


def _call_anthropic(prompt: str) -> Optional[list]:
    """Anthropic Messages API.

    NOT OpenAI-compatible, so this cannot reuse the payload shape the other
    three providers share: the auth header is `x-api-key` (not a bearer), an
    `anthropic-version` header is mandatory, and the reply arrives as a
    content-block list rather than `choices[0].message.content`.
    """
    if not ANTHROPIC_API_KEY:
        return None
    try:
        import requests as _rq
        r = _recap_post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": ANTHROPIC_VERSION,
                "content-type": "application/json",
            },
            json={
                "model": _route("campaign_recap"),
                "max_tokens": 1400,                 # no temperature: Claude 4.7+ refuses it
                **_llm_extras(_route("campaign_recap")),
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=30,
        )
        if r.status_code >= 400:
            # Surface the real reason. The two you will actually hit are a
            # revoked key (401) and an exhausted balance (400, "credit balance
            # is too low") — both of which otherwise look identical to "the
            # model had nothing to say" once we return None.
            print(f"_call_anthropic HTTP {r.status_code}: {(r.text or '')[:200]}")
            return None
        blocks = r.json().get("content") or []
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        bullets = _parse_bullets(text)
        return bullets if bullets else None
    except Exception as e:
        print(f"_call_anthropic error: {e}")
        return None


def _call_nvidia(prompt: str) -> Optional[list]:
    """NVIDIA NIM — OpenAI-compatible hosted models at integrate.api.nvidia.com.

    Free tier ships ~1000 credits/month per developer key. Catalog includes
    Llama 3.1/3.3, Mixtral, DeepSeek-R1, Nemotron, Qwen, plus vision models.
    The API surface is the standard OpenAI chat completions schema, so we
    reuse the same payload shape as Groq/OpenRouter — only the URL and
    bearer token differ.
    """
    if not NVIDIA_API_KEY:
        return None
    try:
        import requests as _rq
        r = _recap_post(
            "https://integrate.api.nvidia.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {NVIDIA_API_KEY}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json={
                "model": NVIDIA_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
                "max_tokens": 400,
                # NVIDIA's NIM endpoint accepts top_p but doesn't require it;
                # we leave it at the model default. `stream: false` keeps the
                # response synchronous so we can parse it in one shot.
                "stream": False,
            },
            timeout=20,
        )
        r.raise_for_status()
        text = r.json().get("choices", [{}])[0].get("message", {}).get("content", "")
        bullets = _parse_bullets(text)
        return bullets if bullets else None
    except Exception as e:
        print(f"_call_nvidia error: {e}")
        return None


def _call_groq(prompt: str) -> Optional[list]:
    """Groq free tier — extremely fast Llama inference, OpenAI-compatible API."""
    if not GROQ_API_KEY:
        return None
    try:
        import requests as _rq
        r = _recap_post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
            json={
                "model": GROQ_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
                "max_tokens": 400,
            },
            timeout=15,
        )
        r.raise_for_status()
        text = r.json().get("choices", [{}])[0].get("message", {}).get("content", "")
        bullets = _parse_bullets(text)
        return bullets if bullets else None
    except Exception as e:
        print(f"_call_groq error: {e}")
        return None


def _call_openrouter(prompt: str) -> Optional[list]:
    """OpenRouter — gives access to many free models with one key."""
    if not OPENROUTER_API_KEY:
        return None
    try:
        import requests as _rq
        r = _recap_post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://app.fidclic.com",
                "X-Title": "FidClic",
            },
            json={
                "model": OPENROUTER_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
                "max_tokens": 400,
            },
            timeout=20,
        )
        r.raise_for_status()
        text = r.json().get("choices", [{}])[0].get("message", {}).get("content", "")
        bullets = _parse_bullets(text)
        return bullets if bullets else None
    except Exception as e:
        print(f"_call_openrouter error: {e}")
        return None


def _call_gemini(prompt: str) -> Optional[list]:
    """Google Gemini free tier."""
    if not GEMINI_API_KEY:
        return None
    try:
        import requests as _rq
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
        r = _recap_post(
            url,
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.3, "maxOutputTokens": 400},
            },
            timeout=15,
        )
        r.raise_for_status()
        text = (r.json().get("candidates") or [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")
        bullets = _parse_bullets(text)
        return bullets if bullets else None
    except Exception as e:
        print(f"_call_gemini error: {e}")
        return None


def _call_llm(prompt: str) -> tuple:
    """Try every configured provider in order. Returns (bullets, provider_label).

    Order is INTENTIONAL: NVIDIA first because the user is on NVIDIA's free
    tier as primary. Groq is the speed-fallback (lowest latency in the
    industry). OpenRouter is the breadth-fallback (many free models). Gemini
    is the volume-fallback (1500 req/day is the most generous free tier).
    Each provider is tried only if the previous one had no key, returned
    nothing, or errored. Skipped providers (no key) cost nothing.
    """
    for fn, label in (
        (_call_anthropic, f"anthropic/{_route('campaign_recap')}"),
        (_call_nvidia, f"nvidia/{NVIDIA_MODEL}"),
        (_call_groq, f"groq/{GROQ_MODEL}"),
        (_call_openrouter, f"openrouter/{OPENROUTER_MODEL}"),
        (_call_gemini, f"gemini/{GEMINI_MODEL}"),
    ):
        bullets = fn(prompt)
        if bullets:
            return bullets, label
    return None, None


@app.post("/api/owner/campaigns/{campaign_id}/ai-analyze")
def ai_analyze_campaign(
    campaign_id: str,
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Item 23 — return 3 plain-English bullets explaining why a campaign
    performed how it did. Uses Gemini free tier when GEMINI_API_KEY is set,
    otherwise falls back to a deterministic heuristic so the endpoint always
    works for testing."""
    t_id = token_data.tenant_id
    c = db.campaigns.find_one({"id": campaign_id, "tenant_id": t_id})
    if not c:
        raise HTTPException(status_code=404, detail="Campaign not found")
    c.pop("_id", None)

    perf = _campaign_performance_rollup(t_id, c)
    audience = _audience_descriptor(t_id, c.get("recipient_ids") or [])

    prompt = (
        "You are a marketing analyst for a small French hospitality loyalty programme. "
        "Read the campaign details and explain in 3 short bullets WHY it landed or missed, "
        "and what to try next time. Be concrete, not generic. Reply with ONLY 3 bullet lines, "
        "each starting with '- '. No preamble, no closing.\n\n"
        f"Campaign name: {c.get('name','(no name)')}\n"
        f"Body: {c.get('content') or '(empty)'}\n"
        f"Sent at: {c.get('sent_at')}\n"
        f"Channel: {c.get('source','push')}\n"
        f"Audience: {audience.get('summary')}\n"
        f"Result: {perf['attributed_visits']} attributed visits, "
        f"{perf['baseline_visits']} baseline visits, "
        f"lift {perf['lift_pct']}% , revenue €{perf['revenue_attributed']}.\n"
    )
    try:                                          # « Ce que FidClic IA retient » (2026-10-30)
        from features import copilot_memory as _CM
        said = _CM.memory_block(t_id, getattr(token_data, "email", None))
        if said:
            prompt += "\nWhat the shop owner told FidClic IA (respect it):\n" + said + "\n"
    except Exception as exc:
        print(f"ai-analyze: memory unavailable ({exc})")

    bullets, provider_label = _call_llm(prompt)
    used_ai = bool(bullets)
    if not bullets:
        bullets = _heuristic_campaign_recap(c, audience, perf)

    return {
        "campaign_id": campaign_id,
        "bullets": bullets[:3],
        "performance": perf,
        "audience": audience,
        "used_ai": used_ai,
        "model": provider_label or "heuristic",
    }


@app.get("/api/owner/campaigns/{campaign_id}/tracking")
def get_campaign_tracking(
    campaign_id: str,
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Get detailed campaign tracking metrics"""
    campaign = db.campaigns.find_one({"id": campaign_id, "tenant_id": token_data.tenant_id})
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    campaign.pop("_id", None)

    # ---------- Single source of truth: the per-recipient walk ----------
    # Aggregates (opens_unique, visits_from_campaign) are derived FROM the
    # per-recipient state every time we read this endpoint, so the stat tiles
    # and the recipients list can never drift apart.
    #
    # • opened  → True iff (campaign_id, customer_id) row exists in
    #             db.campaign_opens (written by the tracking-pixel endpoint)
    # • visited → True iff customer_id is in attributed_visit_customer_ids
    #             (the scan_visit endpoint $addToSet's into this list when a
    #             recipient scans within 7 days of sent_at), with a fallback
    #             check on customer.last_visit_date for legacy/seeded data.

    recipient_ids = campaign.get("recipient_ids", []) or []
    sent_at = campaign.get("sent_at")
    visit_cutoff = sent_at + timedelta(days=15) if isinstance(sent_at, datetime) else None
    attributed_ids = set(campaign.get("attributed_visit_customer_ids", []) or [])

    # One query for all opens — much cheaper than find_one per recipient.
    opened_ids = {
        doc["customer_id"]
        for doc in db.campaign_opens.find(
            {"campaign_id": campaign_id},
            {"customer_id": 1, "_id": 0}
        )
        if doc.get("customer_id")
    }

    recipients = []
    opens_count = 0
    visits_count = 0
    # the list names everyone the campaign targeted — its groupe témoin mixed
    # in, sorted by name, never marked (user, 2026-10-26: crossing the names
    # with the client list must not reveal who was held back); the rates
    # count those who got it
    sent_set = set(recipient_ids)
    _everyone = list(recipient_ids) + list(campaign.get("holdout_ids") or [])
    _people = {c["id"]: c for c in db.customers.find({"id": {"$in": _everyone}, "tenant_id": token_data.tenant_id},
                                                     {"_id": 0, "id": 1, "name": 1, "email": 1, "phone": 1,
                                                      "tier": 1, "last_visit_date": 1})}
    for cid in _everyone:
        customer = _people.get(cid)
        if not customer:
            continue
        opened = cid in opened_ids
        visited = cid in attributed_ids
        if not visited and sent_at and visit_cutoff:
            lv = customer.get("last_visit_date")
            if isinstance(lv, datetime) and sent_at <= lv <= visit_cutoff:
                visited = True
        if opened and cid in sent_set:
            opens_count += 1
        if visited and cid in sent_set:
            visits_count += 1
        recipients.append({
            "customer_id": cid,
            "customer_name": customer.get("name", "") or "Unknown",
            "name": customer.get("name", "") or "Unknown",  # keep legacy key for older clients
            "email": customer.get("email", ""),
            "phone": customer.get("phone", ""),
            "tier": customer.get("tier", "bronze"),
            "last_visit_date": customer.get("last_visit_date"),
            "opened": opened,
            "visited": visited,
            "visited_after": visited,  # legacy alias
        })

    from features.campaigns_page import _fold
    recipients.sort(key=lambda r: (_fold(r["customer_name"]), r["customer_id"]))
    # Use delivered_count when available; otherwise fall back to recipients we
    # actually resolved (handles seed data where delivered may be unset).
    delivered = campaign.get("delivered_count", 0) or len([r for r in recipients if r["customer_id"] in sent_set])
    targeted = campaign.get("targeted_count", 0) or len(recipient_ids)
    denom = delivered if delivered > 0 else (len(recipients) or 1)

    open_rate_pct = round((opens_count / denom * 100), 1) if denom > 0 else 0.0
    visits_rate_pct = round((visits_count / denom * 100), 1) if denom > 0 else 0.0

    return {
        "campaign_id": campaign_id,
        "name": campaign.get("name", ""),
        "sent_at": campaign.get("sent_at"),
        "targeted_count": targeted,
        "delivered_count": delivered,
        # Derived from the recipients walk — guaranteed to match the list below.
        "opens_unique": opens_count,
        "open_rate_pct": open_rate_pct,
        "visits_from_campaign": visits_count,
        "visits_rate_pct": visits_rate_pct,
        # Explicit "after-send" totals for the UI (number + percentage).
        "visits_after_count": visits_count,
        "visits_after_pct": visits_rate_pct,
        "opens_after_count": opens_count,
        "opens_after_pct": open_rate_pct,
        "recipients": recipients
    }

@app.get("/api/campaigns/{campaign_id}/pixel/{customer_id}.png")
@app.get("/api/owner/campaigns/{campaign_id}/track-open/{customer_id}")
def track_campaign_open(
    campaign_id: str,
    customer_id: str,
):
    """Anonymous pixel tracking endpoint - logs the first open per (campaign, customer)
    and always returns a 1x1 PNG so broken images never appear in email clients.

    Intentionally unauthenticated: tracking pixels are loaded by recipient email
    clients / push viewers that have no session cookie.
    """
    # Verify campaign exists (no tenant check - pixel is public by design)
    campaign = db.campaigns.find_one({"id": campaign_id})
    if not campaign:
        # Still return the PNG so broken image icons never show up
        return Response(content=PIXEL_PNG_BYTES, media_type="image/png")

    # Only count the customer if they were an actual recipient
    recipient_ids = campaign.get("recipient_ids", []) or []
    is_recipient = customer_id in recipient_ids

    # Unique-only opens: ignore re-opens entirely. The first time a (campaign,
    # customer) pair shows up we record it and bump the counters; every
    # subsequent fetch of the pixel is silently dropped so the campaign success
    # metric stays a reliable "how many distinct people opened this".
    already_opened = db.campaign_opens.find_one(
        {"campaign_id": campaign_id, "customer_id": customer_id}
    )

    if not already_opened and is_recipient:
        db.campaign_opens.insert_one({
            "campaign_id": campaign_id,
            "customer_id": customer_id,
            "opened_at": datetime.now(timezone.utc),
        })
        # opens and opens_unique now move together — they're the same metric.
        db.campaigns.update_one(
            {"id": campaign_id},
            {"$inc": {"opens": 1, "opens_unique": 1}}
        )

    # Return 1x1 PNG with no-cache headers so each open gets logged
    return Response(
        content=PIXEL_PNG_BYTES,
        media_type="image/png",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )

@app.get("/api/owner/analytics/highest-paying")
def get_highest_paying_customers(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    branch_id: Optional[str] = Query(None),
):
    """Return ALL tenant customers so the dashboard can sort by max/min spent/visits client-side."""
    q = _branch_customer_filter(token_data.tenant_id, branch_id)
    customers = list(
        db.customers.find(q).sort("total_amount_paid", -1)
    )

    result = []
    for c in customers:
        result.append({
            "id": c["id"],
            "name": c.get("name", ""),
            "email": c.get("email", ""),
            "total_amount_paid": c.get("total_amount_paid", 0),
            "total_visits": c.get("visits", 0),
            "tier": c.get("tier", "bronze"),
            "last_visit_date": c.get("last_visit_date")
        })

    return result

@app.get("/api/owner/analytics/cards-filled")
def get_cards_filled_analytics(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    branch_id: Optional[str] = Query(None),
):
    """Cards filled metrics. Uses visit counts in memory (no per-customer DB loop)."""
    t_id = token_data.tenant_id
    card_template = db.card_templates.find_one({"tenant_id": t_id})
    if not card_template:
        reward_threshold = 10
        visits_per_stamp = 1
    else:
        reward_threshold = card_template.get("reward_threshold_stamps", 10)
        visits_per_stamp = card_template.get("visits_per_stamp", 1)
    visits_needed = max(reward_threshold * visits_per_stamp, 1)

    cust_q = _branch_customer_filter(t_id, branch_id)
    visit_q = {"tenant_id": t_id}
    if branch_id:
        visit_q["branch_id"] = branch_id

    customers = list(db.customers.find(
        cust_q, {"visits": 1, "tier": 1}
    ))
    tier_filled = {"bronze": 0, "silver": 0, "gold": 0}
    total_cards_filled = 0
    for c in customers:
        cards = c.get("visits", 0) // visits_needed
        if cards > 0:
            total_cards_filled += cards
            tier = (c.get("tier") or "bronze").lower()
            if tier in tier_filled:
                tier_filled[tier] += cards

    # "This month" / "last month" — answer via aggregation on visits, not per-customer loop.
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month_start = (month_start - timedelta(days=1)).replace(day=1)

    this_month_q = dict(visit_q, visit_time={"$gte": month_start})
    last_month_q = dict(visit_q, visit_time={"$gte": last_month_start, "$lt": month_start})
    visits_this_month = db.visits.count_documents(this_month_q)
    visits_last_month = db.visits.count_documents(last_month_q)
    # Cards filled = floor(visits_in_period / visits_needed)
    cards_filled_this_month = visits_this_month // visits_needed
    cards_filled_last_month = visits_last_month // visits_needed

    return {
        "total_cards_filled": total_cards_filled,
        "cards_filled_this_month": cards_filled_this_month,
        "cards_filled_last_month": cards_filled_last_month,
        "by_tier": tier_filled
    }

@app.get("/api/owner/analytics/recovered")
def get_recovered_customers(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    inactive_days: int = Query(30),
    window_days: int = Query(30),
    branch_id: Optional[str] = Query(None),
):
    """Customers who were inactive > inactive_days ago but came back within window_days.

    Semantics: `last_visit_date` already reflects the MOST RECENT visit. So a
    customer is 'recovered' if (now - last_visit_date) <= window_days (they came
    back recently) AND before that visit they had been dormant for >= inactive_days
    — i.e., the GAP between their recent visit and their previous visit was at
    least `inactive_days`. We compute this gap per customer using ONE aggregation.
    """
    t_id = token_data.tenant_id
    now = datetime.now(timezone.utc)
    inactive_threshold_seconds = inactive_days * 86400
    window_start = now - timedelta(days=window_days)

    cust_q = _branch_customer_filter(t_id, branch_id)
    visit_q = {"tenant_id": t_id}
    if branch_id:
        visit_q["branch_id"] = branch_id

    customers = list(db.customers.find(cust_q))
    total_customers = len(customers)

    # Get every visit sorted per customer — one aggregation call
    visit_history = {}
    for row in db.visits.aggregate([
        {"$match": visit_q},
        {"$sort": {"visit_time": 1}},
        {"$group": {
            "_id": "$customer_id",
            "dates": {"$push": "$visit_time"}
        }}
    ]):
        visit_history[row["_id"]] = row["dates"] or []

    recovered = []
    for c in customers:
        cid = c.get("id")
        dates = visit_history.get(cid, [])
        if len(dates) < 2:
            continue
        last = dates[-1]
        prev = dates[-2]
        if not last or not prev:
            continue
        # They visited within window AND had a big gap before that return.
        if last >= window_start and (last - prev).total_seconds() >= inactive_threshold_seconds:
            recovered.append({
                "id": cid,
                "name": c.get("name", ""),
                "email": c.get("email", ""),
                "last_inactive_date": prev,
                "returned_date": last,
                "tier": c.get("tier", "bronze"),
                "total_visits": c.get("visits", 0),
                "total_amount_paid": c.get("total_amount_paid", 0),
            })

    recovery_pct = (len(recovered) / total_customers * 100) if total_customers else 0

    return {
        "count": len(recovered),
        "percentage": round(recovery_pct, 1),
        "customers": recovered,
        "recovered_this_period": len(recovered),
        "inactive_days": inactive_days,
        "window_days": window_days,
    }

@app.get("/api/owner/analytics/acquisition-sources")
def get_acquisition_sources(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    days: int = Query(0),                         # 0 == lifetime / all-time
    branch_id: Optional[str] = Query(None),
):
    """Customer acquisition breakdown per channel.

    By default this is a lifetime KPI — "exactly how many customers did we
    get till date from Instagram / Facebook / TikTok / QR-in-store" — because
    that's what the owner uses to decide where to invest their next campaign
    budget. Pass `days` > 0 to scope to a window (the dashboard uses 30 for
    its trend snapshot).
    """
    q = _branch_customer_filter(token_data.tenant_id, branch_id)
    if days and days > 0:
        period_start = datetime.now(timezone.utc) - timedelta(days=days)
        q["created_at"] = {"$gte": period_start}
    customers = list(db.customers.find(q))

    # Five real channels customers actually arrive through.
    ALLOWED_SOURCES = ("qr_store", "instagram", "facebook", "tiktok", "website")
    LABELS = {
        "qr_store": "QR in-store",
        "instagram": "Instagram",
        "facebook": "Facebook",
        "tiktok": "TikTok",
        "website": "Website",
    }
    sources_count = {s: 0 for s in ALLOWED_SOURCES}
    for cust in customers:
        source = cust.get("acquisition_source")
        if source in sources_count:
            sources_count[source] += 1

    total = sum(sources_count.values())
    # Stable order: by count desc, then by name asc for ties — so the top
    # channel is always first regardless of how the dict was built.
    sources = sorted(
        (
            {
                "source": s,
                "label": LABELS[s],
                "count": sources_count[s],
                "percentage": round((sources_count[s] / total * 100), 1) if total > 0 else 0,
            }
            for s in ALLOWED_SOURCES
        ),
        key=lambda x: (-x["count"], x["source"]),
    )

    return {
        "sources": sources,
        "total": total,
        "period_days": days if days and days > 0 else 0,   # 0 ⇒ lifetime
        "is_lifetime": not (days and days > 0),
    }

@app.get("/api/owner/analytics/summary")
def get_analytics_summary(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    branch_id: Optional[str] = Query(None),
    period_days: Optional[int] = Query(None),
):
    """Quick summary stats for dashboard. No per-customer DB loops."""
    t_id = token_data.tenant_id
    now = datetime.now(timezone.utc)
    # period_days scales the "recently-active" window. 30 is the historical default.
    window = int(period_days) if period_days and period_days > 0 else 30
    week_ago = now - timedelta(days=min(7, window))
    ninety_days_ago = now - timedelta(days=max(90, window))
    thirty_days_ago = now - timedelta(days=window)

    # Make sure a branch filter actually has data (backfill orphan customers once).
    _ensure_branch_assignments(t_id)

    cust_q = _branch_customer_filter(t_id, branch_id)
    visit_q = {"tenant_id": t_id}
    if branch_id:
        visit_q["branch_id"] = branch_id

    customers = list(db.customers.find(cust_q))

    # Highest paying — in-memory sort
    by_spend = sorted(customers, key=lambda c: c.get("total_amount_paid", 0), reverse=True)
    highest_paying_list = [
        {"name": c.get("name", ""), "amount": c.get("total_amount_paid", 0)}
        for c in by_spend[:5]
    ]

    # Cards filled
    card_template = db.card_templates.find_one({"tenant_id": t_id})
    reward_threshold = card_template.get("reward_threshold_stamps", 10) if card_template else 10
    visits_per_stamp = card_template.get("visits_per_stamp", 1) if card_template else 1
    visits_needed = max(reward_threshold * visits_per_stamp, 1)
    total_cards_filled = sum(c.get("visits", 0) // visits_needed for c in customers)

    # Recovered — same semantic as /recovered, done in memory
    inactive_threshold = now - timedelta(days=30)
    recovered_count = sum(
        1 for c in customers
        if c.get("last_visit_date") and c["last_visit_date"] >= ninety_days_ago
        and c.get("visits", 0) >= 2  # had a prior visit
        and c["last_visit_date"] >= ninety_days_ago
    )
    # Tighter recovered semantic using visit history (one extra aggregation)
    recent_returns_match = dict(visit_q, visit_time={"$gte": ninety_days_ago})
    recent_returns = {
        row["_id"]: True
        for row in db.visits.aggregate([
            {"$match": recent_returns_match},
            {"$group": {"_id": "$customer_id"}}
        ])
    }
    recovered_count = sum(
        1 for c in customers
        if recent_returns.get(c.get("id"))
        and c.get("last_visit_date") and c["last_visit_date"] < inactive_threshold
    )
    recovered_pct = (recovered_count / len(customers) * 100) if customers else 0

    # Acquisition sources (last 90 days)
    sources_count = {}
    for c in customers:
        ca = c.get("created_at")
        if ca and ca >= ninety_days_ago:
            source = c.get("acquisition_source", "unknown")
            sources_count[source] = sources_count.get(source, 0) + 1
    source_breakdown = [
        {"source": k, "count": v}
        for k, v in sorted(sources_count.items(), key=lambda x: x[1], reverse=True)
    ]

    # Active customers
    active_customers = sum(
        1 for c in customers
        if c.get("last_visit_date") and c["last_visit_date"] >= thirty_days_ago
    )

    # New this week
    new_this_week = sum(
        1 for c in customers
        if c.get("created_at") and c["created_at"] >= week_ago
    )

    # Additional KPIs
    today_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    fourteen_days_ago = now - timedelta(days=14)

    new_today_count = sum(
        1 for c in customers
        if c.get("created_at") and c["created_at"] >= today_start
    )
    # Inactive = last visit >= 30 days ago (not never — exclude never-visited here)
    inactive_count = sum(
        1 for c in customers
        if c.get("last_visit_date") and c["last_visit_date"] < thirty_days_ago
    )
    # About-to-lose = last visit between 14 and 29 days ago
    about_to_lose_count = sum(
        1 for c in customers
        if c.get("last_visit_date")
        and c["last_visit_date"] < fourteen_days_ago
        and c["last_visit_date"] >= thirty_days_ago
    )
    # Cards filled today — count visits today that tipped the visit count over a card boundary
    cards_filled_today = 0
    try:
        visits_today_q = dict(visit_q, visit_time={"$gte": today_start})
        visits_today = visits_per_stamp  # just to ensure name used
        cards_filled_today = db.visits.count_documents(visits_today_q) // max(visits_needed, 1)
    except Exception:
        pass

    # --- New KPIs from this batch ---
    # Rewards redeemed today / this month
    month_start = today_start.replace(day=1)
    reward_q = {"tenant_id": t_id}
    if branch_id:
        reward_q["branch_id"] = branch_id
    try:
        rewards_today = db.rewards_redeemed.count_documents({**reward_q, "redeemed_at": {"$gte": today_start}})
        rewards_month = db.rewards_redeemed.count_documents({**reward_q, "redeemed_at": {"$gte": month_start}})
        rewards_total = db.rewards_redeemed.count_documents(reward_q)
    except Exception:
        rewards_today = rewards_month = rewards_total = 0

    # Birthdays this month — quick count directly on the customer set.
    mm = now.strftime("%m")
    birthdays_this_month_count = sum(
        1 for c in customers
        if (c.get("birthday") or "").startswith(mm)
    )

    # VIP count (new top tier)
    vip_count = sum(1 for c in customers if (c.get("tier") or "").lower() == "vip")

    # ─── Wallet-card states (item: distinguish Active / Deleted / Never-added) ───
    wallet_active_count = sum(
        1 for c in customers
        if c.get("pass_issued") and not c.get("card_deleted_at")
    )
    wallet_deleted_count = sum(
        1 for c in customers
        if c.get("card_deleted_at")
    )
    wallet_never_added_count = sum(
        1 for c in customers
        if not c.get("pass_issued") and not c.get("card_deleted_at")
    )

    # ─── Loyalty buckets — Loyal / Regular based on visits-per-month rate ───
    # Pull thresholds from customer_status_config (with sensible defaults).
    try:
        sc = db.customer_status_config.find_one({"tenant_id": t_id}) or {}
    except Exception:
        sc = {}
    loyal_min = int(sc.get("loyal_visits_per_month") or 4)
    regular_min = int(sc.get("regular_visits_per_month") or 2)

    def _visits_per_month(c):
        ca = c.get("created_at")
        visits = int(c.get("visits") or 0)
        if not ca or visits <= 0:
            return 0.0
        days_since_signup = max((now - ca).days, 1)
        return visits * 30.0 / days_since_signup

    loyal_count = 0
    regular_count = 0
    for c in customers:
        rate = _visits_per_month(c)
        if rate >= loyal_min:
            loyal_count += 1
        elif rate >= regular_min:
            regular_count += 1

    # --- Reviews roll-up — headline numbers for KPI tiles ---
    review_q = {"tenant_id": t_id}
    if branch_id:
        review_q["branch_id"] = branch_id
    try:
        review_docs = list(db.reviews.find(review_q, {"rating": 1, "sentiment": 1, "created_at": 1}))
        total_reviews = len(review_docs)
        if total_reviews:
            avg_rating = round(sum(int(r.get("rating", 0) or 0) for r in review_docs) / total_reviews, 2)
            negative_reviews = sum(1 for r in review_docs if int(r.get("rating", 0) or 0) <= 4)
            negative_pct = round(negative_reviews / total_reviews * 100, 1)
            pos_r = sum(1 for r in review_docs if r.get("sentiment") == "positive")
            neg_r = sum(1 for r in review_docs if r.get("sentiment") == "negative")
            sentiment_score_pct = round(((pos_r - neg_r) / total_reviews) * 100, 1)
            reviews_last_30 = sum(1 for r in review_docs if r.get("created_at") and r["created_at"] >= now - timedelta(days=30))
        else:
            avg_rating = None
            negative_pct = 0.0
            sentiment_score_pct = 0
            reviews_last_30 = 0
    except Exception:
        total_reviews = 0
        avg_rating = None
        negative_pct = 0.0
        sentiment_score_pct = 0
        reviews_last_30 = 0

    return {
        "highest_paying": highest_paying_list,
        "total_cards_filled": total_cards_filled,
        "recovered_count": recovered_count,
        "recovered_pct": round(recovered_pct, 1),
        "source_breakdown": source_breakdown,
        "active_customers": active_customers,
        "new_this_week": new_this_week,
        "new_today_count": new_today_count,
        "inactive_count": inactive_count,
        "about_to_lose_count": about_to_lose_count,
        "cards_filled_today": cards_filled_today,
        "total_customers": len(customers),  # canonical count
        # New this batch
        "rewards_redeemed_today": rewards_today,
        "rewards_redeemed_month": rewards_month,
        "rewards_redeemed_total": rewards_total,
        "birthdays_this_month_count": birthdays_this_month_count,
        "vip_count": vip_count,
        # ── Three fields the dashboard has always read and the API has never
        # sent, so TOTAL VISITES, TAUX DE RETOUR and CLIENTS VIP were pinned
        # at zero on every account, and the tier donut fell through to its
        # DEMO constants — showing a merchant invented numbers.
        #
        # total_visits comes from the per-customer counter, not a count over
        # the visits collection: the counter is what the scan endpoint
        # increments and what the Clients page displays, so the headline
        # figure and the per-client figures can never disagree.
        "total_visits": sum(int(c.get("visits") or 0) for c in customers),
        "repeat_rate": (
            round(sum(1 for c in customers if int(c.get("visits") or 0) >= 2)
                  / len(customers) * 100, 1)
            if customers else 0.0
        ),
        "tier_distribution": {
            tier: sum(1 for c in customers if (c.get("tier") or "bronze").lower() == tier)
            for tier in ("bronze", "silver", "gold", "vip")
        },
        # Wallet-card state KPIs (3 mutually-exclusive buckets that sum to total_customers)
        "wallet_active_count": wallet_active_count,
        "wallet_deleted_count": wallet_deleted_count,
        "wallet_never_added_count": wallet_never_added_count,
        # Loyalty rate buckets (driven by customer_status_config)
        "loyal_count": loyal_count,
        "regular_count": regular_count,
        "loyal_threshold": loyal_min,
        "regular_threshold": regular_min,
        # Reviews — headline KPIs for the Dashboard/Analytics tiles
        "total_reviews": total_reviews,
        "average_rating": avg_rating,                       # /10, null if no reviews yet
        "negative_review_rate_pct": negative_pct,           # % at 1-4 / 10
        "sentiment_score_pct": sentiment_score_pct,         # -100 .. +100
        "reviews_last_30d": reviews_last_30,
    }


@app.get("/api/owner/analytics/metric")
def get_analytics_single_metric(
    metric: str = Query(..., description="One of: new_customers, active_customers, inactive_customers, about_to_lose, cards_filled, recovered, rewards_redeemed, first_time_today, loyal_customers, regular_customers"),
    days: int = Query(30, ge=1, le=3650, description="Window size in days (interpreted relative to 'now' for most metrics)"),
    branch_id: Optional[str] = Query(None),
    series: bool = Query(False, description="If true, also return a 12-bucket time series for sparkline rendering"),
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
):
    """
    Single-metric endpoint for the new per-tile period pickers.

    Each tile on the dashboard / analytics page can pick its own window
    (X days/weeks/months/years). Rather than re-computing the entire
    analytics summary for every tile, we serve just one number here.

    All metrics scope to the tenant + (optional) branch.
    """
    t_id = token_data.tenant_id
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=int(days))

    # Customer + visit scoping (branch-aware via the existing helpers)
    cust_q = _branch_customer_filter(t_id, branch_id)
    visit_q = {"tenant_id": t_id}
    if branch_id:
        visit_q["branch_id"] = branch_id

    metric = (metric or "").strip().lower()
    value = 0
    extra: Dict[str, Any] = {}

    if metric == "new_customers":
        # Customers created within the window
        value = db.customers.count_documents({**cust_q, "created_at": {"$gte": cutoff}})

    elif metric == "active_customers":
        # Customers whose last_visit_date is within the window
        value = db.customers.count_documents({**cust_q, "last_visit_date": {"$gte": cutoff}})

    elif metric == "inactive_customers":
        # Customers who exist, have visited at least once, last visit older than window
        value = db.customers.count_documents({
            **cust_q,
            "last_visit_date": {"$lt": cutoff, "$ne": None},
        })

    elif metric == "about_to_lose":
        # Last visit between (days*2 → days) ago — i.e. 1× to 2× window since last visit.
        # If days=14, "about to lose" = 14..28 days silent. Tunable simply via window.
        outer = now - timedelta(days=int(days) * 2)
        value = db.customers.count_documents({
            **cust_q,
            "last_visit_date": {"$lt": cutoff, "$gte": outer},
        })
        extra = {"window_min_days": int(days), "window_max_days": int(days) * 2}

    elif metric == "first_time_today":
        # Customers created since (now - days)
        value = db.customers.count_documents({**cust_q, "created_at": {"$gte": cutoff}})

    elif metric == "cards_filled":
        # Visits in window divided by visits-per-card. Cheap aggregate.
        tpl = db.card_templates.find_one({"tenant_id": t_id}) or {}
        reward_threshold = int(tpl.get("reward_threshold_stamps", 10) or 10)
        visits_per_stamp = int(tpl.get("visits_per_stamp", 1) or 1)
        visits_needed = max(reward_threshold * visits_per_stamp, 1)
        try:
            visits_in_window = db.visits.count_documents({**visit_q, "visit_time": {"$gte": cutoff}})
        except Exception:
            visits_in_window = 0
        value = visits_in_window // visits_needed
        extra = {"visits_in_window": visits_in_window, "visits_per_card": visits_needed}

    elif metric == "recovered":
        # Customers who returned in window after being silent for at least the same window.
        recent_returns_match = dict(visit_q, visit_time={"$gte": cutoff})
        recent_ids = [
            row["_id"] for row in db.visits.aggregate([
                {"$match": recent_returns_match},
                {"$group": {"_id": "$customer_id"}},
            ])
        ]
        if recent_ids:
            silent_cutoff = now - timedelta(days=max(int(days), 30))
            value = db.customers.count_documents({
                **cust_q,
                "id": {"$in": recent_ids},
                "last_visit_date": {"$lt": silent_cutoff},
            })
        else:
            value = 0

    elif metric == "rewards_redeemed":
        reward_q = {"tenant_id": t_id}
        if branch_id:
            reward_q["branch_id"] = branch_id
        try:
            value = db.rewards_redeemed.count_documents({**reward_q, "redeemed_at": {"$gte": cutoff}})
        except Exception:
            value = 0

    elif metric in ("loyal_customers", "regular_customers"):
        # Visits-per-month rate computed over the chosen window. We compute the
        # rate for every customer based on visits in `days` and project to /month.
        try:
            sc = db.customer_status_config.find_one({"tenant_id": t_id}) or {}
        except Exception:
            sc = {}
        loyal_min = int(sc.get("loyal_visits_per_month") or 4)
        regular_min = int(sc.get("regular_visits_per_month") or 2)

        # Aggregate visits in the window per customer
        rows = list(db.visits.aggregate([
            {"$match": {**visit_q, "visit_time": {"$gte": cutoff}}},
            {"$group": {"_id": "$customer_id", "n": {"$sum": 1}}},
        ]))
        # Multiplier to scale window-visits to a per-month rate.
        scale = 30.0 / max(int(days), 1)
        loyal = 0
        regular = 0
        for r in rows:
            rate = (int(r.get("n") or 0)) * scale
            if rate >= loyal_min:
                loyal += 1
            elif rate >= regular_min:
                regular += 1
        value = loyal if metric == "loyal_customers" else regular
        extra = {
            "loyal_threshold_visits_per_month": loyal_min,
            "regular_threshold_visits_per_month": regular_min,
            "window_days": int(days),
        }

    elif metric == "total_visits":
        # Visit count in the window — useful for a "visits last N days" tile.
        try:
            value = db.visits.count_documents({**visit_q, "visit_time": {"$gte": cutoff}})
        except Exception:
            value = 0

    elif metric == "total_customers":
        # Net customer base inside window (created on/before now-cutoff is irrelevant —
        # this metric returns the cumulative count). Time-proof view.
        value = db.customers.count_documents(cust_q)

    else:
        raise HTTPException(status_code=400, detail=f"Unknown metric: {metric}")

    # Optional time series for sparkline rendering. Cheap aggregation that
    # buckets visits/customers/rewards into 12 equal-width slices of the window.
    # We pick the right collection + date field for the metric — same logic as
    # above but in lightweight count form, so a long-period sparkline is still
    # one Mongo round-trip.
    series_out = None
    if series:
        BUCKETS = 12
        bucket_days = max(int(days) / BUCKETS, 1.0 / 24.0)  # min one hour
        # Map metric → (collection, date_field, extra_filter, mode)
        # mode 'cumulative' = count of customers whose date <= bucket-end (running stock)
        # mode 'flow'       = count of events whose date falls inside the bucket window
        series_plan = {
            "new_customers":      ("customers", "created_at", {}, "flow"),
            "active_customers":   ("customers", "last_visit_date", {}, "flow"),
            "first_time_today":   ("customers", "created_at", {}, "flow"),
            "total_visits":       ("visits", "visit_time", {}, "flow"),
            "rewards_redeemed":   ("rewards_redeemed", "redeemed_at", {}, "flow"),
            "total_customers":    ("customers", "created_at", {}, "cumulative"),
        }
        plan = series_plan.get(metric)
        try:
            buckets = []
            if plan:
                coll_name, date_field, extra_filter, mode = plan
                coll = getattr(db, coll_name, None)
                base_filter = {"tenant_id": t_id, **extra_filter}
                if coll_name in ("customers",):
                    base_filter = {**cust_q, **extra_filter}
                if coll_name in ("visits", "rewards_redeemed") and branch_id:
                    base_filter["branch_id"] = branch_id
                for i in range(BUCKETS):
                    start = now - timedelta(days=bucket_days * (BUCKETS - i))
                    end = now - timedelta(days=bucket_days * (BUCKETS - i - 1))
                    if mode == "cumulative":
                        n = coll.count_documents({**base_filter, date_field: {"$lte": end}}) if coll is not None else 0
                    else:
                        n = coll.count_documents({**base_filter, date_field: {"$gte": start, "$lt": end}}) if coll is not None else 0
                    buckets.append(int(n))
            else:
                # Metrics without a clean event stream — emit a flat-ish series
                # built around the single value, so the sparkline still renders
                # something tasteful instead of disappearing.
                base = max(int(value), 0)
                buckets = [max(0, base - (BUCKETS - 1 - i) // 3) for i in range(BUCKETS)]
            series_out = buckets
        except Exception:
            series_out = None

    out = {"metric": metric, "value": int(value), "days": int(days), **extra}
    if series_out is not None:
        out["series"] = series_out
        # Convenience delta: % change of (last_third sum) vs (first_third sum).
        # Cheap heuristic that maps well to "is this trend going up or down?"
        if len(series_out) >= 6:
            first = sum(series_out[: len(series_out) // 3]) or 0
            last = sum(series_out[-len(series_out) // 3:]) or 0
            if first > 0:
                out["delta_pct"] = round(((last - first) / first) * 100, 1)
            elif last > 0:
                out["delta_pct"] = 100.0
            else:
                out["delta_pct"] = 0.0
    return out


@app.post("/api/owner/branches")
def create_branch(
    req: Dict[str, Any],
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Add a branch to the tenant (requires multi_branch plan feature)"""
    tenant = db.tenants.find_one({"id": token_data.tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    plan = tenant.get("plan", "basic")
    plan_features = features_for(tenant)
    if not plan_features.get("multi_branch", False):
        raise HTTPException(status_code=403, detail="Plan does not support multi-branch")

    branch = {
        "id": str(uuid.uuid4()),
        "name": req.get("name", "New Branch"),
        "address": req.get("address", ""),
        "postal_code": req.get("postal_code", ""),
        "phone": req.get("phone", ""),
        "is_main": req.get("is_main", False),
        "card_off": True,          # blank card, off until designed (features/store_cards)
    }

    branches = tenant.get("branches", [])
    branches.append(branch)

    db.tenants.update_one({"id": token_data.tenant_id}, {"$set": {"branches": branches}})
    return branch

@app.get("/api/owner/branches")
def list_branches(token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager", "staff"]))):
    """List branches for current tenant. Staff need this so the scan page can
    show the branch picker (which branch the scan is happening at)."""
    tenant = db.tenants.find_one({"id": token_data.tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    return tenant.get("branches", [])

@app.delete("/api/owner/branches/{branch_id}")
def delete_branch(
    branch_id: str,
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Remove a branch"""
    tenant = db.tenants.find_one({"id": token_data.tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    branches = [b for b in tenant.get("branches", []) if b["id"] != branch_id]
    db.tenants.update_one({"id": token_data.tenant_id}, {"$set": {"branches": branches}})
    return {"message": "Branch deleted"}

@app.get("/api/owner/branches/performance")
def get_branch_performance(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    period_days: int = Query(30),
):
    """Per-branch KPI rollup for chain / multi-store tenants.

    Returns one row per branch with: customers, visits (period + lifetime),
    revenue (period), avg ticket, repeat rate, and active-customer count.
    Visits / revenue are scoped to the trailing `period_days` window so the
    franchise dashboard can show "this month vs last month" deltas.

    Comparison numbers (prior_period_*) cover the equivalent window
    immediately before this one, so the UI can compute deltas without a
    second round trip.
    """
    tenant = db.tenants.find_one({"id": token_data.tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    branches = tenant.get("branches") or []
    if not branches:
        return {"branches": [], "tenant_total": {}, "period_days": period_days}

    now = datetime.now(timezone.utc)
    period_start = now - timedelta(days=period_days)
    prior_start = period_start - timedelta(days=period_days)

    tid = token_data.tenant_id

    # ---------- One aggregation per metric, grouped by branch_id ----------
    # Customer counts per branch (lifetime).
    cust_by_branch = {
        d["_id"]: d["count"]
        for d in db.customers.aggregate([
            {"$match": {"tenant_id": tid}},
            {"$group": {"_id": "$branch_id", "count": {"$sum": 1}}},
        ])
    }

    # Active customers (visited in the period) per branch.
    active_pipeline = [
        {"$match": {"tenant_id": tid, "created_at": {"$gte": period_start}}},
        {"$group": {"_id": {"branch": "$branch_id", "customer": "$customer_id"}}},
        {"$group": {"_id": "$_id.branch", "count": {"$sum": 1}}},
    ]
    active_by_branch = {d["_id"]: d["count"] for d in db.visits.aggregate(active_pipeline)}

    # Visits + revenue in this period and the prior period, grouped by branch.
    def _visit_rollup(start, end):
        return {
            d["_id"]: {"visits": d["visits"], "revenue": round(d["revenue"], 2)}
            for d in db.visits.aggregate([
                {"$match": {
                    "tenant_id": tid,
                    "created_at": {"$gte": start, "$lt": end},
                }},
                {"$group": {
                    "_id": "$branch_id",
                    "visits": {"$sum": 1},
                    "revenue": {"$sum": {"$ifNull": ["$amount_paid", 0]}},
                }},
            ])
        }

    period_rollup = _visit_rollup(period_start, now)
    prior_rollup = _visit_rollup(prior_start, period_start)

    # Lifetime visits per branch (for context).
    lifetime_by_branch = {
        d["_id"]: d["count"]
        for d in db.visits.aggregate([
            {"$match": {"tenant_id": tid}},
            {"$group": {"_id": "$branch_id", "count": {"$sum": 1}}},
        ])
    }

    rows = []
    for b in branches:
        bid = b["id"]
        period_data = period_rollup.get(bid, {"visits": 0, "revenue": 0.0})
        prior_data = prior_rollup.get(bid, {"visits": 0, "revenue": 0.0})
        cust_count = int(cust_by_branch.get(bid, 0) or 0)
        active = int(active_by_branch.get(bid, 0) or 0)

        avg_ticket = round(
            period_data["revenue"] / period_data["visits"], 2
        ) if period_data["visits"] > 0 else 0.0

        # Period-over-period growth — handles the divide-by-zero edge case.
        prior_visits = max(prior_data["visits"], 0)
        if prior_visits > 0:
            visit_delta_pct = round(
                ((period_data["visits"] - prior_visits) / prior_visits) * 100, 1
            )
        else:
            visit_delta_pct = 100.0 if period_data["visits"] > 0 else 0.0

        rows.append({
            "id": bid,
            "name": b.get("name") or bid,
            "address": b.get("address", ""),
            "is_main": bool(b.get("is_main")),
            "customers": cust_count,
            "active_customers": active,
            "active_share_pct": round((active / cust_count * 100), 1) if cust_count > 0 else 0.0,
            "visits_period": period_data["visits"],
            "revenue_period": period_data["revenue"],
            "avg_ticket_period": avg_ticket,
            "visits_prior": prior_visits,
            "visits_delta_pct": visit_delta_pct,
            "lifetime_visits": int(lifetime_by_branch.get(bid, 0) or 0),
        })

    # Sort by revenue desc — the leaderboard view.
    rows.sort(key=lambda r: r["revenue_period"], reverse=True)

    # Roll up into a tenant total for the headline strip above the cards.
    tenant_total = {
        "customers": sum(r["customers"] for r in rows),
        "active_customers": sum(r["active_customers"] for r in rows),
        "visits_period": sum(r["visits_period"] for r in rows),
        "revenue_period": round(sum(r["revenue_period"] for r in rows), 2),
        "avg_ticket": round(
            sum(r["revenue_period"] for r in rows) / max(sum(r["visits_period"] for r in rows), 1),
            2,
        ),
    }

    return {
        "branches": rows,
        "tenant_total": tenant_total,
        "period_days": period_days,
    }

# ========================
# ENHANCED ADMIN ENDPOINTS
# ========================

@app.get("/api/admin/enhanced-analytics")
def get_admin_enhanced_analytics(token_data: TokenData = Depends(require_admin("analytics"))):
    """Enhanced admin analytics with business health.
    Uses aggregation pipelines — 5 round-trips total, not 6 per tenant."""
    tenants = list(db.tenants.find({"is_active": {"$ne": False}}))

    now = datetime.now(timezone.utc)
    fourteen_days_ago = now - timedelta(days=14)
    thirty_days_ago = now - timedelta(days=30)

    # --- Batched per-tenant aggregates (one MongoDB call each) ---
    total_visits_by_tenant = {
        d["_id"]: d["count"]
        for d in db.visits.aggregate([
            {"$group": {"_id": "$tenant_id", "count": {"$sum": 1}}}
        ])
    }
    recent_visits_by_tenant = {
        d["_id"]: d["count"]
        for d in db.visits.aggregate([
            {"$match": {"created_at": {"$gte": fourteen_days_ago}}},
            {"$group": {"_id": "$tenant_id", "count": {"$sum": 1}}}
        ])
    }
    last_month_visits_by_tenant = {
        d["_id"]: d["count"]
        for d in db.visits.aggregate([
            {"$match": {"created_at": {"$gte": thirty_days_ago, "$lt": fourteen_days_ago}}},
            {"$group": {"_id": "$tenant_id", "count": {"$sum": 1}}}
        ])
    }
    new_customers_by_tenant = {
        d["_id"]: d["count"]
        for d in db.customers.aggregate([
            {"$match": {"created_at": {"$gte": thirty_days_ago}}},
            {"$group": {"_id": "$tenant_id", "count": {"$sum": 1}}}
        ])
    }

    # Bucket all customers once in memory
    all_customers = list(db.customers.find({}, {"tenant_id": 1, "points": 1, "visits": 1}))
    customers_by_tenant = {}
    for c in all_customers:
        customers_by_tenant.setdefault(c.get("tenant_id"), []).append(c)

    business_health = {"regular": [], "growing": [], "declining": []}
    top_performers = []
    businesses_at_risk = []

    for t in tenants:
        tid = t["id"]
        t_customers = customers_by_tenant.get(tid, [])
        customer_count = len(t_customers)
        total_visits = total_visits_by_tenant.get(tid, 0)
        recent_visits = recent_visits_by_tenant.get(tid, 0)
        last_month_visits = last_month_visits_by_tenant.get(tid, 0)
        new_customers_recent = new_customers_by_tenant.get(tid, 0)

        avg_points = sum(
            c.get("points", c.get("visits", 0) * 10) for c in t_customers
        ) / max(customer_count, 1)

        t_data = {
            "id": tid, "name": t["name"], "plan": t.get("plan", "basic"),
            "customer_count": customer_count, "total_visits": total_visits,
            "recent_visits": recent_visits, "new_customers_recent": new_customers_recent,
            "avg_points": round(avg_points, 1)
        }

        top_performers.append(t_data)

        if recent_visits > 0:
            business_health["regular"].append(t_data)
        if recent_visits > last_month_visits:
            business_health["growing"].append(t_data)
        if recent_visits < last_month_visits and total_visits > 0:
            business_health["declining"].append(t_data)
            businesses_at_risk.append(t_data)

    top_performers.sort(key=lambda x: x["total_visits"], reverse=True)

    return {
        "business_health": {
            "regular": len(business_health["regular"]),
            "growing": len(business_health["growing"]),
            "declining": len(business_health["declining"]),
            "regular_list": business_health["regular"],
            "growing_list": business_health["growing"],
            "declining_list": business_health["declining"],
        },
        "top_performers": top_performers[:10],
        "businesses_at_risk": businesses_at_risk
    }

@app.post("/api/admin/send-business-campaign")
def send_business_campaign(
    req: Dict[str, Any],
    token_data: TokenData = Depends(require_admin("campagnes"))
):
    """Send campaign email to a business owner"""
    campaign = {
        "id": str(uuid.uuid4()),
        "target_type": "business_owner",
        "tenant_id": req.get("tenant_id"),
        "subject": req.get("subject", ""),
        "body": req.get("body", ""),
        "status": "sent",
        "sent_at": datetime.now(timezone.utc)
    }
    db.admin_campaigns.insert_one(campaign)
    return {"message": "Campaign sent successfully", "campaign_id": campaign["id"]}


# ============================================================
# 12-FEATURE ROLLOUT (Apr 2026)
# ============================================================

# --- Feature 1 + 7: Churn rate & first-visit cohort ----------
@app.get("/api/owner/analytics/churn")
def get_churn(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    """Churn metrics + 'never came back after 1st visit' cohort analysis.
    Used on the Analytics page as a top-row KPI.
    """
    tid = token_data.tenant_id
    now = datetime.now(timezone.utc)

    customers = list(db.customers.find({"tenant_id": tid}))
    total = len(customers)
    if total == 0:
        return {
            "total_customers": 0, "one_visit_only": 0, "one_visit_only_pct": 0.0,
            "inactive_30d": 0, "inactive_30d_pct": 0.0,
            "inactive_60d": 0, "inactive_60d_pct": 0.0,
            "churned_90d": 0, "churned_90d_pct": 0.0,
        }

    thirty = now - timedelta(days=30)
    sixty = now - timedelta(days=60)
    ninety = now - timedelta(days=90)

    one_visit = sum(1 for c in customers if c.get("visits", 0) <= 1)
    inactive_30 = sum(
        1 for c in customers
        if c.get("last_visit_date") and c["last_visit_date"] < thirty
    )
    inactive_60 = sum(
        1 for c in customers
        if c.get("last_visit_date") and c["last_visit_date"] < sixty
    )
    churned_90 = sum(
        1 for c in customers
        if c.get("last_visit_date") and c["last_visit_date"] < ninety
    )

    def pct(n):
        return round((n / total) * 100, 1)

    return {
        "total_customers": total,
        "one_visit_only": one_visit,
        "one_visit_only_pct": pct(one_visit),
        "inactive_30d": inactive_30,
        "inactive_30d_pct": pct(inactive_30),
        "inactive_60d": inactive_60,
        "inactive_60d_pct": pct(inactive_60),
        "churned_90d": churned_90,
        "churned_90d_pct": pct(churned_90),
    }


# --- Feature 2: Lifetime Value (LTV) -------------------------
@app.get("/api/owner/analytics/ltv")
def get_ltv(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    """Average and distribution of customer lifetime value.
    LTV = total_amount_paid. We also return LTV by tier so you can see
    how much more a Gold customer is worth than a Bronze one.
    """
    tid = token_data.tenant_id
    customers = list(db.customers.find({"tenant_id": tid}))
    if not customers:
        return {"average_ltv": 0, "median_ltv": 0, "by_tier": [], "top_10_pct_ltv": 0}

    values = sorted(c.get("total_amount_paid", 0) for c in customers)
    avg_ltv = round(sum(values) / len(values), 2)
    median_ltv = values[len(values) // 2]
    top_10_pct_cutoff = values[int(len(values) * 0.9)] if len(values) >= 10 else values[-1]

    by_tier = {}
    for c in customers:
        tier = (c.get("tier") or "bronze").lower()
        by_tier.setdefault(tier, []).append(c.get("total_amount_paid", 0))

    by_tier_out = [
        {
            "tier": t,
            "count": len(vals),
            "average_ltv": round(sum(vals) / len(vals), 2) if vals else 0,
            "total_revenue": round(sum(vals), 2),
        }
        for t, vals in sorted(by_tier.items(), key=lambda kv: {"gold": 0, "silver": 1, "bronze": 2}.get(kv[0], 3))
    ]

    return {
        "average_ltv": avg_ltv,
        "median_ltv": round(median_ltv, 2),
        "top_10_pct_ltv": round(top_10_pct_cutoff, 2),
        "by_tier": by_tier_out,
    }


# --- Feature 3: Smart alerts panel ---------------------------
@app.get("/api/owner/analytics/alerts")
def get_smart_alerts(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    """Computed alerts — changes in repeat rate, dormant counts, gold spending shift."""
    tid = token_data.tenant_id
    now = datetime.now(timezone.utc)
    alerts = []

    customers = list(db.customers.find({"tenant_id": tid}))
    if not customers:
        return {"alerts": []}

    # Alert: inactive 30d
    thirty = now - timedelta(days=30)
    inactive = [c for c in customers if c.get("last_visit_date") and c["last_visit_date"] < thirty]
    if len(inactive) >= 5:
        alerts.append({
            "level": "warning",
            "icon": "⚠️",
            "title": f"{len(inactive)} clients inactifs depuis 30 jours",
            "detail": "Envoyez une campagne de relance pour les ramener.",
            "action": "create_campaign",
            "action_filter": {"inactive_days": 30},
        })

    # Alert: repeat-rate drop (visits in last 14d vs previous 14d)
    fourteen = now - timedelta(days=14)
    twentyeight = now - timedelta(days=28)
    recent_visits = db.visits.count_documents({"tenant_id": tid, "created_at": {"$gte": fourteen}})
    prev_visits = db.visits.count_documents({
        "tenant_id": tid, "created_at": {"$gte": twentyeight, "$lt": fourteen}
    })
    if prev_visits > 0:
        delta_pct = round(((recent_visits - prev_visits) / prev_visits) * 100, 1)
        if delta_pct <= -10:
            alerts.append({
                "level": "danger",
                "icon": "📉",
                "title": f"Repeat rate en baisse de {abs(delta_pct)}%",
                "detail": f"{recent_visits} visites (14d) vs {prev_visits} la période précédente.",
                "action": "view_analytics",
            })
        elif delta_pct >= 15:
            alerts.append({
                "level": "success",
                "icon": "🔥",
                "title": f"Visites en hausse de {delta_pct}%",
                "detail": f"{recent_visits} visites (14d) vs {prev_visits} avant.",
                "action": None,
            })

    # Alert: Gold members spending pattern
    gold = [c for c in customers if (c.get("tier") or "").lower() == "gold"]
    non_gold = [c for c in customers if (c.get("tier") or "").lower() != "gold"]
    if gold and non_gold:
        gold_avg = sum(c.get("total_amount_paid", 0) for c in gold) / len(gold)
        non_gold_avg = sum(c.get("total_amount_paid", 0) for c in non_gold) / max(len(non_gold), 1)
        if non_gold_avg > 0:
            multiplier = round((gold_avg - non_gold_avg) / non_gold_avg * 100, 0)
            if multiplier >= 50:
                alerts.append({
                    "level": "success",
                    "icon": "🔥",
                    "title": f"Vos clients Gold dépensent +{int(multiplier)}%",
                    "detail": f"Moyenne Gold: {gold_avg:.0f}€ vs autres: {non_gold_avg:.0f}€",
                    "action": None,
                })

    # Alert: Birthday customers this month
    month = now.strftime("%m")
    birthday_this_month = sum(
        1 for c in customers
        if c.get("birthday", "").startswith(month)
    )
    if birthday_this_month >= 3:
        alerts.append({
            "level": "info",
            "icon": "🎂",
            "title": f"{birthday_this_month} anniversaires ce mois",
            "detail": "Envoyez une campagne anniversaire personnalisée.",
            "action": "create_campaign",
            "action_filter": {"birthday_month": month},
        })

    # Alert: First-visit drop-off
    one_visit_pct = round(sum(1 for c in customers if c.get("visits", 0) <= 1) / len(customers) * 100, 1)
    if one_visit_pct >= 25:
        alerts.append({
            "level": "warning",
            "icon": "🚪",
            "title": f"{one_visit_pct}% des clients ne reviennent pas",
            "detail": "Proposez une offre post-première visite pour fidéliser.",
            "action": "create_campaign",
            "action_filter": {"max_visits": 1},
        })

    return {"alerts": alerts}


# --- Feature 4: Time-of-day / weekday segmentation -----------
DEFAULT_DAYPARTS = [
    {"name": "Breakfast", "raw": "breakfast", "start": 6,  "end": 11},
    {"name": "Lunch",     "raw": "lunch",     "start": 11, "end": 14},
    {"name": "Afternoon", "raw": "afternoon", "start": 14, "end": 18},
    {"name": "Dinner",    "raw": "dinner",    "start": 18, "end": 22},
    {"name": "Late night","raw": "late_night","start": 22, "end": 30},  # wraps past midnight
]


def _resolve_dayparts(tenant_id: str) -> list:
    """Pull the tenant's custom dayparts; fall back to defaults if not configured.
    Stored as a list of {name, start (0-23), end (0-30, can wrap)} on the tenant doc.
    """
    tenant = db.tenants.find_one({"id": tenant_id}) or {}
    dp = tenant.get("daypart_segments")
    if not isinstance(dp, list) or not dp:
        return DEFAULT_DAYPARTS
    cleaned = []
    for d in dp:
        try:
            cleaned.append({
                "name": str(d.get("name") or "Period"),
                "raw": str(d.get("raw") or d.get("name") or "period").lower().replace(" ", "_"),
                "start": max(0, min(int(d.get("start", 0)), 23)),
                "end":   max(0, min(int(d.get("end",   24)), 30)),
            })
        except Exception:
            continue
    return cleaned or DEFAULT_DAYPARTS


@app.put("/api/owner/settings/dayparts")
def update_dayparts(req: Dict[str, Any], token_data: TokenData = Depends(require_role(["business_owner"]))):
    """Owner-controlled segmentation hours. Pass {"dayparts": [...]} to overwrite."""
    parts = req.get("dayparts")
    if not isinstance(parts, list):
        raise HTTPException(status_code=400, detail="dayparts must be a list")
    db.tenants.update_one({"id": token_data.tenant_id}, {"$set": {"daypart_segments": parts}})
    return {"dayparts": _resolve_dayparts(token_data.tenant_id)}


@app.get("/api/owner/settings/dayparts")
def get_dayparts(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    return {"dayparts": _resolve_dayparts(token_data.tenant_id)}


@app.get("/api/owner/analytics/time-segmentation")
def get_time_segmentation(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    """Break down visits by hour-of-day and weekday — identify lunch crowd, weekend regulars."""
    tid = token_data.tenant_id
    visits = list(db.visits.find({"tenant_id": tid}))

    hour_buckets = {i: 0 for i in range(24)}
    weekday_buckets = {i: 0 for i in range(7)}  # Mon=0 .. Sun=6
    dayparts = _resolve_dayparts(tid)
    daypart_buckets = {d["raw"]: 0 for d in dayparts}

    for v in visits:
        vt = v.get("visit_time") or v.get("created_at")
        if not vt:
            continue
        vt = _paris_time(vt)               # the shop's hours, not UTC's (2026-10-09)
        h = vt.hour
        wd = vt.weekday()
        hour_buckets[h] += 1
        weekday_buckets[wd] += 1
        # Match against owner-configured dayparts (supports wrap-past-midnight)
        for d in dayparts:
            start, end = d["start"], d["end"]
            in_range = (start <= h < end) if end <= 24 else (h >= start or h < (end - 24))
            if in_range:
                daypart_buckets[d["raw"]] += 1
                break

    weekday_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    return {
        "hour_breakdown": [{"hour": h, "visits": c} for h, c in hour_buckets.items()],
        "weekday_breakdown": [
            {"day": weekday_names[i], "visits": weekday_buckets[i]} for i in range(7)
        ],
        "daypart_breakdown": [
            {"name": d["name"], "visits": daypart_buckets.get(d["raw"], 0), "raw": d["raw"], "start": d["start"], "end": d["end"]}
            for d in dayparts
        ],
        "weekend_visits": weekday_buckets[5] + weekday_buckets[6],
        "weekday_visits": sum(weekday_buckets[i] for i in range(5)),
    }


# --- Feature 5: City / postal-code breakdown -----------------
@app.get("/api/owner/analytics/city-breakdown")
def get_city_breakdown(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    """Customers grouped by postal code. Uses first two digits as French département."""
    tid = token_data.tenant_id
    customers = list(db.customers.find({"tenant_id": tid}))

    # French département names (mapping most common codes)
    DEPT_NAMES = {
        "01": "Ain", "13": "Bouches-du-Rhône", "31": "Haute-Garonne", "33": "Gironde",
        "34": "Hérault", "35": "Ille-et-Vilaine", "37": "Indre-et-Loire", "38": "Isère",
        "44": "Loire-Atlantique", "49": "Maine-et-Loire", "59": "Nord", "62": "Pas-de-Calais",
        "63": "Puy-de-Dôme", "67": "Bas-Rhin", "69": "Rhône", "75": "Paris",
        "76": "Seine-Maritime", "77": "Seine-et-Marne", "78": "Yvelines", "83": "Var",
        "92": "Hauts-de-Seine", "93": "Seine-Saint-Denis", "94": "Val-de-Marne", "06": "Alpes-Maritimes",
    }

    postal_counts = {}
    dept_counts = {}
    for c in customers:
        pc = (c.get("postal_code") or "").strip()
        if not pc:
            continue
        postal_counts[pc] = postal_counts.get(pc, 0) + 1
        dept = pc[:2]
        dept_counts[dept] = dept_counts.get(dept, 0) + 1

    return {
        "by_postal_code": [
            {"postal_code": k, "customer_count": v}
            for k, v in sorted(postal_counts.items(), key=lambda kv: kv[1], reverse=True)[:50]
        ],
        "by_departement": [
            {"code": k, "name": DEPT_NAMES.get(k, f"Département {k}"), "customer_count": v}
            for k, v in sorted(dept_counts.items(), key=lambda kv: kv[1], reverse=True)
        ],
        "unique_postal_codes": len(postal_counts),
    }


# --- Feature 6: Sector-specific reactivation templates -------
REACTIVATION_TEMPLATES_BY_SECTOR = {
    "restaurant":  {"title": "On vous a manqué à table 🍽️", "content": "Revenez ce week-end : votre plat signature + dessert offert."},
    "pizzeria":    {"title": "Une pizza qui vous attend 🍕", "content": "−30% sur votre prochaine pizza si vous revenez avant dimanche."},
    "glacier":     {"title": "Votre boule préférée vous attend 🍦", "content": "Une boule offerte pour votre prochain passage."},
    "brasserie":   {"title": "Un demi à votre nom 🍺", "content": "Ça fait un moment ! Le premier verre est pour nous."},
    "sushi":       {"title": "Vos makis préférés reviennent 🍣", "content": "Plateau dégustation à moitié prix cette semaine."},
    "burger":      {"title": "Un burger vous réclame 🍔", "content": "Menu complet −25% pour fêter votre retour."},
    "kebab":       {"title": "Votre kebab vous manque ? 🥙", "content": "Le prochain est pour nous. Revenez vite !"},
    "crêperie":    {"title": "Une crêpe vous attend 🥞", "content": "Crêpe sucrée offerte avec votre galette."},
    "chocolatier": {"title": "Une douceur pour votre retour 🍫", "content": "Une truffe maison offerte dès votre prochain passage."},
    "tea salon":   {"title": "Un thé à votre nom ☕", "content": "Pâtisserie offerte avec votre prochaine commande."},
    "wine bar":    {"title": "Un verre vous attend 🍷", "content": "Dégustation offerte avec votre prochaine visite."},
    "juice bar":   {"title": "Votre shot vitaminé 🥤", "content": "Smoothie taille L au prix du M toute la semaine."},
    "hair salon":  {"title": "Un brushing offert ✂️", "content": "Avec votre prochaine coupe. C'est le moment de revenir."},
    "spa":         {"title": "Un moment rien qu'à vous 💆", "content": "Soin du visage offert avec votre prochain massage."},
    "gym":         {"title": "On vous attend au prochain cours 💪", "content": "Séance coach personnel offerte ce mois-ci."},
    "yoga":        {"title": "Votre tapis vous attend 🧘", "content": "Un cours offert pour reprendre en douceur."},
    "dance":       {"title": "La piste vous attend 💃", "content": "Cours d'essai offert ce week-end."},
    "book store":  {"title": "Une lecture vous attend 📚", "content": "−20% sur votre prochain achat. À tout bientôt !"},
    "florist":     {"title": "Un bouquet à votre nom 💐", "content": "Une tige offerte avec votre prochain bouquet."},
    "optician":    {"title": "Vos lunettes sont prêtes 👓", "content": "Contrôle de vue offert + 2e paire à −50%."},
}

@app.get("/api/owner/campaigns/reactivation-templates")
def get_reactivation_templates(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    """Pre-filled reactivation campaign templates tailored to this tenant's sector."""
    tid = token_data.tenant_id
    tenant = db.tenants.find_one({"id": tid})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    sector = tenant.get("sector") or "restaurant"
    default = {"title": "On vous a manqué ✨", "content": "Revenez cette semaine pour une offre spéciale."}
    template = REACTIVATION_TEMPLATES_BY_SECTOR.get(sector, default)
    return {
        "sector": sector,
        "template": template,
        "all_sectors": [
            {"sector": k, "title": v["title"], "content": v["content"]}
            for k, v in REACTIVATION_TEMPLATES_BY_SECTOR.items()
        ],
    }


# --- Feature 8: Custom sender name ---------------------------
class SenderNameRequest(BaseModel):
    sender_name: str

@app.put("/api/owner/settings/sender-name")
def update_sender_name(
    req: SenderNameRequest,
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Set the 'From' name shown on push notifications and campaign emails."""
    tid = token_data.tenant_id
    if not req.sender_name.strip():
        raise HTTPException(status_code=400, detail="Sender name cannot be empty")
    db.tenants.update_one(
        {"id": tid},
        {"$set": {"campaign_sender_name": req.sender_name.strip()}}
    )
    return {"status": "ok", "sender_name": req.sender_name.strip()}


# --- Feature 9: Fine-grained roles (Manager / Staff) ---------
class TeamMemberRequest(BaseModel):
    email: str
    password: str
    role: str  # "manager" or "staff"

def _owner_login_only(token_data: TokenData) -> None:
    """These older endpoints are not limited by establishment, so the page right
    « Équipe & accès » does not open them: Équipe & accès is the way in for a
    team account."""
    if token_data.role != "business_owner":
        raise HTTPException(status_code=403, detail="Not enough permissions")


@app.get("/api/owner/team")
def list_team(token_data: TokenData = Depends(require_role(["business_owner"]))):
    """List Manager + Staff users for this tenant."""
    _owner_login_only(token_data)
    tid = token_data.tenant_id
    members = list(db.users.find(
        {"tenant_id": tid, "role": {"$in": ["manager", "staff"]}},
        {"_id": 0, "hashed_password": 0}
    ))
    return {"members": members}

@app.post("/api/owner/team")
def add_team_member(
    req: TeamMemberRequest,
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Create a Manager or Staff user scoped to this tenant.
    Manager = stats only (business_owner read endpoints).
    Staff = scan only (/owner/scan).
    """
    _owner_login_only(token_data)
    if req.role not in ("manager", "staff"):
        raise HTTPException(status_code=400, detail="Role must be 'manager' or 'staff'")
    if db.users.find_one({"email": req.email}):
        raise HTTPException(status_code=400, detail="Email already registered")
    # Same policy for staff accounts an owner creates — a weak staff password is
    # a way into the same tenant's data.
    from services import password_policy
    password_policy.assert_valid(req.password)
    new_user = UserInDB(
        email=req.email,
        role=req.role,
        tenant_id=token_data.tenant_id,
        hashed_password=hash_password(req.password),
    )
    db.users.insert_one(new_user.model_dump())
    return {"status": "ok", "email": req.email, "role": req.role}

@app.delete("/api/owner/team/{email}")
def remove_team_member(
    email: str,
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Remove a team member. Only works for manager/staff in the same tenant."""
    _owner_login_only(token_data)
    result = db.users.delete_one({
        "email": email,
        "tenant_id": token_data.tenant_id,
        "role": {"$in": ["manager", "staff"]},
    })
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Team member not found")
    return {"status": "ok"}


class ResetTeamPasswordRequest(BaseModel):
    new_password: Optional[str] = None  # if missing, server generates one


@app.post("/api/owner/team/{email}/reset-password")
def reset_team_member_password(
    email: str,
    req: ResetTeamPasswordRequest,
    token_data: TokenData = Depends(require_role(["business_owner"])),
):
    """Owner-side password reset for a manager/staff account in the same tenant.
    The owner can either supply a new password or let the server generate one;
    in both cases the plaintext is returned ONCE so the owner can share it.

    Plaintext is never stored — only the hash. There is no way to recover
    the previous password; this endpoint always sets a new one.
    """
    _owner_login_only(token_data)
    user = db.users.find_one({
        "email": email,
        "tenant_id": token_data.tenant_id,
        "role": {"$in": ["manager", "staff"]},
    })
    if not user:
        raise HTTPException(status_code=404, detail="Team member not found")

    new_pw = (req.new_password or "").strip()
    if not new_pw:
        # Auto-generated passwords must satisfy the same policy as typed ones —
        # otherwise the "convenient" path quietly becomes the weakest one.
        from services import password_policy
        new_pw = password_policy.generate()
    from services import password_policy as _pp
    _pp.assert_valid(new_pw)

    db.users.update_one(
        {"email": email, "tenant_id": token_data.tenant_id},
        {"$set": {"hashed_password": hash_password(new_pw)}},
    )
    return {"status": "ok", "email": email, "new_password": new_pw}


# ============================================================
# Lifetime Value (LTV) — per-cohort + per-tier breakdown
# ============================================================
@app.get("/api/owner/analytics/ltv-breakdown")
def get_ltv_breakdown(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    branch_id: Optional[str] = Query(None),
):
    """Customer Lifetime Value broken down by tier and acquisition cohort.

    LTV is the total revenue a customer is expected to generate over their
    relationship with you. We compute three views in one round-trip:

      1. Network LTV — total revenue / total customers  (overall benchmark)
      2. By tier     — VIP / Gold / Silver / Bronze averages so the owner can
                       see how much more a Gold is worth than a Bronze
      3. By cohort   — month-of-signup → average LTV; surfaces seasonal
                       acquisition cohorts that out-perform.

    Predictive LTV (12-month forward projection) is computed simply: average
    monthly spend × 12, scaled by tier-specific retention multipliers
    derived from observed repeat rates. It's directional, not actuarial.
    """
    q = _branch_customer_filter(token_data.tenant_id, branch_id)
    customers = list(db.customers.find(q))

    if not customers:
        return {
            "network": {"customers": 0, "avg_ltv": 0, "median_ltv": 0, "predicted_12mo": 0},
            "by_tier": [], "by_cohort": [], "top_decile_share_pct": 0,
        }

    now = datetime.now(timezone.utc)
    spends = []
    by_tier = {}
    by_cohort = {}
    months_active = []

    for c in customers:
        spend = float(c.get("total_amount_paid") or 0)
        spends.append(spend)
        tier = (c.get("tier") or "bronze").lower()
        by_tier.setdefault(tier, {"count": 0, "revenue": 0.0, "visits": 0})
        by_tier[tier]["count"] += 1
        by_tier[tier]["revenue"] += spend
        by_tier[tier]["visits"] += int(c.get("visits") or 0)

        created = c.get("created_at")
        if isinstance(created, datetime):
            cohort_key = created.strftime("%Y-%m")
            by_cohort.setdefault(cohort_key, {"count": 0, "revenue": 0.0})
            by_cohort[cohort_key]["count"] += 1
            by_cohort[cohort_key]["revenue"] += spend
            months = max((now - created).days / 30.4, 0.1)
            months_active.append(months)

    avg_months = sum(months_active) / len(months_active) if months_active else 1.0
    avg_ltv = round(sum(spends) / len(spends), 2)
    sorted_spends = sorted(spends)
    median_ltv = round(sorted_spends[len(sorted_spends) // 2], 2)

    # 12-month forward projection — monthly spend × 12 × retention factor.
    # The retention factor is the lifetime "active" share derived from
    # repeat-visit data, capped between 0.4 (very churny) and 1.0 (sticky).
    repeat = sum(1 for c in customers if int(c.get("visits") or 0) >= 2) / max(len(customers), 1)
    retention_factor = max(0.4, min(1.0, repeat))
    predicted_12mo = round((avg_ltv / max(avg_months, 1.0)) * 12 * retention_factor, 2)

    # By-tier rows, sorted high→low.
    TIER_ORDER = ["vip", "gold", "silver", "bronze"]
    tier_rows = []
    for t in TIER_ORDER:
        if t in by_tier:
            row = by_tier[t]
            tier_rows.append({
                "tier": t,
                "customers": row["count"],
                "total_revenue": round(row["revenue"], 2),
                "avg_ltv": round(row["revenue"] / row["count"], 2) if row["count"] else 0,
                "avg_visits": round(row["visits"] / row["count"], 1) if row["count"] else 0,
                "share_pct": round((row["revenue"] / max(sum(spends), 1)) * 100, 1),
            })

    # By cohort, last 12 months.
    cohort_rows = sorted(
        [
            {
                "cohort": k,
                "customers": v["count"],
                "total_revenue": round(v["revenue"], 2),
                "avg_ltv": round(v["revenue"] / v["count"], 2) if v["count"] else 0,
            }
            for k, v in by_cohort.items()
        ],
        key=lambda r: r["cohort"],
    )[-12:]

    # Top-decile concentration — what % of revenue comes from the top 10%
    # of customers? Classic loyalty-program metric.
    n = len(spends)
    top10_count = max(1, n // 10)
    top10_share = (sum(sorted(spends, reverse=True)[:top10_count]) / max(sum(spends), 1)) * 100

    return {
        "network": {
            "customers": n,
            "avg_ltv": avg_ltv,
            "median_ltv": median_ltv,
            "avg_months_active": round(avg_months, 1),
            "predicted_12mo": predicted_12mo,
            "repeat_rate_pct": round(repeat * 100, 1),
        },
        "by_tier": tier_rows,
        "by_cohort": cohort_rows,
        "top_decile_share_pct": round(top10_share, 1),
    }


# ============================================================
# Smart Alerts — unified severity-ranked feed
# ============================================================
ALERT_READERS = ["business_owner", "administrateur", "manager"]



# The bell's links for alerts that carry a bare path or a {href, label}.
_ALERT_LABELS = (("/dashboard/automations?tab=pending", "Valider les envois"),
                 ("/dashboard/automations", "Voir et valider"),
                 ("/dashboard/ai-assistant", "Voir le plan"),
                 ("/dashboard/campaigns/reports", "Voir le rapport"),
                 ("/dashboard/aide", "Voir la demande"))


def _alert_actions(action) -> list:
    if isinstance(action, dict) and action.get("href"):
        return [{"kind": "open", "label": action.get("label") or "Voir", "href": action["href"]}]
    if isinstance(action, str) and action:
        label = next((l for p, l in _ALERT_LABELS if action.startswith(p)), "Voir")
        return [{"kind": "open", "label": label, "href": action}]
    return []


@app.get("/api/owner/insights/alerts")
def get_proactive_alerts(
    request: Request = None,
    token_data: TokenData = Depends(require_role(ALERT_READERS, partial_ok=True)),
    branch_id: Optional[str] = Query(None),
    with_copilot: bool = True,
):
    """Auto-detected business situations the owner should know about.

    Each alert has: id, severity (critical | warning | info | win),
    title, body, metric (the number that triggered it), and action
    (a deep-link the UI can offer as a CTA).

    The clients' alerts (user, 2026-10-03), in French, each with its links
    (`actions`: the clients' list, the composer written for them; `href`:
    what clicking the alert opens):
      - « N habitués décrochent »: regulars silent for over twice their
        rhythm (clients_page.is_at_risk) — warning, critical from 10.
      - « Votre meilleur client n'est pas venu depuis N jours »: the biggest
        spender, silent 30 days or more — warning.
      - FidClic IA « a repéré » (features/brain_detectors), each from 3
        clients: « habitués en retard » (warning), « pas revenus après leur
        1ère visite » (info, replaces « venus une seule fois »), « viennent
        moins souvent » (info).
    Then what waits for the owner's OK: Autopilot, the Copilote's plan, the
    monthly report. (Repeat rate, VIP spend, « reactivated » and birthdays
    were dropped: wrong formulas, or nothing to do.)
    """
    from features import store_scope as _S
    tid = token_data.tenant_id
    now = datetime.now(timezone.utc)
    p30 = now - timedelta(days=30)
    p60 = now - timedelta(days=60)

    # The establishment asked for (or chosen in the menu), never one this
    # account does not cover (features/store_scope.py).
    scope = _S.resolve(token_data, request, requested=branch_id if isinstance(branch_id, str) else None)
    cust_q = {"tenant_id": tid, "deleted_at": {"$exists": False}}
    mine = _S.customer_ids(scope)
    if mine is not None:
        cust_q["id"] = {"$in": list(mine)}
    customers = list(db.customers.find(cust_q))
    total = len(customers)
    if total == 0:
        return {"alerts": [], "counts_by_severity": {"critical": 0, "warning": 0, "info": 0, "win": 0}}

    alerts = []

    def push(sev, _id, title, body, metric=None, action=None, actions=None):
        actions = actions or _alert_actions(action)
        alerts.append({
            "id": _id, "severity": sev, "title": title, "body": body,
            "metric": metric, "action": action, "actions": actions,
            # Clicking the alert itself opens its first link.
            "href": actions[0]["href"] if actions else None,
            "ts": now.isoformat(),
        })

    # --- The clients' alerts (user, 2026-10-03). Each one names its clients
    # with the SAME definition as the Clients list and Insights
    # (features/clients_page.py), and carries its two links: the list of
    # exactly those clients, and the composer already written for them. An
    # alert about one establishment keeps it in both links (?store=).
    from features import clients_page as _CP
    _store = f"&store={branch_id}" if isinstance(branch_id, str) and branch_id else ""

    def _links(segment, template, see, send):
        return [{"kind": "customers", "label": see, "href": f"/dashboard/customers?segment={segment}{_store}"},
                {"kind": "campaign", "label": send, "href": f"/dashboard/campaigns?template={template}{_store}&from=alerte"}]

    def _s(n, one, many):
        return one if n == 1 else many

    # Habitués qui décrochent — regulars silent for over twice their rhythm.
    at_risk = [c for c in customers if _CP.is_at_risk(c, now)]
    if at_risk:
        n = len(at_risk)
        push("critical" if n >= 10 else "warning", "at_risk",
             f"{n} {_s(n, 'habitué décroche', 'habitués décrochent')}",
             f"{_s(n, 'Un client régulier', 'Des clients réguliers')} ({_CP.AT_RISK_MIN_VISITS} visites ou plus) "
             f"qui ne {_s(n, 'vient', 'viennent')} plus depuis plus de {_CP.AT_RISK_SILENT_DAYS} jours, soit plus "
             "de deux fois leur rythme habituel. Un message maintenant en fait revenir une bonne partie.",
             metric=str(n),
             actions=_links("at_risk", "a_risque", "Voir les clients", "Envoyer « On pense à vous »"))

    # Meilleur client silencieux — the biggest spender, not back for 30 days.
    top = _CP.top_silent(customers, now)
    if top:
        days = (now - _CP._aware(top.get("last_visit_date"))).days
        spent = float(top.get("total_amount_paid") or 0)
        push("warning", f"top_silent:{top.get('id')}",
             f"Votre meilleur client n'est pas venu depuis {days} jours",
             f"{top.get('name') or 'Votre meilleur client'} a dépensé {spent:,.0f} € chez vous".replace(",", "\u202f")
             + ". Un message personnel lui montre qu'il compte pour vous.",
             metric=f"{days}j",
             actions=[{"kind": "customers", "label": "Voir le client",
                       "href": f"/dashboard/customers?segment=client:{top.get('id')}{_store}"},
                      {"kind": "campaign", "label": "Lui écrire",
                       "href": f"/dashboard/campaigns?template=client:{top.get('id')}{_store}&from=alerte"}])

    # FidClic IA « a repéré » (features/brain_detectors, user 2026-10-25), from
    # 3 clients: the second-visit list replaces « venus une seule fois ».
    from features import brain_detectors as _BD
    for _d in _BD.detect(tid, customers, now):
        if not _d["bell"]:
            continue
        n = _d["count"]
        title = {"en_retard": f"{n} habitués sont en retard sur leur rythme",
                 "one_timers": f"{n} clients ne sont pas revenus après leur 1ère visite",
                 "moins_souvent": f"{n} habitués viennent moins souvent"}[_d["key"]]
        push("warning" if _d["key"] == "en_retard" else "info", _d["key"], title, _d["why"], metric=str(n),
             actions=_links(_d["key"], _d["template"], "Voir les clients", "Préparer le message"))

    # --- FidClic IA Autopilot: steps it prepared that are waiting for the OK.
    # The plan sends to the whole shop: it is the owner's, on the whole shop.
    try:
        from features.copilot import pending_alerts as _copilot_alerts
        _plan_alerts = (_copilot_alerts(tid, now)
                        if with_copilot and token_data.role == "business_owner" and scope.is_all else [])
        for _a in _plan_alerts:
            push(_a["severity"], _a["id"], _a["title"], _a["body"], _a.get("metric"), _a.get("action"))
    except Exception as _e:
        print(f"alerts: copilot hook failed (non-fatal): {_e}")
    # --- Autopilot: today's / this week's campaign waiting for the owner's OK.
    try:
        from features.autopilot import alerts as _autopilot_alerts
        from features.campaign_report import alerts as _report_alerts
        if with_copilot and token_data.role == "business_owner" and scope.is_all:
            for _a in _autopilot_alerts(tid, now) + _report_alerts(tid, now):
                push(_a["severity"], _a["id"], _a["title"], _a["body"], _a.get("metric"), _a.get("action"))
        elif with_copilot and token_data.role == "business_owner" and scope.single:
            for _a in _report_alerts(tid, now, scope.single):        # that store's own report (2026-12-25)
                push(_a["severity"], _a["id"], _a["title"], _a["body"], _a.get("metric"), _a.get("action"))
    except Exception as _e:
        print(f"alerts: autopilot hook failed (non-fatal): {_e}")

    # --- Sort: critical → warning → win → info
    severity_order = {"critical": 0, "warning": 1, "win": 2, "info": 3}
    # What waits for the owner's OK (Autopilot, the Copilote's plan) comes first in its severity.
    alerts.sort(key=lambda a: (severity_order.get(a["severity"], 99),
                               0 if str(a.get("id", "")).startswith(("autopilot:", "copilot:", "report:")) else 1))

    counts = {"critical": 0, "warning": 0, "info": 0, "win": 0}
    for a in alerts:
        counts[a["severity"]] = counts.get(a["severity"], 0) + 1

    return {"alerts": alerts, "counts_by_severity": counts}


@app.get("/api/owner/insights/alerts/multi-store")
def get_proactive_alerts_multi_store(
    request: Request = None,
    token_data: TokenData = Depends(require_role(ALERT_READERS, partial_ok=True)),
):
    """Per-shop alerts wrapper. For each branch under the tenant, calls the
    alert engine and tags each result with `branch_id` and `branch_name`.

    DESIGN CHANGE (user request): the previous "Toutes mes boutiques" /
    tenant-wide pass is removed. Every alert is now scoped to a specific
    branch. For 0–1-branch tenants we still run a single per-branch pass on
    that one branch (or a synthesised one) so single-shop owners aren't left
    with an empty bell.
    """
    from features import store_scope as _S
    tid = token_data.tenant_id
    branches = list(db.branches.find({"tenant_id": tid})) if 'branches' in db.list_collection_names() else []
    if not branches:
        tenant = db.tenants.find_one({"id": tid}) or {}
        branches = tenant.get("branches") or []
    # The bell follows the establishment menu: the chosen establishment, or
    # every establishment this account covers.
    scope = _S.resolve(token_data, request)
    wanted = set(scope.ids if scope.ids is not None else scope.all_ids)
    if branches:
        branches = [b for b in branches if b.get("id") in wanted]

    alerts_combined: list = []

    # Per-shop passes ONLY. No tenant-wide bucket.
    if branches:
        for b in branches:
            bid = b.get("id")
            bname = b.get("name") or "Boutique"
            if not bid:
                continue
            try:
                br_alerts = get_proactive_alerts(token_data=token_data, branch_id=bid, with_copilot=False)
                for a in br_alerts.get("alerts") or []:
                    alerts_combined.append({
                        **a,
                        "id": f"{bid}__{a.get('id')}",
                        "branch_id": bid,
                        "branch_name": bname,
                        "scope": "branch",
                    })
            except Exception:
                continue
    else:
        # Zero-branch tenant edge case: run alerts unscoped and label them
        # with the tenant's display name so the bell still says something
        # meaningful, but treat the result as a single-shop bucket.
        try:
            tenant_alerts = get_proactive_alerts(token_data=token_data, branch_id=None, with_copilot=False)
            tenant = db.tenants.find_one({"id": tid}) or {}
            label = tenant.get("name") or "Ma boutique"
            for a in tenant_alerts.get("alerts") or []:
                alerts_combined.append({
                    **a,
                    "id": f"shop__{a.get('id')}",
                    "branch_id": None,
                    "branch_name": label,
                    "scope": "branch",
                })
        except Exception:
            pass

    # FidClic IA's prepared steps concern the whole shop: said once, not per
    # branch, and only to the owner looking at the whole shop.
    if token_data.role == "business_owner" and scope.is_all:
        try:
            from features.copilot import pending_alerts as _copilot_alerts
            from features.autopilot import alerts as _autopilot_alerts
            from features.campaign_report import alerts as _report_alerts
            _t = datetime.now(timezone.utc)
            for _a in _copilot_alerts(tid, _t) + _autopilot_alerts(tid, _t) + _report_alerts(tid, _t):
                _acts = _alert_actions(_a.get("action"))
                alerts_combined.append({**_a, "metric": _a.get("metric"), "ts": _t.isoformat(),
                                        "actions": _acts, "href": _acts[0]["href"] if _acts else None,
                                        "branch_id": None, "branch_name": None, "scope": "shop"})
        except Exception as _e:
            print(f"alerts: copilot hook failed (non-fatal): {_e}")
    # The monthly campaign report is one per store: the owner on a store is
    # told about that store's (user, 2026-12-25).
    elif token_data.role == "business_owner" and scope.single:
        try:
            from features.campaign_report import alerts as _report_alerts
            _t = datetime.now(timezone.utc)
            _names = {b.get("id"): b.get("name") for b in branches}
            for _a in _report_alerts(tid, _t, scope.single):
                _acts = _alert_actions(_a.get("action"))
                alerts_combined.append({**_a, "metric": _a.get("metric"), "ts": _t.isoformat(),
                                        "actions": _acts, "href": _acts[0]["href"] if _acts else None,
                                        "branch_id": scope.single, "branch_name": _names.get(scope.single), "scope": "branch"})
        except Exception as _e:
            print(f"alerts: report hook failed (non-fatal): {_e}")

    # Automatisations send by themselves since the redesign (2026-10-11):
    # nothing waits for an OK, so no « à valider » alert any more.

    # A client deleted their card, or removed it from Apple Wallet (2026-10-09):
    # said once for the shop, newest first (features/card_status).
    try:
        from features import card_status as _CS
        alerts_combined.extend(_CS.bell_alerts(tid, ids=_S.customer_ids(scope)))
    except Exception as _e:
        print(f"alerts: card status hook failed (non-fatal): {_e}")

    # Sort by severity only.
    severity_order = {"critical": 0, "warning": 1, "win": 2, "info": 3}
    alerts_combined.sort(key=lambda a: (severity_order.get(a.get("severity"), 99),
                                        0 if str(a.get("id", "")).startswith(("autopilot:", "copilot:", "report:")) else 1))

    counts = {"critical": 0, "warning": 0, "info": 0, "win": 0}
    for a in alerts_combined:
        counts[a.get("severity", "info")] = counts.get(a.get("severity", "info"), 0) + 1

    return {
        "alerts": alerts_combined,
        "counts_by_severity": counts,
        "branches_covered": max(len(branches), 1),
    }


# ============================================================
# AI proactive suggestions — what should I do today?
# ============================================================
@app.get("/api/owner/ai/suggestions")
def get_ai_suggestions(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    branch_id: Optional[str] = Query(None),
):
    """Auto-generated 'what should I do today' recommendations.

    Each suggestion has: title, why (the data behind it), action (a draft
    campaign with name + body that the composer can pre-fill), and an
    audience filter (the segment the suggestion targets).

    These are deterministic rules over the customer + visit data — not an
    LLM call — so they're free, fast, and give the same answer twice in a
    row. The user can hit "Open in composer" to take any suggestion and
    edit it before sending.
    """
    tid = token_data.tenant_id
    now = datetime.now(timezone.utc)

    cust_q = _branch_customer_filter(tid, branch_id)
    customers = list(db.customers.find(cust_q))

    suggestions = []
    tenant_doc = db.tenants.find_one({"id": tid}) or {}
    biz_name = tenant_doc.get("name") or "notre équipe"

    # ---- 1. Re-engage about-to-lose customers
    about_to_lose = [
        c for c in customers
        if isinstance(c.get("last_visit_date"), datetime)
        and 14 <= (now - c["last_visit_date"]).days <= 29
        and int(c.get("visits") or 0) >= 2
    ]
    if len(about_to_lose) >= 5:
        suggestions.append({
            "id": "reactivate_about_to_lose",
            "icon": "🔁",
            "title": f"Win back {len(about_to_lose)} slipping customers",
            "why": f"{len(about_to_lose)} regulars are 14–29 days past their last visit. A reminder before day 30 catches most of them; after, it costs 5× more.",
            "audience_count": len(about_to_lose),
            "filter": {"inactive_days_min": 14, "inactive_days_max": 29, "min_visits": 2},
            "draft": {
                "name": f"Vous nous manquez chez {biz_name}",
                "body": f"Bonjour {{first_name}},\n\nÇa fait un petit moment ! Pour vous remercier de votre fidélité, profitez de -15% sur votre prochaine visite chez {{business_name}}. À très bientôt !",
                "source": "push",
            },
        })

    # ---- 2. VIP thank-you
    vips = [c for c in customers if (c.get("tier") or "").lower() == "vip"]
    if len(vips) >= 3:
        suggestions.append({
            "id": "vip_thank_you",
            "icon": "👑",
            "title": f"Reward your {len(vips)} VIPs",
            "why": "Your VIP cohort drives most of your revenue. A surprise gesture (no minimum, no expiry) compounds loyalty for the next year.",
            "audience_count": len(vips),
            "filter": {"tier": "vip"},
            "draft": {
                "name": "Un petit merci, juste pour vous",
                "body": f"Bonjour {{first_name}},\n\nVous êtes l'un de nos meilleurs clients chez {{business_name}}. Un dessert offert à votre prochaine visite — sans condition. Merci d'être là.",
                "source": "push",
            },
        })

    # ---- 3. Birthday push for this month
    cur_month = now.strftime("%m")
    birthdays = [c for c in customers if (c.get("birthday") or "").startswith(cur_month + "-")]
    if len(birthdays) >= 3:
        suggestions.append({
            "id": "birthday_offer",
            "icon": "🎂",
            "title": f"Birthday offer for {len(birthdays)} customers",
            "why": "Birthday emails see ~3× the open rate of generic campaigns. Schedule on the 1st of the month so customers receive it close to their day.",
            "audience_count": len(birthdays),
            "filter": {"has_birthday_this_month": True},
            "draft": {
                "name": "Joyeux anniversaire, {first_name} !",
                "body": f"Joyeux anniversaire {{first_name}} ! Pour fêter ça avec vous, un café offert à votre prochaine visite chez {{business_name}}. À très vite !",
                "source": "push",
            },
        })

    # ---- 4. Welcome new customers
    new_recent = [
        c for c in customers
        if isinstance(c.get("created_at"), datetime)
        and (now - c["created_at"]).days <= 7
        and int(c.get("visits") or 0) <= 1
    ]
    if len(new_recent) >= 5:
        suggestions.append({
            "id": "welcome_new",
            "icon": "👋",
            "title": f"Welcome {len(new_recent)} new sign-ups",
            "why": f"{len(new_recent)} customers signed up in the last 7 days but haven't returned yet. The first follow-up doubles second-visit conversion.",
            "audience_count": len(new_recent),
            "filter": {"created_within_days": 7, "max_visits": 1},
            "draft": {
                "name": "Bienvenue chez {business_name} !",
                "body": f"Bonjour {{first_name}},\n\nMerci de nous avoir rejoints. À votre prochaine visite, votre boisson est offerte. On a hâte de vous revoir !",
                "source": "push",
            },
        })

    # ---- 5. Quiet weekday lift
    weekday_quiet_threshold = 8
    # Visits over the last 30 days, grouped by ISO weekday (Mon=0).
    visits_recent = list(db.visits.find({
        "tenant_id": tid,
        "created_at": {"$gte": now - timedelta(days=30)},
    }))
    by_weekday = {i: 0 for i in range(7)}
    for v in visits_recent:
        ts = v.get("created_at")
        if isinstance(ts, datetime):
            by_weekday[_paris_time(ts).weekday()] += 1
    if visits_recent:
        avg = sum(by_weekday.values()) / 7
        quietest_day = min(range(7), key=lambda d: by_weekday[d])
        if by_weekday[quietest_day] < avg * 0.6 and avg >= weekday_quiet_threshold:
            day_label = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"][quietest_day]
            suggestions.append({
                "id": "quiet_weekday_lift",
                "icon": "📅",
                "title": f"Lift {day_label.title()} traffic",
                "why": f"{day_label.title()} averages {by_weekday[quietest_day]} visits vs ~{avg:.0f} on other days. A weekday-only offer can level the curve and free up your weekend.",
                "audience_count": len(customers),
                "filter": {},
                "draft": {
                    "name": f"Spécial {day_label.title()} — 20%",
                    "body": f"Bonjour {{first_name}},\n\nTous les {day_label}s, profitez de -20% sur place chez {{business_name}}. Une bonne raison de commencer la semaine en douceur.",
                    "source": "push",
                },
            })

    return {"suggestions": suggestions, "generated_at": now.isoformat()}


# --- Feature 10: Monthly report ------------------------------
@app.get("/api/owner/monthly-report")
def get_monthly_report(
    month: Optional[str] = None,  # "YYYY-MM"; defaults to last month
    token_data: TokenData = Depends(require_role(["business_owner", "manager"]))
):
    """Month-end rollup: customers, visits, revenue, top campaigns, new customers, tier shifts."""
    tid = token_data.tenant_id
    now = datetime.now(timezone.utc)

    if month:
        try:
            year, mo = [int(x) for x in month.split("-")]
            start = datetime(year, mo, 1, tzinfo=timezone.utc)
        except (ValueError, IndexError):
            raise HTTPException(status_code=400, detail="month must be YYYY-MM")
    else:
        # Last complete month
        first_this = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start = (first_this - timedelta(days=1)).replace(day=1)

    end = (start + timedelta(days=32)).replace(day=1)
    next_month = (end + timedelta(days=32)).replace(day=1)

    visits_this = list(db.visits.find({
        "tenant_id": tid,
        "created_at": {"$gte": start, "$lt": end},
    }))
    visits_prev_start = (start - timedelta(days=1)).replace(day=1)
    visits_prev_count = db.visits.count_documents({
        "tenant_id": tid,
        "created_at": {"$gte": visits_prev_start, "$lt": start},
    })

    new_customers = db.customers.count_documents({
        "tenant_id": tid,
        "created_at": {"$gte": start, "$lt": end},
    })
    new_customers_prev = db.customers.count_documents({
        "tenant_id": tid,
        "created_at": {"$gte": visits_prev_start, "$lt": start},
    })

    revenue = round(sum(v.get("amount_paid", 0) for v in visits_this), 2)

    # Campaigns sent this month
    camps = list(db.campaigns.find({
        "tenant_id": tid,
        "sent_at": {"$gte": start, "$lt": end},
    }))
    camp_out = [
        {
            "name": c.get("name"),
            "targeted": c.get("targeted_count", 0),
            "delivered": c.get("delivered_count", 0),
            "opens": c.get("opens", 0),
            "visits_from": c.get("visits_from_campaign", 0),
            "clicks": c.get("offer_clicks", 0),
        }
        for c in camps
    ]

    def delta_pct(cur, prev):
        if not prev:
            return None
        return round((cur - prev) / prev * 100, 1)

    return {
        "month": start.strftime("%Y-%m"),
        "month_label": start.strftime("%B %Y"),
        "totals": {
            "visits": len(visits_this),
            "visits_delta_pct": delta_pct(len(visits_this), visits_prev_count),
            "new_customers": new_customers,
            "new_customers_delta_pct": delta_pct(new_customers, new_customers_prev),
            "revenue": revenue,
            "avg_basket": round(revenue / len(visits_this), 2) if visits_this else 0,
        },
        "campaigns": camp_out,
        "campaign_count": len(camps),
    }


# --- Feature 11: Offer click / push dismiss tracking ---------
@app.post("/api/campaigns/{campaign_id}/track-click")
def track_offer_click(campaign_id: str, customer_id: Optional[str] = None):
    """Called by wallet card / email when a recipient clicks the offer link."""
    camp = db.campaigns.find_one({"id": campaign_id}, {"_id": 0, "id": 1, "tenant_id": 1, "recipient_ids": 1})
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    # Only a client the campaign was sent to counts (audit 2026-12-21: anyone
    # could push a campaign's clicks from 0 to 30 with no login). Every one of
    # their clicks counts, and each client's own count is kept (user,
    # 2026-12-23: « ek client ne ek campaign pe kitne clicks kiye ye bhi pta
    # hona chahiye ») — the answer is the same either way, so nothing tells a
    # stranger which ids are real.
    if not customer_id or customer_id not in set(camp.get("recipient_ids") or []):
        return {"status": "ok"}
    now = datetime.now(timezone.utc)
    mine = db.campaign_clicks.find_one_and_update(
        {"campaign_id": campaign_id, "customer_id": customer_id},
        {"$inc": {"clicks": 1}, "$set": {"last_at": now},
         "$setOnInsert": {"tenant_id": camp.get("tenant_id"), "first_at": now}},
        upsert=True, return_document=pymongo.ReturnDocument.AFTER, projection={"_id": 0, "clicks": 1})
    update = {"$inc": {"offer_clicks": 1}}
    if int((mine or {}).get("clicks") or 0) <= 1:          # this client's first click on it
        update["$addToSet"] = {"click_customer_ids": customer_id}
        update["$inc"]["offer_clicks_unique"] = 1
    db.campaigns.update_one({"id": campaign_id}, update)
    return {"status": "ok"}

@app.post("/api/campaigns/{campaign_id}/track-dismiss")
def track_push_dismiss(campaign_id: str):
    """Called by the wallet card when user dismisses a push without opening."""
    db.campaigns.update_one({"id": campaign_id}, {"$inc": {"push_dismissals": 1}})
    return {"status": "ok"}


# ========================================================================
# NEW FEATURES (this batch): VIP tier · reward redemption · birthdays ·
# per-customer visit history · time-of-day segments · proximity push ·
# saved segments
# ========================================================================

# ========================================================================
# REVIEWS — ratings, sentiment, topic clustering
# ========================================================================
#
# Customers rate a visit on a 1–10 scale and optionally leave free text.
# On submit we run a lexicon-based sentiment scorer + topic classifier over
# the text. Both are deterministic and self-contained so the numbers are
# reproducible and don't depend on an external API.
#
# Sentiment lexicon: positive/negative words in FR + EN, with very basic
# negation handling ("pas bon" = negative). Not perfect but robust and
# much better than pure rating-only analysis.
#
# Topic classifier: keyword sets for 5 recurring themes — service speed,
# cleanliness, staff friendliness, price, wait time. A review mentioning a
# keyword in a topic's set is flagged as on-topic with a confidence score
# proportional to how many of the set appeared.
#

_REVIEW_POS_WORDS = {
    # FR
    "bon", "bonne", "bien", "excellent", "excellente", "super", "génial", "genial",
    "génialissime", "parfait", "parfaite", "top", "magnifique", "délicieux", "delicieux",
    "savoureux", "savoureuse", "savoureuses", "recommande", "rapide", "rapidement",
    "propre", "accueillant", "accueillante", "sympathique", "sympa", "aimable",
    "poli", "polie", "souriant", "souriante", "chaleureux", "chaleureuse",
    "attentif", "attentionné", "professionnel", "professionnelle",
    "qualité", "qualite", "agréable", "agreable", "merci", "adore", "adorable",
    "fidèle", "fidele", "heureux", "heureuse", "satisfait", "satisfaite",
    "frais", "fraîche", "fraiche", "copieux", "abordable", "raisonnable",
    "belle", "beau",
    # EN
    "good", "great", "excellent", "amazing", "awesome", "lovely", "wonderful",
    "fantastic", "perfect", "clean", "fast", "quick", "friendly", "kind",
    "helpful", "smiling", "polite", "professional", "fresh", "delicious",
    "tasty", "recommend", "best", "love", "loved", "nice", "happy",
    "affordable", "cheap", "fair", "quality", "thanks", "thank",
}

_REVIEW_NEG_WORDS = {
    # FR
    "mauvais", "mauvaise", "horrible", "nul", "nulle", "décevant", "decevant",
    "déçu", "decue", "déçue", "lent", "lente", "lentement", "attendre",
    "attente", "file", "queue", "long", "longue", "sale", "sales", "saleté",
    "salete", "dégoûtant", "degoutant", "froid", "froide", "cher", "chère",
    "chere", "ruineux", "arrogant", "impoli", "malpoli", "désagréable",
    "desagreable", "bruyant", "bondé", "bonde", "bordélique", "chaotique",
    "indifférent", "indifferent", "pire", "affreux", "affreuse", "infect",
    "trop", "beaucoup",
    # EN
    "bad", "terrible", "awful", "worst", "horrible", "slow", "late", "cold",
    "rude", "dirty", "filthy", "expensive", "overpriced", "crowded", "noisy",
    "wait", "waited", "waiting", "queue", "disappointed", "disappointing",
    "mediocre", "stale", "wrong", "unfriendly", "unhappy", "hate", "never",
}

# Topic → keyword set. We strip accents when matching so "délai" / "delai" both hit.
_REVIEW_TOPICS = {
    "speed": {
        "rapide", "rapidement", "vite", "express", "fast", "quick", "prompt", "speedy",
        "lent", "lente", "long", "longue", "slow", "retard", "tardif", "delayed",
    },
    "cleanliness": {
        "propre", "propreté", "proprete", "clean", "cleanliness", "impeccable",
        "hygiène", "hygiene", "sale", "dirty", "filthy", "poussière", "poussiere",
    },
    "staff": {
        "accueil", "accueillant", "accueillante", "personnel", "équipe", "equipe",
        "staff", "serveur", "serveuse", "caissier", "caissière", "caissiere",
        "friendly", "kind", "polite", "rude", "impoli", "sympathique", "sympa",
        "arrogant", "souriant", "souriante", "smile", "smiling", "helpful",
    },
    "price": {
        "prix", "cher", "chère", "chere", "coûteux", "couteux", "abordable",
        "price", "pricing", "expensive", "cheap", "overpriced", "affordable",
        "value", "cost", "budget", "raisonnable",
    },
    "wait_time": {
        "attente", "attendre", "attendu", "attendue", "queue", "file", "patience",
        "wait", "waiting", "waited", "line", "délai", "delai",
    },
}

def _strip_accents(s: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")

def _detect_language(text: str) -> Optional[str]:
    """Very lightweight FR/EN detector based on stop words."""
    if not text: return None
    t = " " + text.lower() + " "
    fr = sum(1 for w in (" le ", " la ", " les ", " un ", " une ", " et ", " est ", " j'ai ", " très ", " pas ") if w in t)
    en = sum(1 for w in (" the ", " a ", " and ", " is ", " was ", " very ", " not ", " i ") if w in t)
    if fr == 0 and en == 0: return None
    return "fr" if fr >= en else "en"

def _plain(value):
    """A parameter's real value, whatever FastAPI left behind.

    A handler declared with `x: Optional[int] = Query(None)` receives a Query
    object, not None, when it is called outside a request. Every endpoint in
    here is plain Python that other modules and the tests do call directly, so
    the defaults have to be unwrapped before they are compared or cast.
    """
    from fastapi.params import Query as _Q, Path as _P, Body as _B
    if isinstance(value, (_Q, _P, _B)):
        default = getattr(value, "default", None)
        return None if default is ... else default
    return value


def analyze_review_text(text: str, rating: int) -> Dict[str, Any]:
    """Run sentiment + topic extraction on a review. Deterministic and fast.

    Returns {sentiment, sentiment_score, topics, topic_scores, language}.
    Rating is used as a tie-breaker when the text is empty or evenly split.
    """
    clean = (text or "").strip()
    language = _detect_language(clean)
    if not clean:
        # No text → score purely from the numeric rating.
        if rating >= 8:   return {"sentiment": "positive", "sentiment_score": 0.6, "topics": [], "topic_scores": {}, "language": language}
        if rating <= 4:   return {"sentiment": "negative", "sentiment_score": -0.6, "topics": [], "topic_scores": {}, "language": language}
        return {"sentiment": "neutral", "sentiment_score": 0.0, "topics": [], "topic_scores": {}, "language": language}

    import re
    # Tokenise, lowercase, strip accents + punctuation.
    flat = _strip_accents(clean.lower())
    tokens = re.findall(r"[a-zàâäéèêëîïôöùûüç']+", clean.lower())
    tokens_flat = [_strip_accents(t) for t in tokens]

    pos_set = {_strip_accents(w) for w in _REVIEW_POS_WORDS}
    neg_set = {_strip_accents(w) for w in _REVIEW_NEG_WORDS}
    negators = {"pas", "ne", "n", "not", "never", "no", "aucun", "aucune", "jamais"}

    pos = neg = 0
    for i, tok in enumerate(tokens_flat):
        flipped = i > 0 and tokens_flat[i - 1] in negators
        if tok in pos_set:
            if flipped: neg += 1
            else: pos += 1
        elif tok in neg_set:
            if flipped: pos += 1
            else: neg += 1

    # Score blends text signal with the numeric rating (rating is a strong prior).
    total = pos + neg
    text_score = ((pos - neg) / total) if total else 0.0
    rating_score = (rating - 5.5) / 4.5        # maps 1..10 onto ~-1..+1
    # Weighted average: text dominates when there's signal, rating anchors otherwise.
    if total >= 3:
        sentiment_score = round(0.7 * text_score + 0.3 * rating_score, 3)
    elif total >= 1:
        sentiment_score = round(0.5 * text_score + 0.5 * rating_score, 3)
    else:
        sentiment_score = round(rating_score, 3)
    if sentiment_score >= 0.15:    sentiment = "positive"
    elif sentiment_score <= -0.15: sentiment = "negative"
    else:                          sentiment = "neutral"

    # Topic classification.
    topics = []
    topic_scores = {}
    for topic, keywords in _REVIEW_TOPICS.items():
        kw_flat = {_strip_accents(k.lower()) for k in keywords}
        hits = sum(1 for tok in tokens_flat if tok in kw_flat)
        if hits > 0:
            # Confidence = hits normalised by total words, capped at 1.0
            conf = min(1.0, hits / max(3, len(tokens_flat) / 4))
            topics.append(topic)
            topic_scores[topic] = round(conf, 3)

    return {
        "sentiment": sentiment,
        "sentiment_score": sentiment_score,
        "topics": topics,
        "topic_scores": topic_scores,
        "language": language,
    }


class ReviewSubmit(BaseModel):
    customer_id: Optional[str] = None
    barcode_id: Optional[str] = None
    rating: int
    text: Optional[str] = ""
    visit_id: Optional[str] = None
    branch_id: Optional[str] = None


@app.post("/api/public/reviews")
def submit_review(req: ReviewSubmit, request: Request = None):
    """Customer-facing endpoint. Accepts either customer_id or barcode_id so
    the wallet card page can post a review without the customer being logged
    in. Rating must be 1..10; text is optional. Dedupes one review per visit.
    """
    if req.rating < 1 or req.rating > 10:
        raise HTTPException(status_code=400, detail="Rating must be between 1 and 10")
    if not req.customer_id and not req.barcode_id:
        raise HTTPException(status_code=400, detail="Provide customer_id or barcode_id")

    # Only the card's own phone (or the shop's login) may speak for a card
    # (2026-10-09) — whichever way the page names it. Named by customer id the
    # check used to be skipped, and the card page sends both (audit 2026-12-21).
    barcode = (req.barcode_id or "").strip().upper()
    if req.customer_id:
        by_id = db.customers.find_one({"id": req.customer_id}, {"_id": 0, "barcode_id": 1})
        if not by_id or not by_id.get("barcode_id"):
            raise HTTPException(status_code=403, detail="Cette carte ne peut pas laisser d'avis ici.")
        if barcode and barcode != str(by_id["barcode_id"]).upper():
            raise HTTPException(status_code=400, detail="Carte et client ne correspondent pas.")
        barcode = str(by_id["barcode_id"]).upper()
    cust = _card_customer(barcode, request)
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")

    # Dedupe: if a visit_id was supplied, only accept one review per visit.
    if req.visit_id:
        existing = db.reviews.find_one({
            "tenant_id": cust.get("tenant_id"),
            "customer_id": cust.get("id"),
            "visit_id": req.visit_id,
        })
        if existing:
            raise HTTPException(status_code=409, detail="You already rated this visit.")

    analysis = analyze_review_text(req.text or "", req.rating)
    review = Review(
        id=str(uuid.uuid4()),
        tenant_id=cust.get("tenant_id"),
        customer_id=cust.get("id"),
        branch_id=req.branch_id or cust.get("branch_id"),
        visit_id=req.visit_id,
        rating=int(req.rating),
        text=(req.text or "").strip()[:4000],
        sentiment=analysis["sentiment"],
        sentiment_score=analysis["sentiment_score"],
        topics=analysis["topics"],
        topic_scores=analysis["topic_scores"],
        language=analysis["language"],
    ).model_dump()
    db.reviews.insert_one(review)
    review.pop("_id", None)
    # Collectez plus d'avis clients (Insights): a SATISFIED customer is invited
    # to say so publicly, on the shop's Google profile. An unhappy one is not —
    # the shop hears from them privately, here, and that is the point.
    google_review_url = None
    try:
        from features.insights_page import google_invite_for
        google_review_url = google_invite_for(review.get("tenant_id"), review.get("rating"), review.get("customer_id"))
    except Exception as _e:
        print(f"review: google invite lookup failed (non-fatal): {_e}")
    return {"status": "ok", "review": review, "google_review_url": google_review_url}


def _compute_review_kpis(query: Dict[str, Any]) -> Dict[str, Any]:
    """Aggregate the 4 headline review KPIs + distribution + topic breakdown
    over whatever filter the caller passes in. Used by both owner and admin
    analytics so the numbers line up across dashboards.
    """
    now = datetime.now(timezone.utc)
    thirty_ago = now - timedelta(days=30)
    sixty_ago = now - timedelta(days=60)

    # One pass over the set — reviews are small & bounded (<< 100k per tenant).
    reviews = list(db.reviews.find(query))
    total = len(reviews)
    if total == 0:
        return {
            "total_reviews": 0,
            "average_rating": None,
            "rating_distribution": {str(i): 0 for i in range(1, 11)},
            "negative_review_rate_pct": 0.0,
            "sentiment_breakdown": {"positive": 0, "neutral": 0, "negative": 0},
            "sentiment_score": 0,
            "review_velocity": {"last_30d": 0, "prev_30d": 0, "delta_pct": 0.0},
            "topic_breakdown": [],
            "recent": [],
        }

    ratings = [int(r.get("rating", 0)) for r in reviews if r.get("rating")]
    avg = sum(ratings) / len(ratings) if ratings else 0
    dist = {str(i): 0 for i in range(1, 11)}
    for r in ratings:
        if 1 <= r <= 10:
            dist[str(r)] += 1

    # Negative review rate = % with rating ≤ 4/10 (equivalent to 1–2 / 5★).
    neg_count = sum(1 for r in ratings if r <= 4)
    negative_rate = (neg_count / total) * 100 if total else 0.0

    # Sentiment breakdown from pre-computed field — cheap.
    pos = sum(1 for r in reviews if r.get("sentiment") == "positive")
    neu = sum(1 for r in reviews if r.get("sentiment") == "neutral")
    neg = sum(1 for r in reviews if r.get("sentiment") == "negative")
    sent_score = round(((pos - neg) / total) * 100, 1) if total else 0

    # Review velocity — reviews in the last 30d vs the 30d before that.
    last30 = sum(1 for r in reviews if r.get("created_at") and r["created_at"] >= thirty_ago)
    prev30 = sum(1 for r in reviews if r.get("created_at") and sixty_ago <= r["created_at"] < thirty_ago)
    delta_pct = round(((last30 - prev30) / prev30) * 100, 1) if prev30 else (100.0 if last30 else 0.0)

    # Topic breakdown — count, avg rating, sentiment tilt per theme.
    topic_agg = {t: {"count": 0, "rating_sum": 0, "pos": 0, "neg": 0} for t in _REVIEW_TOPICS.keys()}
    for r in reviews:
        rating_val = int(r.get("rating", 0) or 0)
        sentiment_val = r.get("sentiment", "neutral")
        for t in (r.get("topics") or []):
            if t not in topic_agg: continue
            topic_agg[t]["count"] += 1
            topic_agg[t]["rating_sum"] += rating_val
            if sentiment_val == "positive": topic_agg[t]["pos"] += 1
            elif sentiment_val == "negative": topic_agg[t]["neg"] += 1
    topic_breakdown = []
    for t, v in topic_agg.items():
        if v["count"] == 0: continue
        topic_breakdown.append({
            "topic": t,
            "count": v["count"],
            "mention_pct": round(v["count"] / total * 100, 1),
            "avg_rating": round(v["rating_sum"] / v["count"], 2),
            "positive_pct": round(v["pos"] / v["count"] * 100, 1),
            "negative_pct": round(v["neg"] / v["count"] * 100, 1),
        })
    topic_breakdown.sort(key=lambda x: -x["count"])

    # Recent review feed (last 10, newest first).
    recent_reviews = sorted(
        reviews,
        key=lambda r: r.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )[:10]
    recent = []
    for r in recent_reviews:
        recent.append({
            "id": r.get("id"),
            "rating": r.get("rating"),
            "text": r.get("text", ""),
            "sentiment": r.get("sentiment"),
            "topics": r.get("topics", []),
            "customer_id": r.get("customer_id"),
            "branch_id": r.get("branch_id"),
            "created_at": r.get("created_at"),
        })

    return {
        "total_reviews": total,
        "average_rating": round(avg, 2),
        "rating_distribution": dist,
        "negative_review_rate_pct": round(negative_rate, 1),
        "sentiment_breakdown": {"positive": pos, "neutral": neu, "negative": neg},
        "sentiment_score": sent_score,            # -100 to +100
        "review_velocity": {"last_30d": last30, "prev_30d": prev30, "delta_pct": delta_pct},
        "topic_breakdown": topic_breakdown,
        "recent": recent,
    }


@app.get("/api/owner/analytics/reviews")
def get_owner_review_analytics(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    branch_id: Optional[str] = Query(None),
):
    """Review KPIs for the logged-in owner's tenant."""
    q = {"tenant_id": token_data.tenant_id}
    if branch_id:
        q["branch_id"] = branch_id
    return _compute_review_kpis(q)


@app.get("/api/owner/reviews")
def list_owner_reviews(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    branch_id: Optional[str] = Query(None),
    sentiment: Optional[str] = Query(None),      # positive | neutral | negative
    topic: Optional[str] = Query(None),          # speed | cleanliness | ...
    min_rating: Optional[int] = Query(None),
    max_rating: Optional[int] = Query(None),
    limit: int = Query(100),
):
    """List raw reviews with filters for a "manage reviews" view."""
    # Unwrap the Query defaults. FastAPI substitutes real values when it calls
    # this, but anything calling it directly — a test, another module — would
    # otherwise receive Query objects, and `min_rating is not None` would be
    # true for a filter nobody asked for.
    branch_id, sentiment, topic = _plain(branch_id), _plain(sentiment), _plain(topic)
    min_rating, max_rating = _plain(min_rating), _plain(max_rating)
    limit = _plain(limit) or 100

    q = {"tenant_id": token_data.tenant_id}
    if branch_id: q["branch_id"] = branch_id
    if sentiment: q["sentiment"] = sentiment
    if topic:     q["topics"] = topic
    if min_rating is not None: q.setdefault("rating", {})["$gte"] = int(min_rating)
    if max_rating is not None: q.setdefault("rating", {})["$lte"] = int(max_rating)
    rows = list(
        db.reviews.find(q).sort("created_at", -1).limit(max(1, min(int(limit), 500)))
    )
    for r in rows:
        r.pop("_id", None)
        # Attach the customer name for the UI.
        c = db.customers.find_one({"id": r.get("customer_id")}, {"name": 1, "tier": 1})
        if c:
            r["customer_name"] = c.get("name", "")
            r["customer_tier"] = c.get("tier", "bronze")
    return {"reviews": rows, "count": len(rows)}


@app.get("/api/admin/analytics/reviews")
def get_admin_review_analytics(
    token_data: TokenData = Depends(require_admin("analytics")),
    tenant_id: Optional[str] = Query(None),
):
    """Global review KPIs across all tenants + per-tenant leaderboard.
    Filter to a single tenant by passing ?tenant_id=..."""
    q = {}
    if tenant_id:
        q["tenant_id"] = tenant_id
    kpis = _compute_review_kpis(q)

    # Per-tenant leaderboard (top + bottom by average rating, min 3 reviews).
    leaderboard = []
    for row in db.reviews.aggregate([
        {"$group": {
            "_id": "$tenant_id",
            "count": {"$sum": 1},
            "avg": {"$avg": "$rating"},
            "negative": {"$sum": {"$cond": [{"$lte": ["$rating", 4]}, 1, 0]}},
        }},
        {"$match": {"count": {"$gte": 3}}},
        {"$sort": {"avg": -1}},
    ]):
        t = db.tenants.find_one({"id": row["_id"]}, {"name": 1, "slug": 1}) or {}
        leaderboard.append({
            "tenant_id": row["_id"],
            "tenant_name": t.get("name", "(unknown)"),
            "slug": t.get("slug", ""),
            "review_count": row["count"],
            "average_rating": round(row["avg"], 2),
            "negative_count": row["negative"],
            "negative_rate_pct": round((row["negative"] / row["count"]) * 100, 1),
        })
    kpis["leaderboard"] = leaderboard
    return kpis


# --- Reward redemption: record the moment a filled card is cashed in ---------
class RedeemRewardRequest(BaseModel):
    barcode_id: Optional[str] = None
    customer_id: Optional[str] = None
    reward_name: Optional[str] = None       # e.g. "Free coffee", "10€ off"
    reward_value_eur: Optional[float] = None
    branch_id: Optional[str] = None
    notes: Optional[str] = None
    # A borne / website that locked the reward while the client pays (merchant
    # API « hold »); anyone else is refused until it is used, released or over.
    hold_id: Optional[str] = None


NEXT_VISIT_REFUSAL = "Récompense disponible à la prochaine visite."
HELD_REFUSAL = "Récompense réservée par une autre caisse (borne ou site)"


def _refuse_if_held(customer_id: str, hold_id: Optional[str]) -> None:
    """A reward held by someone else cannot be taken. The hold is a courtesy
    lock for the screen; what makes a reward usable once is the guarded write
    in _take_reward."""
    cur = (db.customers.find_one({"id": customer_id}, {"_id": 0, "reward_hold": 1}) or {}).get("reward_hold") or {}
    until = cur.get("until")
    if until is not None and until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    if not cur.get("id") or not until or until <= datetime.now(timezone.utc) or cur.get("id") == hold_id:
        return
    left = max(1, int((until - datetime.now(timezone.utc)).total_seconds()))
    wait = f"{left} s" if left < 120 else f"{left // 60} min"
    raise HTTPException(status_code=409, detail=f"{HELD_REFUSAL} — réessayez dans {wait}.")


def claimable_query(cust: dict) -> dict:
    """The waiting rewards that can be handed over now: not the one a card
    filled by the client's latest visit, until the next one. Rows from before
    this rule have no such mark and stay available."""
    return {"customer_id": cust["id"], "status": "pending",
            "$or": [{"available_after_visits": {"$exists": False}},
                    {"available_after_visits": {"$lt": int(cust.get("visits") or 0)}}]}


def _reward_earned_before(cust: dict, threshold: int, price: int, points_prog: bool) -> bool:
    """Was the card full, or the balance enough, BEFORE the latest scan? A
    reward is claimed at the visit after the one that earned it (user,
    2026-11-04: « agli visit pr reward claim kr sakega »). Clients not scanned
    since the rule have nothing marked, so what they hold counts as earned."""
    if points_prog and price > 0:
        return int(cust.get("points") or 0) - int(cust.get("points_last_earned") or 0) >= price
    on_card = int(cust.get("visits") or 0) - int(cust.get("visits_at_last_redemption") or 0)
    return on_card - int(cust.get("last_scan_units") or 0) >= threshold


def _refuse_reward(cust: dict, threshold: int, price: int, points_prog: bool) -> None:
    """Why this client has no reward to hand over right now."""
    if db.rewards_earned.count_documents({"customer_id": cust["id"], "status": "pending"}):
        raise HTTPException(status_code=400, detail=NEXT_VISIT_REFUSAL)
    # What counts is THIS card (and any full card waiting), not lifetime
    # visits: a card completed with paper stamps (2026-10-10) holds fewer
    # visits than its size.
    on_card = int(cust.get("visits") or 0) - int(cust.get("visits_at_last_redemption") or 0)
    if points_prog and price > 0:
        balance = int(cust.get("points") or 0)
        if balance >= price:
            raise HTTPException(status_code=400, detail=NEXT_VISIT_REFUSAL)
        raise HTTPException(
            status_code=400,
            detail=f"Il manque {price - balance} points avant d'échanger cette récompense.",
        )
    if on_card >= threshold:
        raise HTTPException(status_code=400, detail=NEXT_VISIT_REFUSAL)
    raise HTTPException(
        status_code=400,
        detail=f"Customer needs {threshold - on_card} more visit(s) before redeeming.",
    )


def _take_reward(cust: dict, threshold: int, price: int, points_prog: bool, when: datetime, by: Optional[str]) -> dict:
    """Take ONE reward off the client, or refuse. The check and the taking are
    one write, guarded by what was read: two tills pressing at once, one gets it
    and the other reads the client again and is told why not. A time between
    two visits is no protection here (user, 2026-11-04: several visits a day
    are real)."""
    sets = {"last_reward_redeemed_at": when, "updated_at": when}
    for _round in range(10):
        # A banked reward is claimed first: the customer completed a card earlier
        # and the counter already rolled over, so the fresh card's stamps must
        # survive this redemption.
        banked = db.rewards_earned.find_one_and_update(
            claimable_query(cust),
            {"$set": {"status": "redeemed", "redeemed_at": when, "staff_email": by}},
            sort=[("earned_at", 1)])
        if banked:
            db.customers.update_one({"id": cust["id"]}, {"$inc": {"rewards_redeemed_count": 1}, "$set": sets})
            return {"banked": banked["id"], "points": 0, "card": False}
        if not _reward_earned_before(cust, threshold, price, points_prog):
            _refuse_reward(cust, threshold, price, points_prog)
        if points_prog and price > 0:
            # The balance pays; `points_lifetime` does not move, so the palier the
            # client reached stays theirs (features/loyalty_card.tier_of).
            done = db.customers.update_one(
                {"id": cust["id"], "points": cust.get("points"), "points_last_earned": cust.get("points_last_earned")},
                {"$inc": {"points": -price, "rewards_redeemed_count": 1}, "$set": sets})
            if getattr(done, "modified_count", 0):
                return {"banked": None, "points": price, "card": False}
        else:
            # NO LONGER DECREMENT VISITS. Move the cycle marker forward by exactly
            # one full card (not to the current visit count) so a customer at 13
            # visits on a 10-visit card keeps the 3 stamps they have already earned.
            raw = cust.get("visits_at_last_redemption")
            done = db.customers.update_one(
                {"id": cust["id"], "visits_at_last_redemption": raw},
                {"$inc": {"rewards_redeemed_count": 1},
                 "$set": {**sets, "visits_at_last_redemption": int(raw or 0) + threshold}})
            if getattr(done, "modified_count", 0):
                return {"banked": None, "points": 0, "card": True}
        cust = db.customers.find_one({"id": cust["id"]}) or cust
    raise HTTPException(status_code=409, detail="Ce client vient de changer, réessayez.")


def _give_back_reward(customer_id: str, taken: dict, threshold: int) -> None:
    """The history could not be written: the reward was not given, the client
    keeps it."""
    inc: Dict[str, int] = {"rewards_redeemed_count": -1}
    if taken["banked"]:
        db.rewards_earned.update_one({"id": taken["banked"]}, {"$set": {"status": "pending"},
                                                               "$unset": {"redeemed_at": "", "staff_email": ""}})
    if taken["points"]:
        inc["points"] = taken["points"]
    if taken["card"]:
        inc["visits_at_last_redemption"] = -threshold
    db.customers.update_one({"id": customer_id}, {"$inc": inc})


@app.post("/api/owner/rewards/redeem")
def redeem_reward(
    req: RedeemRewardRequest,
    token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager", "staff"])),
):
    """Record that a customer cashed in their reward.

    Works from either barcode_id (staff typical flow) or customer_id.
    Emits an entry in db.rewards_redeemed for the KPI + history.

    IMPORTANT: lifetime `visits` is NEVER decremented. Previously this
    endpoint did `$inc: {visits: -threshold}` so a freshly-redeemed
    customer's stamp counter would reset to 0 visually — but it had a
    nasty side effect: it ALSO demoted their tier on the next scan
    (tier is computed from visits, so 10 → 0 → 1 lands them back in
    bronze even though they should still be silver).

    Fix: keep `visits` as a true lifetime counter, and track WHERE
    in the visit history the last redemption happened via
    `visits_at_last_redemption`. The wallet card derives stamps as
    `min(visits - visits_at_last_redemption, threshold)` so the card
    visually resets to 0/10 after redemption while the customer keeps
    every tier they've earned across their lifetime.
    """
    tid = token_data.tenant_id
    if not req.barcode_id and not req.customer_id:
        raise HTTPException(status_code=400, detail="Provide barcode_id or customer_id")
    q = {"tenant_id": tid}
    if req.customer_id:
        q["id"] = req.customer_id
    else:
        q["barcode_id"] = req.barcode_id
    cust = db.customers.find_one(q)
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")
    _SC.set_for_customer(cust)       # the reward of the client's home store

    # Threshold for a full card (so decrement matches the real card)
    card_tpl = db.card_templates.find_one({"tenant_id": tid}) or {}
    threshold = max(int(card_tpl.get("reward_threshold_stamps", 10)) *
                    int(card_tpl.get("visits_per_stamp", 1)), 1)
    # A points card buys its reward with points — which is what the pass has
    # always promised the customer (« {reward} dès N points »), even though
    # nothing used to charge for it. A stamp card fills a card, as before.
    from features import loyalty_card as _LCR
    points_prog = _LCR._is_points(_LCR._programme(card_tpl))
    price = max(int(card_tpl.get("reward_points") or 0), 0)

    reward = {
        "id": str(uuid.uuid4()),
        "tenant_id": tid,
        "customer_id": cust["id"],
        "customer_name": cust.get("name", ""),
        "reward_name": req.reward_name or "Reward",
        "reward_value_eur": req.reward_value_eur,
        "branch_id": req.branch_id or cust.get("branch_id"),
        "notes": req.notes or "",
        "redeemed_at": datetime.now(timezone.utc),
        "staff_email": getattr(token_data, "email", None),
    }
    _refuse_if_held(cust["id"], req.hold_id)
    taken = _take_reward(cust, threshold, price, points_prog, reward["redeemed_at"], reward["staff_email"])
    if req.hold_id:                          # the hold did its job: gone with the reward
        db.customers.update_one({"id": cust["id"], "reward_hold.id": req.hold_id}, {"$unset": {"reward_hold": ""}})
    # What it cost, for Historique (user, 2026-10-15: the points / tampons
    # column stayed empty on a reward): the balance on a points card, one
    # full card of tampons otherwise.
    if taken["points"]:
        reward["points_spent"] = taken["points"]
    else:
        reward["stamps_spent"] = max(int(card_tpl.get("reward_threshold_stamps", 10) or 10), 1)
    try:
        db.rewards_redeemed.insert_one(reward)
    except Exception:
        _give_back_reward(cust["id"], taken, threshold)
        raise
    refresh_wallet_pass(cust["id"])          # the meter resets — show it now
    reward.pop("_id", None)
    try:                                      # API & Intégrations: reward.redeemed
        from features.merchant_api import emit_customer
        emit_customer("reward.redeemed", token_data.tenant_id, cust["id"],
                      {"reward": {"name": reward.get("reward_name"), "value_eur": reward.get("reward_value_eur")}})
    except Exception as _e:
        print(f"redeem: webhook not sent (non-fatal): {_e}")
    return reward


@app.get("/api/owner/rewards/redeemed")
def list_redeemed_rewards(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    branch_id: Optional[str] = Query(None),
    days: Optional[int] = Query(None),
):
    """List recent reward redemptions (default: all; if `days` given, last N days)."""
    q = {"tenant_id": token_data.tenant_id}
    if branch_id:
        q["branch_id"] = branch_id
    if days and days > 0:
        q["redeemed_at"] = {"$gte": datetime.now(timezone.utc) - timedelta(days=days)}
    rows = list(db.rewards_redeemed.find(q).sort("redeemed_at", -1).limit(500))
    for r in rows:
        r.pop("_id", None)
    # Aggregate counters for KPI cards
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = today_start.replace(day=1)
    today_q = dict(q); today_q["redeemed_at"] = {"$gte": today_start}
    month_q = dict(q); month_q["redeemed_at"] = {"$gte": month_start}
    return {
        "redemptions": rows,
        "today_count": db.rewards_redeemed.count_documents(today_q),
        "month_count": db.rewards_redeemed.count_documents(month_q),
        "total_count": db.rewards_redeemed.count_documents(q),
    }


# --- Per-customer visit history ---------------------------------------
@app.get("/api/owner/customers/{customer_id}/visits")
def customer_visit_history(
    customer_id: str,
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    limit: int = Query(50),
):
    """Last N visits for one customer — date, amount, points, branch."""
    cust = db.customers.find_one({"id": customer_id, "tenant_id": token_data.tenant_id})
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")
    visits = list(
        db.visits.find({"tenant_id": token_data.tenant_id, "customer_id": customer_id})
        .sort("visit_time", -1)
        .limit(max(1, min(limit, 500)))
    )
    for v in visits:
        v.pop("_id", None)
    # Also include last redemptions so the Journey tab can show the full story.
    redemptions = list(
        db.rewards_redeemed.find({"tenant_id": token_data.tenant_id, "customer_id": customer_id})
        .sort("redeemed_at", -1)
        .limit(20)
    )
    for r in redemptions:
        r.pop("_id", None)
    return {
        "customer_id": customer_id,
        "visits": visits,
        "redemptions": redemptions,
        "total_visits": int(cust.get("visits", 0) or 0),
        "total_amount_paid": float(cust.get("total_amount_paid", 0) or 0),
    }


# --- Birthdays this month --------------------------------------------
@app.get("/api/owner/analytics/birthdays-this-month")
def birthdays_this_month(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    branch_id: Optional[str] = Query(None),
):
    """Customers whose birthday falls in the current calendar month."""
    now = datetime.now(timezone.utc)
    mm = now.strftime("%m")
    q = {"tenant_id": token_data.tenant_id, "birthday": {"$regex": f"^{mm}"}}
    if branch_id:
        q["branch_id"] = branch_id
    rows = list(db.customers.find(q).sort("birthday", 1))
    out = []
    for c in rows:
        bd = c.get("birthday") or ""
        # Compute days until birthday this month (for light sort hinting)
        try:
            day = int(bd.split("-")[1]) if "-" in bd else 0
        except Exception:
            day = 0
        out.append({
            "id": c.get("id"),
            "name": c.get("name", ""),
            "email": c.get("email", ""),
            "phone": c.get("phone", ""),
            "tier": c.get("tier", "bronze"),
            "birthday": bd,
            "day_of_month": day,
            "total_visits": c.get("visits", 0),
            "total_amount_paid": c.get("total_amount_paid", 0),
        })
    return {"count": len(out), "month": now.strftime("%B"), "customers": out}


# --- Real-time proximity push: fired when the wallet-card page pings --
class ProximityPingRequest(BaseModel):
    customer_id: str
    latitude: float
    longitude: float


def _haversine_meters(lat1, lng1, lat2, lng2) -> float:
    import math
    R = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlng / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


@app.post("/api/public/proximity-ping")
def proximity_ping(req: ProximityPingRequest):
    """Customer's wallet-card page calls this every time it's opened with GPS
    permission granted. If the customer is within the tenant's configured
    `geo_radius_meters` of a branch (or tenant address) AND their cooldown
    has elapsed, fire a fresh push notification. Otherwise no-op.

    Public endpoint intentionally — called from the customer's own device,
    before/after login matters less than the customer_id matching a real
    record. Each Géolocalisation automation keeps its own gap per client
    (« une fois tous les X jours », features/automations).
    """
    cust = db.customers.find_one({"id": req.customer_id})
    if not cust:
        return {"status": "ignored", "reason": "unknown customer"}
    tid = cust.get("tenant_id")
    tenant = db.tenants.find_one({"id": tid})
    if not tenant or not tenant.get("geo_enabled"):
        return {"status": "ignored", "reason": "geo disabled for tenant"}
    if not features_for(tenant).get("geo_proximity"):
        return {"status": "ignored", "reason": "geolocation not in the business's plan"}
    try:
        from features.privacy_page import geo_allowed          # Données & confidentialité
        if not geo_allowed(tenant["id"]):
            return {"status": "ignored", "reason": "geolocation switched off by the business"}
    except Exception:
        pass

    # VIP-only gate: when the super-admin has flipped `vip_geo_only` on for this
    # tenant, proximity pushes fire exclusively for VIP-tier customers. Anyone
    # else gets silently ignored — same as if geo were off for them.
    if tenant.get("vip_geo_only"):
        if (cust.get("tier") or "").lower() != "vip":
            return {"status": "ignored", "reason": "vip_only: customer not VIP"}

    # Nouvelle automatisation › Géolocalisation: its own address and rayon
    # (features/custom_rules, 2026-10-11) — checked before the shop's own zone
    custom_said = []
    try:
        from features import custom_rules as _CR
        custom_said = _CR.near(tid, cust, req.latitude, req.longitude)
    except Exception as exc:
        print(f"proximity: custom geolocation failed ({exc})")

    # The shop's establishments (features/geo_automation.anchors — the same
    # ids an automation's « établissements » use) and its one radius.
    from features import geo_automation as _GA
    radius_m = float(_GA.radius_of(tenant))
    nearest = None
    for a in _GA.anchors(tid):
        if a["lat"] is None:
            continue
        dist = _haversine_meters(req.latitude, req.longitude, a["lat"], a["lng"])
        if nearest is None or dist < nearest["distance_m"]:
            nearest = {**a, "distance_m": dist}

    if not nearest or nearest["distance_m"] > radius_m:
        if custom_said:
            # told here (a custom address, away from the shop): the Wallet pass
            # goes quiet for the same interval at once, not at the next tick
            try:
                _GA.refresh_one(db.customers.find_one({"id": cust["id"]}, {"_id": 0}) or cust)
            except Exception as exc:
                print(f"proximity: pass not refreshed ({exc})")
            return {"status": "sent", "title": custom_said[0]["title"], "body": custom_said[0]["body"],
                    "button_label": custom_said[0].get("button_label"), "button_url": custom_said[0].get("click_url")}
        return {"status": "out_of_range", "distance_m": (nearest["distance_m"] if nearest else None)}

    # The owner's map: this client was near the shop (rounded ~50 m, kept 30 days).
    try:
        _GA.record(tid, cust, nearest, req.latitude, req.longitude, nearest["distance_m"])
    except Exception as exc:
        print(f"proximity: detection not kept ({exc})")

    # In range — the shop's « Géolocalisation » automations speak (features/
    # automations, 2026-10-11): their words, button, targeting, hours, weather
    # and the gap per client (« une fois tous les X jours »).
    from features import automations as _AU
    said = [x for x in _AU.fire("geo", tid, cust, {"store": nearest.get("name") or "", "store_id": nearest.get("id"),
                                                     "distance_m": int(nearest["distance_m"])}) if x.get("title")]
    said = said or custom_said
    if not said:
        return {"status": "ignored", "reason": "no geolocation automation for this client"}
    db.push_notifications.update_one({"log_id": said[0]["id"]}, {"$set": {
        "branch_id": nearest.get("id"), "distance_m": int(nearest["distance_m"])}})
    # told here: the Wallet pass goes quiet for the same gap
    try:
        _GA.refresh_one(db.customers.find_one({"id": cust["id"]}, {"_id": 0}) or cust)
    except Exception as exc:
        print(f"proximity: pass not refreshed ({exc})")
    return {
        "status": "sent",
        "branch_id": nearest.get("id"),
        "distance_m": int(nearest["distance_m"]),
        "title": said[0]["title"],
        "body": said[0]["body"],
        "button_label": said[0].get("button_label"),
        "button_url": said[0].get("click_url"),
    }


# --- Saved segments: owners save their favourite filter combos ---------
class SavedSegmentRequest(BaseModel):
    name: str
    description: Optional[str] = None
    filters: Dict[str, Any]                 # UI-shape filters dict
    # alt type-based segment. The Clients page used to send its segment KEY
    # here (« loyal »): refused with a 422 that crashed the page (QA F01). A
    # key is now accepted and kept where the filters keep it.
    segment: Optional[Union[Dict[str, Any], str]] = None


@app.get("/api/owner/segments")
def list_saved_segments(token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager"], partial_ok=True))):
    rows = list(db.saved_segments.find({"tenant_id": token_data.tenant_id}).sort("created_at", -1))
    for r in rows:
        r.pop("_id", None)
    return {"segments": rows}


@app.post("/api/owner/segments")
def create_saved_segment(
    req: SavedSegmentRequest,
    # Saved filters (no data in them): every account of the Clients page may
    # keep its own; the owner may remove any, others only their own.
    token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager"], partial_ok=True)),
):
    if isinstance(req.segment, str) and req.segment and not (req.filters or {}).get("segment"):
        req.filters = {**(req.filters or {}), "segment": req.segment}
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": token_data.tenant_id,
        "name": req.name.strip()[:120] or "Unnamed segment",
        "description": (req.description or "").strip()[:500],
        "filters": req.filters or {},
        "segment": req.segment if isinstance(req.segment, dict) else None,
        "created_at": datetime.now(timezone.utc),
        "created_by": token_data.email,
    }
    db.saved_segments.insert_one(doc)
    doc.pop("_id", None)
    return doc


@app.delete("/api/owner/segments/{segment_id}")
def delete_saved_segment(
    segment_id: str,
    token_data: TokenData = Depends(require_role(["business_owner", "administrateur", "manager"], partial_ok=True)),
):
    q = {"id": segment_id, "tenant_id": token_data.tenant_id}
    from features import role_perms as _RP      # « Modifier » Segmentation: any segment (2026-10-22)
    if not _RP.may(token_data, "segmentation"):
        q["created_by"] = token_data.email
    res = db.saved_segments.delete_one(q)
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Segment not found")
    return {"status": "ok"}


# --- Feature 12: Active cards widget + upgrade prompt --------
@app.get("/api/owner/analytics/active-cards")
def get_active_cards(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    """How many pass_issued cards are active. Nudges an upgrade if close to plan limit."""
    tid = token_data.tenant_id
    tenant = db.tenants.find_one({"id": tid})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    active = db.customers.count_documents({"tenant_id": tid, "pass_issued": True})
    total = db.customers.count_documents({"tenant_id": tid})
    plan = tenant.get("plan", "basic")
    plan_cap = features_for(tenant).get("max_customers", 500)

    usage_pct = round(active / plan_cap * 100, 1) if plan_cap else 0
    near_limit = usage_pct >= 80

    # Suggest next plan up
    next_plan = NEXT_PLAN.get(plan)
    next_plan_cap = get_plan_features(next_plan).get("max_customers") if next_plan else None
    next_plan_price = (PLAN_PRICES.get(next_plan) or None) if next_plan else None     # None = sur devis

    return {
        "active_cards": active,
        "total_customers": total,
        "plan": plan,
        "plan_cap": plan_cap,
        "usage_pct": usage_pct,
        "near_limit": near_limit,
        "suggest_upgrade": near_limit and next_plan is not None,
        "next_plan": next_plan,
        "next_plan_cap": next_plan_cap,
        "next_plan_price": next_plan_price,
    }


# ============================================================
# ADMIN INSIGHTS — platform-wide rollup of the 12 insight features
# Used by the super-admin Insights page. Every number here is
# derived from the same collections the owner-side Insights page
# uses, guaranteeing consistency across the UI.
# ============================================================

@app.get("/api/admin/insights")
def get_admin_insights(token_data: TokenData = Depends(require_admin("insights"))):
    """Platform-wide Insights: churn, LTV, alerts, active cards, top performers.
    Single response so the admin Insights page renders with one round-trip on the
    frontend. All numbers come from the same aggregations Dashboard uses, so they
    match the global admin dashboard numbers.
    """
    now = datetime.now(timezone.utc)
    thirty = now - timedelta(days=30)
    sixty = now - timedelta(days=60)
    ninety = now - timedelta(days=90)

    tenants = list(db.tenants.find({"is_active": {"$ne": False}}))
    all_customers = list(db.customers.find({}))
    total_customers = len(all_customers)

    # --- Churn buckets across the whole platform ---
    def pct(n):
        return round((n / total_customers) * 100, 1) if total_customers else 0.0

    one_visit = sum(1 for c in all_customers if c.get("visits", 0) <= 1)
    inactive_30 = sum(1 for c in all_customers if c.get("last_visit_date") and c["last_visit_date"] < thirty)
    inactive_60 = sum(1 for c in all_customers if c.get("last_visit_date") and c["last_visit_date"] < sixty)
    churned_90 = sum(1 for c in all_customers if c.get("last_visit_date") and c["last_visit_date"] < ninety)

    # --- LTV across the platform ---
    spend_values = sorted(c.get("total_amount_paid", 0) for c in all_customers)
    ltv_avg = round(sum(spend_values) / len(spend_values), 2) if spend_values else 0
    ltv_median = round(spend_values[len(spend_values) // 2], 2) if spend_values else 0
    ltv_top10 = round(spend_values[int(len(spend_values) * 0.9)], 2) if len(spend_values) >= 10 else (spend_values[-1] if spend_values else 0)

    ltv_by_tier = {}
    for c in all_customers:
        tier = (c.get("tier") or "bronze").lower()
        ltv_by_tier.setdefault(tier, []).append(c.get("total_amount_paid", 0))
    ltv_by_tier_out = [
        {
            "tier": t,
            "count": len(vals),
            "average_ltv": round(sum(vals) / len(vals), 2) if vals else 0,
            "total_revenue": round(sum(vals), 2),
        }
        for t, vals in sorted(ltv_by_tier.items(), key=lambda kv: {"gold": 0, "silver": 1, "bronze": 2}.get(kv[0], 3))
    ]

    # --- Active wallet passes ---
    active_cards = sum(1 for c in all_customers if c.get("pass_issued"))

    # --- Per-tenant visit counts (ONE aggregation) ---
    visits_by_tenant = {
        d["_id"]: d["count"]
        for d in db.visits.aggregate([
            {"$group": {"_id": "$tenant_id", "count": {"$sum": 1}}}
        ])
    }
    total_visits = sum(visits_by_tenant.values())

    customers_by_tenant = {}
    for c in all_customers:
        customers_by_tenant.setdefault(c.get("tenant_id"), []).append(c)

    # Platform-level alerts
    alerts = []
    if inactive_30 >= 10:
        alerts.append({
            "level": "warning", "icon": "⚠️",
            "title": f"{inactive_30} clients inactifs depuis 30 jours sur toute la plateforme",
            "detail": "Encouragez vos commerçants à lancer une campagne de relance."
        })
    if one_visit >= 50:
        alerts.append({
            "level": "warning", "icon": "🚪",
            "title": f"{pct(one_visit)}% des clients ne reviennent pas après 1 visite",
            "detail": "Moyenne plateforme. Proposez un template de bienvenue aux commerces concernés."
        })

    # Top performers across the platform (by visits)
    perf = []
    for t in tenants:
        tid = t["id"]
        t_custs = customers_by_tenant.get(tid, [])
        rev = round(sum(c.get("total_amount_paid", 0) for c in t_custs), 2)
        perf.append({
            "id": tid,
            "name": t.get("name"),
            "plan": t.get("plan", "basic"),
            "customers": len(t_custs),
            "visits": visits_by_tenant.get(tid, 0),
            "revenue": rev,
        })
    top_performers = sorted(perf, key=lambda x: x["visits"], reverse=True)[:10]
    bottom_performers = sorted(
        [p for p in perf if p["customers"] > 0],
        key=lambda x: x["visits"],
    )[:10]

    # Sector distribution for reactivation templates
    sector_counts = {}
    for t in tenants:
        sector = t.get("sector") or "other"
        sector_counts[sector] = sector_counts.get(sector, 0) + 1

    return {
        "totals": {
            "tenants": len(tenants),
            "customers": total_customers,
            "visits": total_visits,
            "active_cards": active_cards,
        },
        "churn": {
            "one_visit_only": one_visit,
            "one_visit_only_pct": pct(one_visit),
            "inactive_30d": inactive_30,
            "inactive_30d_pct": pct(inactive_30),
            "inactive_60d": inactive_60,
            "inactive_60d_pct": pct(inactive_60),
            "churned_90d": churned_90,
            "churned_90d_pct": pct(churned_90),
        },
        "ltv": {
            "average_ltv": ltv_avg,
            "median_ltv": ltv_median,
            "top_10_pct_ltv": ltv_top10,
            "by_tier": ltv_by_tier_out,
        },
        "alerts": alerts,
        "top_performers": top_performers,
        "at_risk_performers": bottom_performers,
        "sector_distribution": [
            {"sector": k, "count": v}
            for k, v in sorted(sector_counts.items(), key=lambda kv: kv[1], reverse=True)
        ],
    }


# ============================================================
# FEATURE ROLLOUT (Apr 2026, part 2): the 8 gaps from the audit
# 1. Offre anniversaire automatique (birthday auto-send)
# 2. Niveau VIP atteint — tier-up push (wired in /owner/scan above)
# 3. Campagnes auto (scheduled + recurring)
# 4. Offres personnalisées (template vars — render_template())
# 5. "Il te reste 2 points pour une récompense" (wired in /owner/scan above)
# 6. Super-admin broadcast to all end-customers
# 7. Upgrade-plan request flow
# 8. Triggered campaigns framework (cron drains triggers + schedules)
# ============================================================

CRON_SECRET = os.environ.get("CRON_SECRET", "")


def _dispatch_campaign_to_customers(tenant: dict, name: str, content: str, customer_list: list, trigger_type: str = "manual"):
    """Shared dispatch helper used by cron triggers + scheduled sends. Creates a
    Campaign doc and a push_notification per customer, and emails when possible."""
    if not customer_list:
        return None
    tid = tenant.get("id")
    sender_name = tenant.get("campaign_sender_name") or tenant.get("name") or "FidClic"
    now = datetime.now(timezone.utc)
    delivered = 0
    from services import client_status as _CS
    customer_list = _CS.drop_paused(db, tenant.get("id"), customer_list)   # paused by the business
    # groupe témoin (user, 2026-10-25): the old recurring campaigns too
    camp_id = str(uuid.uuid4())
    from features import temoin as _T
    customer_list, held = _T.split(tid, customer_list, camp_id)
    from services import send_batch as _SB
    with _SB.batch(db, tid, [c["id"] for c in customer_list]):
        for part in _SB.chunks(customer_list):
            said = [(cust, render_template(name, cust, tenant), render_template(content, cust, tenant)) for cust in part]
            db.push_notifications.insert_many([{
                "customer_id": cust["id"],
                "tenant_id": tid,
                "title": rendered_subject,
                "body": rendered_body,
                "type": trigger_type,
                "sent_at": now,
                "temoin": bool(held),           # measured by a groupe témoin
            } for cust, rendered_subject, rendered_body in said])
            # Scheduled sends and the daily cron triggers run through here — they
            # were on the dead email path too, so a scheduled campaign wrote a card
            # row and reached nobody.
            for cust, rendered_subject, rendered_body in said:
                if dispatch_to_customer(tid, cust, rendered_subject, rendered_body,
                                        kind=trigger_type)["sent"]:
                    delivered += 1
    campaign = Campaign(
        id=camp_id,
        tenant_id=tid,
        name=name,
        content=content,
        status="sent",
        filters={"auto_trigger": trigger_type},
        sent_at=now,
        targeted_count=len(customer_list),
        delivered_count=delivered,
        recipient_ids=[c["id"] for c in customer_list],
    )
    _row = {**campaign.model_dump(), "holdout_ids": [c["id"] for c in held]}
    db.campaigns.insert_one(dict(_row))
    from features import campaigns_page as _CPG
    _CPG._habit_snapshot(tid, _row)          # nobody held: the habit, frozen at the send (PR B)
    return campaign.model_dump()


# --- 3 & 8: Scheduled campaigns ------------------------------
class ScheduleCampaignRequest(BaseModel):
    name: str
    content: str
    run_at: str  # ISO datetime string
    segment: Optional[Dict[str, Any]] = None
    # Same filter shape as live send (tiers/minPoints/minVisits/postalCodes/minAmountPaid).
    # If provided, takes precedence over segment when the cron drains it.
    filters: Optional[Dict[str, Any]] = None
    source: Optional[str] = None  # push | email | other  — only the channels FidClic delivers on today
    recurrence: Optional[str] = None  # None | "daily" | "weekly" | "monthly"


def _filters_to_customer_query(tid: str, filters: dict) -> dict:
    """Translate the UI filter shape to a Mongo query. Shared between live send,
    segment preview, and scheduled campaign drain."""
    q = {"tenant_id": tid}
    if not filters:
        return q
    # Accept snake_case and camelCase from older callers
    tier = filters.get("tier")
    tiers = filters.get("tiers")
    if tiers and isinstance(tiers, list):
        q["tier"] = {"$in": tiers}
    elif tier:
        q["tier"] = tier
    mv = filters.get("min_visits") or filters.get("minVisits")
    if mv:
        q["visits"] = {"$gte": int(mv)}
    mp = filters.get("min_points") or filters.get("minPoints")
    if mp:
        q["points"] = {"$gte": int(mp)}
    pcs = filters.get("postal_codes") or filters.get("postalCodes")
    pc_single = filters.get("postal_code")
    if pcs:
        if isinstance(pcs, str):
            pcs = [p.strip() for p in pcs.split(",") if p.strip()]
        q["postal_code"] = {"$in": list(pcs)}
    elif pc_single:
        q["postal_code"] = pc_single
    ma = filters.get("min_amount_paid") or filters.get("minAmountPaid")
    if ma:
        q["total_amount_paid"] = {"$gte": float(ma)}
    city = filters.get("city")
    if city:
        q["city"] = city
    # Note: we deliberately do NOT honor `has_wallet_pass`/`hasWalletPass` — the
    # platform is wallet-only by design, so that filter is a no-op.
    return q


@app.post("/api/owner/campaigns/schedule")
def schedule_campaign(
    req: ScheduleCampaignRequest,
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Queue a campaign to be dispatched later (or on a recurring cadence)."""
    from features.campaigns_page import _trade_rules     # loi Évin, no CBD health claim
    _trade_rules(token_data.tenant_id, req.name, req.content)
    try:
        run_at = datetime.fromisoformat(req.run_at.replace("Z", "+00:00"))
        if run_at.tzinfo is None:
            run_at = run_at.replace(tzinfo=timezone.utc)
    except Exception:
        raise HTTPException(status_code=400, detail="run_at must be ISO 8601")
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": token_data.tenant_id,
        "name": req.name,
        "content": req.content,
        "segment": req.segment or {"type": "all"},
        "filters": req.filters or None,
        "source": (req.source or "push"),
        "run_at": run_at,
        "recurrence": req.recurrence,
        "status": "scheduled",
        "created_at": datetime.now(timezone.utc),
    }
    db.scheduled_campaigns.insert_one(doc)
    doc.pop("_id", None)
    return doc


@app.get("/api/owner/campaigns/scheduled")
def list_scheduled(token_data: TokenData = Depends(require_role(["business_owner", "manager"]))):
    rows = list(db.scheduled_campaigns.find({"tenant_id": token_data.tenant_id}).sort("run_at", 1))
    for r in rows:
        r.pop("_id", None)
    return {"scheduled": rows}


@app.delete("/api/owner/campaigns/scheduled/{sched_id}")
def delete_scheduled(sched_id: str, token_data: TokenData = Depends(require_role(["business_owner"]))):
    res = db.scheduled_campaigns.delete_one({"id": sched_id, "tenant_id": token_data.tenant_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Scheduled campaign not found")
    return {"status": "ok"}


def _resolve_segment(tid: str, segment: dict, now: Optional[datetime] = None) -> list:
    """Shared segment → customer-list resolver. Returns list of customer dicts."""
    now = now or datetime.now(timezone.utc)
    if not segment:
        return list(db.customers.find({"tenant_id": tid}))
    stype = (segment.get("type") or "").lower()
    q = {"tenant_id": tid}
    if stype == "tier" and segment.get("value"):
        q["tier"] = segment["value"]
    elif stype == "inactive_days":
        days = int(segment.get("value") or 30)
        q["last_visit_date"] = {"$lt": now - timedelta(days=days)}
    elif stype == "birthday_month" and segment.get("value"):
        mm = str(segment["value"]).zfill(2)
        q["birthday"] = {"$regex": f"^{mm}"}
    elif stype == "birthday_today":
        from features import automations as _AU
        today_mmdd = _AU.paris_mmdd(now)        # the shop's day, not UTC's (PR #454)
        q["birthday"] = today_mmdd
    elif stype == "acquisition" and segment.get("value"):
        q["acquisition_source"] = segment["value"]
    elif stype == "postal_code" and segment.get("value"):
        q["postal_code"] = segment["value"]
    elif stype == "department_code" and segment.get("value"):
        q["postal_code"] = {"$regex": f"^{segment['value']}"}
    elif stype == "one_visit_only":
        q["visits"] = {"$lte": 1}
    elif stype == "all":
        pass
    return list(db.customers.find(q))


# --- 1, 8, 3: Daily trigger cron -----------------------------
# Vercel Cron sends GET requests; manual triggers (UI button + curl) use POST.
# Both paths share the same handler below.
def _supersede_pending(tenant_id: str, kind: str) -> int:
    """Retire any batch of this kind still waiting for approval.

    Why: a prepared batch is never logged in `auto_campaign_log` — only a
    SENT one is. The cooldown that stops a customer being pestered therefore
    never fires for a batch the owner has not approved, so the next run
    recomputes the exact same audience and files an identical batch. Leave
    that alone for a fortnight and the approval queue is thirty copies of
    "vous nous manquez", all pointing at the same 110 people.

    Superseding rather than skipping is deliberate: the newest batch is the
    only one whose "inactive since" list is still true today. Old batches are
    marked rather than deleted so the history stays auditable.
    """
    try:
        res = db.pending_auto_runs.update_many(
            {"tenant_id": tenant_id, "kind": kind, "status": "pending"},
            {"$set": {"status": "superseded",
                      "superseded_at": datetime.now(timezone.utc)}},
        )
        return res.modified_count
    except Exception as e:
        print(f"_supersede_pending failed ({kind}): {e}")
        return 0


LEGACY_AUTO_ENGINE = False


def _paris_time(t: datetime) -> datetime:
    """A stored (UTC) time on the shop's clock."""
    from features import period as _P
    return _P.local(t)


def _cron_ok(request: Request) -> None:
    """Every /api/cron/* job. With no CRON_SECRET a job ran for anyone; on
    Vercel it now does not run at all (audit 2026-12-21 — one call was ~15 000
    database operations). A local server (tests, dev) still runs it bare."""
    import hmac
    secret = os.environ.get("CRON_SECRET") or CRON_SECRET
    if not secret:
        if os.environ.get("VERCEL"):
            raise HTTPException(status_code=503, detail="CRON_SECRET non configuré.")
        return
    provided = (
        request.headers.get("x-cron-secret")
        or (request.headers.get("authorization", "").replace("Bearer ", "") if request.headers.get("authorization") else "")
        or request.query_params.get("secret", "")
    )
    if not hmac.compare_digest(str(provided), str(secret)):
        raise HTTPException(status_code=401, detail="Invalid cron secret")


@app.get("/api/cron/tick")
@app.post("/api/cron/tick")
def run_tick(request: Request):
    """Every 15 minutes (vercel.json; needs Vercel Pro — 2026-10-09). The
    daily run is once a day at 07:00 UTC, so a campaign planned for 18:30
    left the next morning, and a « Plage horaire » 11h–13h never ran."""
    _cron_ok(request)
    return tick_pass()


@app.get("/api/cron/campaigns-due")
@app.post("/api/cron/campaigns-due")
def run_campaigns_due(request: Request):
    """Every minute (vercel.json): only the planned campaigns, so one set for
    14:20 leaves at 14:20 — on the 15-minute tick it left at 14:30 (user,
    2026-10-20). Light: a look at the few `scheduled` campaigns. Running it
    next to the tick sends nothing twice (a campaign is claimed — `scheduled`
    → `sending` — before it sends)."""
    _cron_ok(request)
    from features.campaigns_page import run_due as _run_due_campaigns
    return {"at": datetime.now(timezone.utc).isoformat(), "campaigns": _run_due_campaigns()}


def tick_pass(now: Optional[datetime] = None) -> Dict[str, Any]:
    """What must happen at its time, not once a day. Idempotent: running it
    twice sends nothing twice (a campaign leaves `scheduled` before it sends;
    a time slot runs once a day)."""
    now = now or datetime.now(timezone.utc)
    out: Dict[str, Any] = {"at": now.isoformat(), "failures": []}
    try:                         # seeded accounts still on a published password (incident 2026-10-27)
        from services import published_passwords as _PP
        out["published_lock"] = _PP.lock_due(db)
    except Exception as e:
        out["failures"].append({"step": "published_lock", "error": str(e)[:120]})
    try:                         # one Apple Pass Type ID per business, made and renewed by the platform
        from features import wallet_identities as _WI
        out["wallet_identities"] = _WI.run_due(now)
    except Exception as e:
        out["failures"].append({"step": "wallet_identities", "error": str(e)[:120]})
    try:                         # caisse connectors: retries, tokens, cards out, the night check
        from features import pos_connectors as _POS
        out["pos"] = _POS.run_due(now)
    except Exception as e:
        out["failures"].append({"step": "pos", "error": str(e)[:120]})
    try:                         # planned campaigns — the merchant's and the Autopilot's
        from features.campaigns_page import run_due as _run_due_campaigns
        out["campaigns"] = _run_due_campaigns(now)
    except Exception as e:
        out["failures"].append({"step": "campaigns", "error": str(e)[:120]})
    try:                         # Automatisations (features/automations): each at its hour,
        # event messages released the moment their window opens
        from features.automations import run_due as _auto_run_due
        out["automations"] = _auto_run_due(now, source="tick")
    except Exception as e:
        out["failures"].append({"step": "automations", "error": str(e)[:120]})
    try:                         # Géolocalisation: Wallet passes follow the hours and the weather
        from features.geo_automation import sync_passes as _geo_sync
        out["geo_passes"] = _geo_sync(now)
    except Exception as e:
        out["failures"].append({"step": "geo_passes", "error": str(e)[:120]})
    try:                         # CRM « Séquences » mails at their hour (was #80's own 15-min cron:
        # one tick for everything wakes the server half as often — 2026-10-14, Fluid CPU)
        from features import crm_email as _CE
        if _CE._cfg():
            out["crm_mail"] = {"replies": (_CE.check_replies() or {}).get("replies", 0),
                               **_CE.run_due(max_send=40, budget_s=15)}
    except Exception as e:
        out["failures"].append({"step": "crm_mail", "error": str(e)[:120]})
    try:                         # FidClic IA: older clients get their brain, a few thousand a tick
        from features import client_brain as _CB
        out["client_brain"] = _CB.ensure_all()
    except Exception as e:
        out["failures"].append({"step": "client_brain", "error": str(e)[:120]})
    try:                         # the warehouse: each shop's history copied at night to the private Blob,
        from features import warehouse as _WH          # read first by the weekly figures below
        out["warehouse"] = _WH.due(now)
    except Exception as e:
        out["failures"].append({"step": "warehouse", "error": str(e)[:120]})
    try:                         # the golden set's real data: one anonymized file per shop, at night
        from features import golden_real as _GR
        out["golden_real"] = _GR.build_due(now)
    except Exception as e:
        out["failures"].append({"step": "golden_real", "error": str(e)[:120]})
    try:                         # the Golden set's replay of real questions: a run left open goes on
        from features import golden_shadow as _GSH
        out["golden_shadow"] = _GSH.due()
    except Exception as e:
        out["failures"].append({"step": "golden_shadow", "error": str(e)[:120]})
    try:                         # « Produits qui font revenir »: each shop's figures once a week
        # (queued here, worked by ai_jobs in the brain_journal step below)
        from features import product_return as _PRR
        out["product_return"] = _PRR.due(now)
    except Exception as e:
        out["failures"].append({"step": "product_return", "error": str(e)[:120]})
    try:                         # the prediction journal: « non revenu » rows, one shop's backtest
        from features import brain_journal as _BJ
        out["brain_journal"] = _BJ.tick()
    except Exception as e:
        out["failures"].append({"step": "brain_journal", "error": str(e)[:120]})
    try:                         # the ranking that learns: the network, relearned once a day
        from features import reco_ranking as _RR
        out["reco_network"] = _RR.learn_due(now)
    except Exception as e:
        out["failures"].append({"step": "reco_network", "error": str(e)[:120]})
    try:                         # jours fériés: what shops like this one did on them, relearned once a day
        from features import holiday_learning as _HL
        out["holiday_network"] = _HL.learn_due(now)
    except Exception as e:
        out["failures"].append({"step": "holiday_network", "error": str(e)[:120]})
    try:                         # « ≈ » of a small send: its sector's average, relearned once a day
        from features import temoin as _TEM
        out["send_lift"] = _TEM.learn_due(now)
    except Exception as e:
        out["failures"].append({"step": "send_lift", "error": str(e)[:120]})
    try:                         # the Copilote's memory: new messages read once for facts, older ones summed up
        from features import copilot_memory as _CM
        out["copilot_memory"] = _CM.learn_due(now)
    except Exception as e:
        out["failures"].append({"step": "copilot_memory", "error": str(e)[:120]})
    try:                         # « Bienvenue » the iPhone's lane handed over and nobody sent yet
        from features.wallet_passes import run_welcome_due as _wallet_welcome
        out["wallet_welcome"] = _wallet_welcome()
    except Exception as e:
        out["failures"].append({"step": "wallet_welcome", "error": str(e)[:120]})
    try:                         # Apple Wallet: a push its iPhone never came back for goes out once more
        from features.wallet_passes import retry_unfetched as _wallet_retry
        out["wallet_retry"] = _wallet_retry(now)
    except Exception as e:
        out["failures"].append({"step": "wallet_retry", "error": str(e)[:120]})
    try:                         # API & Intégrations: a webhook that failed gets its next try within 15 min
        from features.merchant_api import retry_failed as _retry_hooks
        out["webhooks"] = _retry_hooks(now)
    except Exception as e:
        out["failures"].append({"step": "webhooks", "error": str(e)[:120]})
    try:                         # the learning log: the témoin's answer 15 days on, drafts never sent (2026-11-02)
        from features import learning_log as _LLOG
        out["learning_log"] = _LLOG.due(now)
    except Exception as e:
        out["failures"].append({"step": "learning_log", "error": str(e)[:120]})
    return out


@app.get("/api/cron/daily-triggers")
@app.post("/api/cron/daily-triggers")
def run_daily_triggers(request: Request):
    """Cron endpoint (hit daily by Vercel Cron or manually).
    Authenticated via Authorization: Bearer <CRON_SECRET> OR ?secret=... OR X-Cron-Secret header.
    Vercel Cron passes the secret via the Authorization header automatically when
    CRON_SECRET is set as an env var on the project.
    Does 4 things:
      A. For each tenant, prepare birthday offers (owner reviews before send).
      B. For each tenant, prepare reactivation pushes to customers inactive >30d
         (cooldown: don't re-trigger within 14 days).
      C. For each tenant, prepare 'almost there' nudges for customers N visits
         away from their next reward.
      D. Drain scheduled_campaigns where run_at <= now and recurrence handling.
    """
    _cron_ok(request)
    return daily_triggers_pass()


def daily_triggers_pass(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Everything /cron/daily-triggers does, without the HTTP door — also run by
    /api/cron/agent-daily (features/cron.py), the cron Vercel actually calls:
    vercel.json lost this route's own entry on 2026-08-02 (ace16c0), and with
    it every scheduled campaign, Push Wallet run and birthday preparation."""
    now = now or datetime.now(timezone.utc)
    from features import automations as _AU
    today_mmdd = _AU.paris_mmdd(now)            # the shop's day, not UTC's (PR #454)
    cutoff_inactive = now - timedelta(days=30)
    cooldown_cutoff = now - timedelta(days=14)

    tenants = list(db.tenants.find({"is_active": {"$ne": False}}))
    birthday_sent = 0
    reactivation_sent = 0
    almost_there_sent = 0
    scheduled_sent = 0
    tier_up_emitted_count = 0

    # A, B and C were the first automations engine. Decided with the user:
    # one engine only — birthday now goes out from the Automatisations page's
    # scenario (automatic), inactivity from its scenarios (with approval), and
    # "presque une récompense" right after the scan (features/auto_messages).
    # Left in place, switched off, so nobody gets the same message twice.
    for tenant in (tenants if LEGACY_AUTO_ENGINE else []):
        tid = tenant["id"]
        # Owner-editable templates — fall back to defaults if unset
        cfg = db.auto_campaign_config.find_one({"tenant_id": tid}) or {}

        # A. Birthday — PREPARE (owner reviews + approves before send)
        if cfg.get("birthday_enabled", True):
            bday_customers = list(db.customers.find({"tenant_id": tid, "birthday": today_mmdd}))
            if bday_customers:
                title = cfg.get("birthday_title") or "🎂 Joyeux anniversaire {first_name} !"
                body = cfg.get("birthday_message") or "Joyeux anniversaire {first_name} ! Une attention vous attend chez {business_name}."
                _supersede_pending(tid, "birthday")
                db.pending_auto_runs.insert_one({
                    "id": str(uuid.uuid4()),
                    "tenant_id": tid,
                    "kind": "birthday",
                    "title": title,
                    "body_template": body,
                    "recipients": [
                        {"customer_id": c["id"], "name": c.get("name", ""),
                         "phone": c.get("phone", ""), "email": c.get("email", ""),
                         "first_name": (c.get("name") or "").split(" ")[0]}
                        for c in bday_customers
                    ],
                    "recipient_count": len(bday_customers),
                    "status": "pending",
                    "prepared_at": now,
                })
                birthday_sent += len(bday_customers)

        # B. Inactivity reactivation — PREPARE (cooldown-protected)
        if cfg.get("inactive_enabled", True):
            inactive_customers = list(db.customers.find({
                "tenant_id": tid,
                "last_visit_date": {"$lt": cutoff_inactive, "$ne": None},
            }))
            already_nudged_ids = set()
            for p in db.push_notifications.find({
                "tenant_id": tid, "type": "reactivation",
                "sent_at": {"$gte": cooldown_cutoff},
            }):
                already_nudged_ids.add(p.get("customer_id"))
            fresh_inactive = [c for c in inactive_customers if c["id"] not in already_nudged_ids]
            if fresh_inactive:
                title = cfg.get("inactive_title") or "{business_name} — vous nous manquez"
                body = cfg.get("inactive_message") or "{first_name}, ça fait un moment ! Revenez nous voir, une attention vous attend chez {business_name}."
                _supersede_pending(tid, "inactive_rescue")
                db.pending_auto_runs.insert_one({
                    "id": str(uuid.uuid4()),
                    "tenant_id": tid,
                    "kind": "inactive_rescue",
                    "title": title,
                    "body_template": body,
                    "recipients": [
                        {"customer_id": c["id"], "name": c.get("name", ""),
                         "phone": c.get("phone", ""), "email": c.get("email", ""),
                         "first_name": (c.get("name") or "").split(" ")[0]}
                        for c in fresh_inactive
                    ],
                    "recipient_count": len(fresh_inactive),
                    "status": "pending",
                    "prepared_at": now,
                })
                reactivation_sent += len(fresh_inactive)

        # C. Almost there — PREPARE (cooldown-protected; uses card template cycle)
        if cfg.get("almost_there_enabled", True):
            tpl = db.card_templates.find_one({"tenant_id": tid}) or {}
            visits_per_stamp = max(int(tpl.get("visits_per_stamp", 1) or 1), 1)
            reward_threshold = max(int(tpl.get("reward_threshold_stamps", 10) or 10), 1)
            cycle = visits_per_stamp * reward_threshold
            target_remaining = max(1, int(cfg.get("almost_there_visits_left", 1) or 1))
            at_cooldown_days = max(1, int(cfg.get("almost_there_cooldown_days", 7) or 7))
            at_cooldown_cutoff = now - timedelta(days=at_cooldown_days)

            already_at_ids = set()
            for log in db.auto_campaign_log.find({
                "tenant_id": tid, "kind": "almost_there",
                "sent_at": {"$gte": at_cooldown_cutoff},
            }):
                already_at_ids.add(log.get("customer_id"))

            at_candidates = list(db.customers.find({
                "tenant_id": tid, "visits": {"$gt": 0},
            }).limit(2000))
            at_eligible = []
            for c in at_candidates:
                if c["id"] in already_at_ids:
                    continue
                v = int(c.get("visits", 0) or 0)
                remaining = cycle - (v % cycle) if (v % cycle) else cycle
                if remaining == target_remaining:
                    at_eligible.append(c)

            if at_eligible:
                title = cfg.get("almost_there_title") or "Plus qu'une visite ! 🎁"
                body = cfg.get("almost_there_message") or "{first_name}, vous êtes à 1 visite d'une récompense chez {business_name} ! ☕"
                _supersede_pending(tid, "almost_there")
                db.pending_auto_runs.insert_one({
                    "id": str(uuid.uuid4()),
                    "tenant_id": tid,
                    "kind": "almost_there",
                    "title": title,
                    "body_template": body,
                    "recipients": [
                        {"customer_id": c["id"], "name": c.get("name", ""),
                         "phone": c.get("phone", ""), "email": c.get("email", ""),
                         "first_name": (c.get("name") or "").split(" ")[0],
                         "visits_left": target_remaining}
                        for c in at_eligible
                    ],
                    "recipient_count": len(at_eligible),
                    "status": "pending",
                    "prepared_at": now,
                })
                almost_there_sent += len(at_eligible)

    # D. Drain scheduled campaigns
    due = list(db.scheduled_campaigns.find({
        "run_at": {"$lte": now},
        "status": "scheduled",
    }))
    for sc in due:
        tenant = db.tenants.find_one({"id": sc["tenant_id"]})
        if not tenant:
            db.scheduled_campaigns.update_one({"id": sc["id"]}, {"$set": {"status": "cancelled"}})
            continue
        # Prefer UI-style filters if the schedule was saved with them; fall back
        # to the legacy segment-based resolver otherwise.
        if sc.get("filters"):
            q = _filters_to_customer_query(sc["tenant_id"], sc["filters"])
            recipients = list(db.customers.find(q))
        else:
            recipients = _resolve_segment(sc["tenant_id"], sc.get("segment") or {"type": "all"}, now=now)
        dispatched = _dispatch_campaign_to_customers(
            tenant,
            name=sc["name"],
            content=sc["content"],
            customer_list=recipients,
            trigger_type="scheduled",
        )
        # Stamp the source on the emitted campaign so analytics attribute
        # scheduled sends to their channel (Instagram, email, push, etc.).
        if dispatched and sc.get("source"):
            db.campaigns.update_one(
                {"id": dispatched["id"]},
                {"$set": {"source": sc["source"]}},
            )
        scheduled_sent += len(recipients)

        # Recurrence: bump run_at and keep scheduled, or mark sent.
        rec = sc.get("recurrence")
        if rec == "daily":
            next_run = sc["run_at"] + timedelta(days=1)
            db.scheduled_campaigns.update_one({"id": sc["id"]}, {"$set": {"run_at": next_run}})
        elif rec == "weekly":
            next_run = sc["run_at"] + timedelta(days=7)
            db.scheduled_campaigns.update_one({"id": sc["id"]}, {"$set": {"run_at": next_run}})
        elif rec == "monthly":
            next_run = sc["run_at"] + timedelta(days=30)
            db.scheduled_campaigns.update_one({"id": sc["id"]}, {"$set": {"run_at": next_run}})
        else:
            db.scheduled_campaigns.update_one({"id": sc["id"]}, {"$set": {"status": "sent", "sent_at": now}})

    # CRM — every business on FidClic has its prospect, at its real stage.
    crm_summary = {"created": 0}
    try:
        from features.crm import sync_tenants as _crm_sync
        crm_summary = _crm_sync()
    except Exception as _e:
        print(f"crm sync failed (non-fatal): {_e}")

    # CRM e-mails — read replies, then send the sequence steps that are due.
    crm_mail_summary = {}
    try:
        from features.crm_email import daily as _crm_mail
        crm_mail_summary = _crm_mail()
    except Exception as _e:
        print(f"crm mail failed (non-fatal): {_e}")

    # Suppression du compte — businesses whose 30 days have passed.
    purge_summary = {"tenants": 0}
    try:
        from features.security_page import purge_due as _purge_due
        purge_summary = _purge_due(now)
    except Exception as _e:
        print(f"account purge runner failed (non-fatal): {_e}")

    # Conservation des données — each business's own durations, once saved.
    retention_summary = {"tenants": 0}
    try:
        from features.privacy_page import apply_retention as _apply_retention
        retention_summary = _apply_retention(now)
    except Exception as _e:
        print(f"retention runner failed (non-fatal): {_e}")

    # Messages held back yesterday by a business's sending limits go first,
    # most important first (features/send_rules.py).
    deferred_summary = {"sent": 0}
    try:
        from features.send_rules import drain as _drain_deferred
        deferred_summary = _drain_deferred(now)
    except Exception as _e:
        print(f"deferred messages runner failed (non-fatal): {_e}")

    # Push Wallet scenarios — the eight automations fire from here, once a day.
    # Wrapped: a scenario that blows up must not stop the rest of the cron.
    push_wallet_summary = {"tenants": 0, "sent": 0}
    try:
        # Automatisations (2026-10-11): the new engine; the old Push Wallet
        # scenarios were carried over and removed (features/automations.migrate)
        from features.automations import run_due as _auto_run_due
        push_wallet_summary = _auto_run_due(source="daily")
    except Exception as _e:
        print(f"push wallet runner failed (non-fatal): {_e}")
    # Géolocalisation: each Wallet pass carries the shop's locations only while
    # its automation's days, period, weather and targeting allow; the map's
    # detections are forgotten after 30 days.
    try:
        from features import geo_automation as _GA
        push_wallet_summary["geo_passes"] = _GA.sync_passes(now)
        push_wallet_summary["geo_purged"] = _GA.purge(now)
    except Exception as _e:
        print(f"geo passes runner failed (non-fatal): {_e}")
    # Wallet cards still waiting after a save (wallet_passes.queue_refresh)
    try:
        from features.wallet_passes import drain_all as _drain_wallet
        push_wallet_summary["wallet_refresh"] = _drain_wallet()
    except Exception as _e:
        print(f"wallet refresh queue failed (non-fatal): {_e}")

    # FidClic IA Autopilot — prepares (never sends) the week's campaign steps
    # for the shops that switched it on. Sending waits for the merchant's OK.
    # Autopilot (features/autopilot.py) — the one Autopilot: today's and this
    # week's campaigns prepared for the owner's OK, the unvalidated expired.
    # It replaced the Copilote's plan-based runner (user, 2026-10-02).
    copilot_summary = {"tenants": 0, "prepared": 0}
    try:
        from features.autopilot import run as _run_autopilot
        copilot_summary = _run_autopilot(now)
    except Exception as _e:
        print(f"autopilot runner failed (non-fatal): {_e}")
    # Rapport mensuel des campagnes — on each shop's chosen day (Pro AI).
    try:
        from features.campaign_report import run as _run_reports
        copilot_summary["reports"] = _run_reports(now)
    except Exception as _e:
        print(f"campaign report runner failed (non-fatal): {_e}")

    # Campagnes planifiées — the composer's "Planifier pour plus tard" lands
    # here. Wrapped for the same reason: one tenant's send must not stop the
    # cron for everybody else.
    campagnes_summary = {"sent": 0, "recipients": 0}
    try:
        from features.campaigns_page import run_due as _run_due_campaigns
        campagnes_summary = _run_due_campaigns(now)
    except Exception as _e:
        print(f"scheduled campaigns runner failed (non-fatal): {_e}")

    return {
        "status": "ok",
        "ran_at": now.isoformat(),
        "birthday_prepared": birthday_sent,
        "reactivation_prepared": reactivation_sent,
        "almost_there_prepared": almost_there_sent,
        "scheduled_sent": scheduled_sent,
        "tier_up_emitted": tier_up_emitted_count,
        "push_wallet": push_wallet_summary,
        "deferred": deferred_summary,
        "retention": retention_summary,
        "account_purge": purge_summary,
        "crm_sync": crm_summary,
        "crm_mail": crm_mail_summary,
        "campagnes": campagnes_summary,
        "copilot": copilot_summary,
        "tenants_processed": len(tenants),
    }


@app.get("/api/cron/monthly-report")
@app.post("/api/cron/monthly-report")
def run_monthly_report_dispatch(request: Request):
    """Sends each owner an email summary of last month's performance.

    Designed to be hit on the 1st of every month. Idempotent within a given
    month — uses db.system_jobs to record the last dispatch month so a
    re-run doesn't double-send.

    Auth: same Bearer / X-Cron-Secret pattern as /cron/daily-triggers.
    """
    _cron_ok(request)
    return monthly_report_pass()


def monthly_report_pass(now: Optional[datetime] = None) -> Dict[str, Any]:
    """The monthly owner recap, without the HTTP door (also run by agent-daily
    in the first days of the month; idempotent per month)."""
    now = now or datetime.now(timezone.utc)
    # Cover the previous calendar month.
    first_of_this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month_end = first_of_this_month - timedelta(seconds=1)
    last_month_start = last_month_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_label = last_month_start.strftime("%Y-%m")

    # Idempotency check.
    last_run = db.system_jobs.find_one({"job": "monthly_report"})
    if last_run and last_run.get("month") == month_label:
        return {"ok": True, "skipped": "already_dispatched", "month": month_label}

    sent = 0
    skipped = 0
    tenants = list(db.tenants.find({"is_active": {"$ne": False}}))

    for tenant in tenants:
        tid = tenant["id"]
        # Find the owner's email so we know where to deliver.
        owner = db.users.find_one({"tenant_id": tid, "role": "business_owner"})
        if not owner or not owner.get("email"):
            skipped += 1
            continue

        # Inline rollup — don't call the HTTP endpoint, just compute.
        cust_count = db.customers.count_documents({"tenant_id": tid})
        new_cust_count = db.customers.count_documents({
            "tenant_id": tid, "created_at": {"$gte": last_month_start, "$lt": first_of_this_month},
        })
        visits_in_month = db.visits.aggregate([
            {"$match": {"tenant_id": tid, "created_at": {"$gte": last_month_start, "$lt": first_of_this_month}}},
            {"$group": {"_id": None, "count": {"$sum": 1}, "revenue": {"$sum": {"$ifNull": ["$amount_paid", 0]}}}},
        ])
        rolled = next(iter(visits_in_month), {}) or {}
        visits_count = int(rolled.get("count") or 0)
        revenue = round(float(rolled.get("revenue") or 0), 2)
        avg_ticket = round(revenue / visits_count, 2) if visits_count else 0

        body = (
            f"Bonjour,\n\n"
            f"Voici votre récap pour {last_month_start.strftime('%B %Y')} chez {tenant.get('name','votre établissement')} :\n\n"
            f"• {cust_count} clients au total ({new_cust_count} nouveaux ce mois-ci)\n"
            f"• {visits_count} visites enregistrées\n"
            f"• €{revenue:,.0f} de chiffre d'affaires fidélité\n"
            f"• €{avg_ticket} de panier moyen\n\n"
            f"Le détail complet est disponible sur votre tableau de bord FidClic.\n\n"
            f"Bonne continuation !\n— L'équipe FidClic"
        ).replace(",", " ")
        html = _campaign_html(
            "FidClic",
            f"Récap {last_month_start.strftime('%B %Y')} — {tenant.get('name','')}",
            body,
            {"name": owner["email"].split("@")[0].title(), "tier": "owner", "visits": 0, "points": 0},
        )
        if send_email_to_customer(owner["email"], "FidClic", f"Récap {last_month_start.strftime('%B %Y')}", html):
            sent += 1
        else:
            skipped += 1

    db.system_jobs.update_one(
        {"job": "monthly_report"},
        {"$set": {"job": "monthly_report", "month": month_label, "ran_at": now, "sent": sent, "skipped": skipped}},
        upsert=True,
    )

    return {"ok": True, "month": month_label, "sent": sent, "skipped": skipped}


# --- 6: Super-admin broadcast to all end-customers -----------
class AdminBroadcastRequest(BaseModel):
    subject: str
    body: str
    sender_name: Optional[str] = None  # name displayed as sender
    filters: Optional[Dict[str, Any]] = None  # {tier, sector, department_code, acquisition, tenant_id}


_BROADCAST_CLOSED = ("Envoi aux clients de tous les commerces fermé : écrivez aux commerces depuis Super admin › Notifications, "
                     "ou à leurs clients depuis le compte du commerce (« Accéder au compte »).")


@app.post("/api/admin/broadcast")
def admin_broadcast(
    req: AdminBroadcastRequest,
    token_data: TokenData = Depends(require_admin("notifications"))
):
    """Admin-authored broadcast to end-customers across tenants.
    Sends under the admin-chosen sender name.
    """
    # Closed (user, 2026-11-11): with no filter this pushed to EVERY end customer
    # of EVERY shop. FidClic writes to businesses (features/admin_notices); a
    # business's customers are reached from its own account (view-as).
    raise HTTPException(status_code=410, detail=_BROADCAST_CLOSED)
    if not req.subject.strip() or not req.body.strip():
        raise HTTPException(status_code=400, detail="subject and body required")
    filters = req.filters or {}
    sender_name = (req.sender_name or "FidClic").strip()
    now = datetime.now(timezone.utc)

    # Build customer query
    cust_q = {}
    if filters.get("tier"):
        cust_q["tier"] = filters["tier"]
    if filters.get("acquisition"):
        cust_q["acquisition_source"] = filters["acquisition"]
    if filters.get("department_code"):
        cust_q["postal_code"] = {"$regex": f"^{filters['department_code']}"}
    if filters.get("tenant_id"):
        cust_q["tenant_id"] = filters["tenant_id"]

    # If sector filter set, resolve to tenant ids first.
    if filters.get("sector"):
        ts = list(db.tenants.find({"sector": filters["sector"]}, {"id": 1}))
        cust_q["tenant_id"] = {"$in": [t["id"] for t in ts]}

    targets = list(db.customers.find({"$and": [cust_q, _CS_NOT_PAUSED]}))
    delivered = 0
    broadcast_id = str(uuid.uuid4())
    tenant_cache = {}
    for c in targets:
        tid = c.get("tenant_id")
        if tid not in tenant_cache:
            tenant_cache[tid] = db.tenants.find_one({"id": tid}) or {}
        tenant = tenant_cache[tid]
        rendered_subject = render_template(req.subject, c, tenant)
        rendered_body = render_template(req.body, c, tenant)
        db.push_notifications.insert_one({
            "customer_id": c["id"],
            "tenant_id": tid,
            "title": rendered_subject,
            "body": rendered_body,
            "type": "admin_broadcast",
            "broadcast_id": broadcast_id,
            "sender_name": sender_name,
            "sent_at": now,
        })
        if dispatch_to_customer(tid, c, rendered_subject, rendered_body,
                                kind="admin_broadcast")["sent"]:
            delivered += 1

    doc = {
        "id": broadcast_id,
        "subject": req.subject,
        "body": req.body,
        "sender_name": sender_name,
        "filters": filters,
        "targeted_count": len(targets),
        "delivered_count": delivered,
        "sent_at": now,
        "sent_by": token_data.email if hasattr(token_data, "email") else None,
    }
    db.admin_broadcasts.insert_one(doc)
    doc.pop("_id", None)
    return doc


class AdminBroadcastPreviewRequest(BaseModel):
    filters: Optional[Dict[str, Any]] = None


@app.post("/api/admin/broadcast/preview")
def admin_broadcast_preview(
    req: AdminBroadcastPreviewRequest,
    token_data: TokenData = Depends(require_admin("notifications", write=False)),
):
    """Returns the number of end-customers that would match the given broadcast filters,
    without sending anything. Mirrors the filter logic of /api/admin/broadcast."""
    # Closed (user, 2026-11-11): with no filter this pushed to EVERY end customer
    # of EVERY shop. FidClic writes to businesses (features/admin_notices); a
    # business's customers are reached from its own account (view-as).
    raise HTTPException(status_code=410, detail=_BROADCAST_CLOSED)
    filters = req.filters or {}
    cust_q: Dict[str, Any] = {}
    if filters.get("tier"):
        cust_q["tier"] = filters["tier"]
    if filters.get("acquisition"):
        cust_q["acquisition_source"] = filters["acquisition"]
    if filters.get("department_code"):
        cust_q["postal_code"] = {"$regex": f"^{filters['department_code']}"}
    if filters.get("tenant_id"):
        cust_q["tenant_id"] = filters["tenant_id"]
    if filters.get("sector"):
        ts = list(db.tenants.find({"sector": filters["sector"]}, {"id": 1}))
        cust_q["tenant_id"] = {"$in": [t["id"] for t in ts]}
    count = db.customers.count_documents(cust_q)
    with_email = db.customers.count_documents({**cust_q, "email": {"$exists": True, "$ne": ""}})
    return {"count": count, "with_email": with_email}


@app.get("/api/admin/broadcasts")
def list_admin_broadcasts(token_data: TokenData = Depends(require_admin("notifications"))):
    rows = list(db.admin_broadcasts.find().sort("sent_at", -1).limit(100))
    for r in rows:
        r.pop("_id", None)
    return {"broadcasts": rows}


# --- 7: Upgrade-plan request flow ----------------------------
class UpgradeRequest(BaseModel):
    message: Optional[str] = None
    requested_plan: Optional[str] = None


@app.post("/api/owner/request-upgrade")
def request_upgrade(
    req: UpgradeRequest,
    token_data: TokenData = Depends(require_role(["business_owner"]))
):
    """Owner signals they want to upgrade their plan (usually when near card cap)."""
    tid = token_data.tenant_id
    tenant = db.tenants.find_one({"id": tid}) or {}
    current_plan = tenant.get("plan", "basic")
    next_plan = NEXT_PLAN.get(current_plan)
    requested = _canonical_plan(req.requested_plan) if req.requested_plan else next_plan
    if not requested:
        raise HTTPException(status_code=400, detail="Vous avez déjà l'offre la plus complète.")
    pending = db.upgrade_requests.find_one({"tenant_id": tid, "requested_plan": requested, "status": "pending"}, {"_id": 0})
    if pending:                        # one open request is enough — no duplicates in the admin list
        if req.message:
            db.upgrade_requests.update_one({"id": pending["id"]}, {"$set": {"message": req.message}})
            pending["message"] = req.message
        return pending
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": tid,
        "tenant_name": tenant.get("name"),
        "current_plan": current_plan,
        "requested_plan": requested,
        "message": req.message or "",
        "status": "pending",
        "created_at": datetime.now(timezone.utc),
    }
    db.upgrade_requests.insert_one(doc)
    doc.pop("_id", None)
    return doc


@app.get("/api/admin/upgrade-requests")
def list_upgrade_requests(token_data: TokenData = Depends(require_admin("abonnements"))):
    rows = list(db.upgrade_requests.find().sort("created_at", -1).limit(200))
    for r in rows:
        r.pop("_id", None)
    return {"requests": rows}


@app.put("/api/admin/upgrade-requests/{req_id}")
def resolve_upgrade_request(
    req_id: str,
    body: Dict[str, Any],
    token_data: TokenData = Depends(require_admin("abonnements"))
):
    """Mark as approved / declined / completed."""
    new_status = body.get("status") or "completed"
    if new_status not in ("approved", "declined", "completed", "pending"):
        raise HTTPException(status_code=400, detail="invalid status")
    res = db.upgrade_requests.update_one(
        {"id": req_id},
        {"$set": {"status": new_status, "resolved_at": datetime.now(timezone.utc)}},
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Request not found")
    return {"status": "ok", "new_status": new_status}


# ============================================================
# Additive feature pack — see features/_README.md
# Registers 17 new feature modules (welcome bonus, referrals, happy hour,
# reviews, registration forms, AI churn/send-time, etc.) without modifying
# any existing endpoint or model. Safe to comment out to roll back.
# ============================================================
from features._loader import register_all
_t_imports = (_boot_time.perf_counter() - _BOOT_T0) * 1000
register_all(app, db)
try:
    _ST.boot_mark("imports", _t_imports)
    _ST.boot_mark("features", (_boot_time.perf_counter() - _BOOT_T0) * 1000 - _t_imports)
    _ST.boot_ready((_boot_time.perf_counter() - _BOOT_T0) * 1000)
except Exception:  # noqa: BLE001 — a start must never fail on its own stopwatch
    pass


# ─────────────────────────────────────────────────────────────────────
# Pictures (services/media, 2026-10-13). A link « /api/media/<id> » is the
# hash of the picture's bytes: it never changes, so the browser and Vercel's
# edge keep it for a year — a page no longer carries its logo in every answer.
# ─────────────────────────────────────────────────────────────────────
@app.get("/api/media/{mid}")
def get_media(mid: str, raw: int = 0):
    # In Blob: the browser goes straight to Blob's CDN, which no deploy empties
    # (2026-10-13 — the card preview waited on the free cluster after each merge).
    # ?raw=1: the bytes from here, same origin (« Ajuster » reads a saved poster
    # with fetch(), which a cross-origin answer could refuse)
    url = None if raw else _MEDIA.blob_url(mid.split(".", 1)[0])
    if url:
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url, status_code=307,
                                headers={"Cache-Control": "public, max-age=31536000, s-maxage=31536000, immutable"})
    got = _MEDIA.get(mid.split(".", 1)[0], cdn=False)     # this IS the CDN's source
    if not got:
        raise HTTPException(status_code=404, detail="Image introuvable")
    mime, raw = got
    return Response(content=raw, media_type=mime,
                    headers={"Cache-Control": "public, max-age=31536000, s-maxage=31536000, immutable",
                             **_MEDIA.SAFE_HEADERS})


def _media_migrate_once() -> None:
    """The pictures stored inline before 2026-10-13 move to `media`, once:
    the first start after the deploy does it, the next ones see the marker."""
    if _boot_marker.seeded(db):
        return
    try:
        done = db.platform_settings.find_one({"key": "media_migrated"}, {"_id": 0, "value": 1}) or {}
        if done.get("value") == "v1":
            return
        moved = _MEDIA.migrate()
        db.platform_settings.update_one({"key": "media_migrated"}, {"$set": {
            "key": "media_migrated", "value": "v1", "at": datetime.now(timezone.utc), "moved": moved}}, upsert=True)
        print(f"media: pictures moved out of documents {moved}", flush=True)
    except Exception as exc:  # noqa: BLE001 — a start must never fail on it; retried next start
        print(f"media: migration not finished ({exc})", flush=True)


_media_migrate_once()


def _points_split_once() -> None:
    if _boot_marker.seeded(db):
        return
    """Points become a balance that a reward can spend (2026-10-14), so the
    palier had to stop reading it. Two fields are filled once, for everyone
    already on the platform:

      points_lifetime — what they EARNED. Nothing has ever spent points, so
                        their current balance is exactly that.
      tier_best       — the rung they stand on today becomes their floor, so
                        this change cannot demote a single customer.

    Idempotent, and never fatal: a start that fails here is retried next time.
    """
    try:
        done = db.platform_settings.find_one({"key": "points_split"}, {"_id": 0, "value": 1}) or {}
        if done.get("value") == "v1":
            return
        n = 0
        for c in db.customers.find({"$or": [{"points_lifetime": {"$exists": False}},
                                            {"tier_best": {"$exists": False}}]},
                                   {"_id": 0, "id": 1, "points": 1, "tier": 1,
                                    "points_lifetime": 1, "tier_best": 1}):
            sets = {}
            if c.get("points_lifetime") is None:
                sets["points_lifetime"] = int(c.get("points") or 0)
            if not c.get("tier_best"):
                sets["tier_best"] = (c.get("tier") or "bronze").lower()
            if sets:
                db.customers.update_one({"id": c["id"]}, {"$set": sets})
                n += 1
        db.platform_settings.update_one({"key": "points_split"}, {"$set": {
            "key": "points_split", "value": "v1", "at": datetime.now(timezone.utc), "customers": n}}, upsert=True)
        print(f"points: balance split from lifetime for {n} customers", flush=True)
    except Exception as exc:  # noqa: BLE001 — a start must never fail on it
        print(f"points: split not finished ({exc})", flush=True)


_points_split_once()


def _drop_student_flag_once() -> None:
    if _boot_marker.seeded(db):
        return
    """The « étudiant » category is gone (user, 2026-10-30: « purana data mein
    se etudiant waala info bas hatao, baaki ka data intact rkho »). Only the
    old `is_student` field leaves each client, in every shop; nothing else is
    touched. Once, marked in platform_settings with how many clients it
    changed. Never fatal: a start that fails here is retried next time."""
    try:
        done = db.platform_settings.find_one({"key": "drop_is_student"}, {"_id": 0, "value": 1}) or {}
        if done.get("value") == "v1":
            return
        res = db.customers.update_many({"is_student": {"$exists": True}}, {"$unset": {"is_student": ""}})
        n = int(getattr(res, "modified_count", 0) or 0)
        db.platform_settings.update_one({"key": "drop_is_student"}, {"$set": {
            "key": "drop_is_student", "value": "v1", "at": datetime.now(timezone.utc), "customers": n}}, upsert=True)
        print(f"clients: « étudiant » removed from {n} customers", flush=True)
    except Exception as exc:  # noqa: BLE001 — a start must never fail on it
        print(f"clients: « étudiant » not removed yet ({exc})", flush=True)


_drop_student_flag_once()


def _ask_terms_admin_owners_once() -> int:
    """Shops the super admin created before 2026-11-30 (« Ajouter un
    commerce » then showed a password and nobody accepted the CGU / DPA):
    their owner is asked at the next login, like a shop created now (user,
    2026-11-30, point 5). Owners who accepted already, owners who signed up
    themselves and team accounts are left alone. Once, marked in
    platform_settings with how many owners it asked. Never fatal."""
    if _boot_marker.seeded(db):
        return 0
    try:
        done = db.platform_settings.find_one({"key": "admin_owner_terms"}, {"_id": 0, "value": 1}) or {}
        if done.get("value") == "v1":
            return 0
        ids = [t["id"] for t in db.tenants.find({"created_by_admin": {"$nin": [None, ""]}}, {"_id": 0, "id": 1}) if t.get("id")]
        n = 0
        if ids:
            res = db.users.update_many({"tenant_id": {"$in": ids}, "role": "business_owner",
                                        "$or": [{"terms_accepted_at": None}, {"terms_accepted_at": {"$exists": False}}],
                                        "must_accept_terms": {"$ne": True}},
                                       {"$set": {"must_accept_terms": True}})
            n = int(getattr(res, "modified_count", 0) or 0)
        db.platform_settings.update_one({"key": "admin_owner_terms"}, {"$set": {
            "key": "admin_owner_terms", "value": "v1", "at": datetime.now(timezone.utc), "owners": n}}, upsert=True)
        print(f"terms: {n} owners of admin-made shops will accept the CGU at their next login", flush=True)
        return n
    except Exception as exc:                       # noqa: BLE001 — retried at the next start
        print(f"terms: admin-made owners not flagged ({exc})", flush=True)
        return 0


_ask_terms_admin_owners_once()


def _cache_purge_once() -> None:
    if _boot_marker.seeded(db):
        return
    """The image caches kept in MongoDB (img_cache, pkpass_cache) made the free
    cluster slower, not faster (2026-10-13): they are no longer used, and what
    they hold — rebuildable images and passes, no customer data — is removed
    once, to give the cluster its room back."""
    try:
        done = db.platform_settings.find_one({"key": "image_cache_purged"}, {"_id": 0, "value": 1}) or {}
        if done.get("value") == "v1":
            return
        n = 0
        for name in ("img_cache", "pkpass_cache"):
            try:
                n += db[name].delete_many({}).deleted_count or 0
            except Exception as exc:  # noqa: BLE001
                print(f"cache purge: {name} skipped ({exc})", flush=True)
        db.platform_settings.update_one({"key": "image_cache_purged"}, {"$set": {
            "key": "image_cache_purged", "value": "v1", "at": datetime.now(timezone.utc), "removed": n}}, upsert=True)
        print(f"cache purge: {n} cached images removed", flush=True)
    except Exception as exc:  # noqa: BLE001 — a start must never fail on it
        print(f"cache purge: not finished ({exc})", flush=True)


_cache_purge_once()

# Everything above ran (idempotent): the other instances of THIS deployment
# skip the seeds and migrations after one marker read (services/boot_marker).
_boot_marker.mark(db)


# Outermost: a database outage met by a MIDDLEWARE (before any route, where the
# exception handler above never runs) is the same readable 503, never a bare
# 500 (services/db_outage). Added last, so it wraps every other middleware.
from services import db_outage as _DBO  # noqa: E402
app.add_middleware(_DBO.Middleware)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="0.0.0.0", port=8001, reload=True)
