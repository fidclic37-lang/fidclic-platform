"""
The browser rules every FidClic answer carries (security audit 2026-12-21,
user 2026-12-23: « charon abhi on »).

  SAFE        on every answer, pages and API alike:
              • nosniff — a browser never takes a picture for a script;
              • X-Frame-Options SAMEORIGIN — no other site shows ours inside
                its own page to make people click (clickjacking);
              • HSTS — app.fidclic.com is only ever opened over https.
  page_csp()  the pages' Content-Security-Policy, ENFORCED: a page runs code,
              and loads fonts, frames and data, only from the places listed
              below. An inline script of index.html runs only if its sha256 is
              listed (INLINE_SCRIPT_HASHES — tests/test_security_medium.py
              recomputes them from index.html, so an edit that forgets them
              fails the tests instead of breaking the site).
  API_CSP     the API's answers: JSON and a few plain HTML pages (unsubscribe)
              — nothing to run at all.

The pages get theirs from vercel.json (PAGE_SOURCE, kept equal to this file by
the same test); the local server (scripts/dev_local.py) sends the same, so the
browser tests run under the real policy. A violation is reported to
/api/csp-report and printed in the function's logs.

Every outside place, and why it is there:
  accounts.google.com        « Continuer avec Google » (script, its button frame, its calls)
  appleid.cdn-apple.com      « Continuer avec Apple » (script); appleid.apple.com its frame/form
  unpkg.com                  Leaflet (maps): script + stylesheet
  cdn.jsdelivr.net           jsQR / JsBarcode fallbacks (scan page, barcode)
  fonts.googleapis.com       Google Fonts stylesheets; fonts.gstatic.com the font files
  translate.googleapis.com   the page translator (lib/translator.js)
  img-src https:             a shop's pictures are links of its own choosing, and map tiles
"""
from __future__ import annotations

from typing import Dict, MutableMapping

SAFE: Dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
}

# The inline <script> blocks of index.html, by content hash. Recompute with
#   python3 api/tests/test_security_medium.py   (it prints what it expects)
INLINE_SCRIPT_HASHES = (
    "'sha256-S8zb+2mi+KBN3UH1v70hFfqv9VWhVYKB3N9Y2YD1orc='",
    "'sha256-y0zXXNNGX5XCwKLTCxHhn44QMFA1WurYIhOr9kl2eIE='",
)

# every page — not /api/*: the API sends its own (server._SecurityHeaders), and a
# stored picture its stricter sandbox, which vercel.json must not overwrite
PAGE_SOURCE = "/((?!api/).*)"
REPORT_PATH = "/api/csp-report"

_PAGE = (
    ("default-src", ["'self'"]),
    ("script-src", ["'self'", "__HASHES__", "https://accounts.google.com", "https://appleid.cdn-apple.com",
                    "https://unpkg.com", "https://cdn.jsdelivr.net"]),
    ("style-src", ["'self'", "'unsafe-inline'", "https://fonts.googleapis.com", "https://unpkg.com",
                   "https://accounts.google.com"]),
    ("font-src", ["'self'", "data:", "https://fonts.gstatic.com"]),
    ("img-src", ["'self'", "data:", "blob:", "https:"]),
    ("media-src", ["'self'", "data:", "blob:", "https:"]),
    # data:/blob: — the card editor reads back the photo the owner just picked (« Ajuster »)
    ("connect-src", ["'self'", "data:", "blob:", "https://accounts.google.com", "https://translate.googleapis.com"]),
    ("frame-src", ["'self'", "blob:", "https://accounts.google.com", "https://appleid.apple.com"]),
    ("worker-src", ["'self'", "blob:"]),
    ("manifest-src", ["'self'", "blob:", "data:"]),
    ("object-src", ["'none'"]),
    ("base-uri", ["'self'"]),
    ("form-action", ["'self'", "https://appleid.apple.com"]),
    ("frame-ancestors", ["'self'"]),
    ("report-uri", [REPORT_PATH]),
)

API_CSP = "default-src 'none'; img-src 'self' data: https:; style-src 'unsafe-inline'; " \
          "form-action 'self'; frame-ancestors 'self'; base-uri 'none'"


def page_csp() -> str:
    parts = []
    for name, values in _PAGE:
        vals = []
        for v in values:
            vals.extend(INLINE_SCRIPT_HASHES if v == "__HASHES__" else [v])
        parts.append(name + " " + " ".join(vals))
    return "; ".join(parts)


def page_headers() -> Dict[str, str]:
    return {**SAFE, "Content-Security-Policy": page_csp()}


def apply(headers: MutableMapping[str, str], csp: str = API_CSP) -> MutableMapping[str, str]:
    """Add the safe headers and a CSP to an answer — never replacing one it
    already has (a stored picture carries its own, stricter, sandbox)."""
    present = {k.lower() for k in headers.keys()}
    for k, v in {**SAFE, "Content-Security-Policy": csp}.items():
        if k.lower() not in present:
            headers[k] = v
    return headers
