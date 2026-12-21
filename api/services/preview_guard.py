"""
A preview never touches the live shops (security audit, user 2026-12-21).

Vercel builds a preview for every pushed branch, and the live database URI
and signing keys were set for « Production and Preview »: unreviewed branch
code ran on the real merchants' data and its tokens opened the live app.

`apply()` runs first in each Vercel function (server.py, wallet_lane.py),
before anything reads the environment. On a preview it drops every live-only
value below and every other secret-looking name; a preview may bring its own as PREVIEW_<NAME> (a test cluster's
PREVIEW_MONGODB_URI, its own PREVIEW_JWT_SECRET). A blank PREVIEW_ value, or
one equal to the live value, is refused. Production, development and local
runs are untouched.

Without a database a preview answers 503 on /api; without JWT_SECRET on
Vercel auth.py signs nothing (503). The pages themselves still load.
"""
import os
import re

PREFIX = "PREVIEW_"
DONE = "_FIDCLIC_PREVIEW_GUARD"   # set once applied: a second call changes nothing

# The live database, every signing / encryption key, and the services that
# cost money or reach real people (mail, AI, POS, wallet pushes, storage).
LIVE_ONLY = (
    "MONGODB_URI",
    "JWT_SECRET",
    "PASS_AUTH_SECRET",
    "CRON_SECRET",
    "WALLET_KEYS_SECRET",
    "ADDRESS_TOKEN_SECRET",
    "POS_TOKENS_SECRET",
    "VAPID_PRIVATE_KEY",
    "APPLE_PASS_KEY_B64",
    "APPLE_PASS_CERT_B64",
    "ASC_PRIVATE_KEY",
    "SAMSUNG_WALLET_PRIVATE_KEY",
    "GOOGLE_WALLET_PRIVATE_KEY",
    "GOOGLE_WALLET_SA_B64",
    "BLOB_READ_WRITE_TOKEN",
    "ANTHROPIC_API_KEY",
    "BREVO_API_KEY",
    "SQUARE_APPLICATION_SECRET",
    "SQUARE_WEBHOOK_SIGNATURE_KEY",
    "ZELTY_WEBHOOK_SECRET",
)


# Any other secret-looking name is dropped too, so a key added later is never
# forgotten here (tests scan the code for every one). Vercel's own variables
# (VERCEL_*) and the preview's PREVIEW_* stay.
SECRETISH = re.compile(r"(SECRET|TOKEN|PASS|PASSWORD|PRIVATE|_KEY|_B64|MONGODB_URI)")


def _guarded(env) -> list:
    extra = sorted(k for k in list(env) if SECRETISH.search(k) and not k.startswith(("VERCEL_", PREFIX))
                   and k not in LIVE_ONLY)
    return list(LIVE_ONLY) + extra


def is_preview(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return (env.get("VERCEL_ENV") or "").strip().lower() == "preview"


def apply(environ=None) -> list:
    """On a preview, swap each live value for its PREVIEW_ copy or drop it.
    Returns the names dropped (never a value). Safe to call twice."""
    env = os.environ if environ is None else environ
    if not is_preview(env) or env.get(DONE):
        return []
    removed, changed = [], False
    for name in _guarded(env):
        live = (env.get(name) or "").strip()
        own = (env.get(PREFIX + name) or "").strip()
        if own and own != live:
            env[name] = own
            changed = True
        elif name in env:
            del env[name]
            removed.append(name)
    if removed or changed:
        env[DONE] = "1"
    return removed
