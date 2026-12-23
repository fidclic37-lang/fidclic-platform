"""
Local end-to-end runner — mirrors Vercel's routing on one port, no MongoDB:
  /api/*   → api/server.py (FastAPI) against an in-memory mongomock DB
  /*       → dist/ (run `npx vite build` first), SPA fallback to index.html
Run:  python3 scripts/dev_local.py   →  http://localhost:8765
Nothing here is used in production.
"""
import os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "api"))
os.environ.setdefault("JWT_SECRET", "dev-local-secret")
os.environ.pop("MONGODB_URI", None)

import mongomock
mongomock.patch(servers=(("localhost", 27017),)).start()

from server import app, db                               # noqa: E402
from fastapi.staticfiles import StaticFiles              # noqa: E402
from fastapi.responses import FileResponse               # noqa: E402
from starlette.requests import Request                   # noqa: E402

def _backfill_seed_addresses():
    """The demo tenants predate onboarding, which is what collects the postal
    code — so they have a street but no code, and every page that needs a
    position (Géolocalisation) has nothing to work from locally. Real tenants
    always have one: features/onboarding.py validates five digits before it
    will finish step 2. This only fills the gap in the seed."""
    for slug, postal, city in (("cafe-lumiere", "37000", "Tours"),
                               ("boulangerie-saint-michel", "37100", "Tours")):
        t = db.tenants.find_one({"slug": slug})
        if t and not t.get("postal_code"):
            db.tenants.update_one({"id": t["id"]}, {"$set": {
                "postal_code": postal, "city": city,
                "address": f"{(t.get('address') or '').split(',')[0]}, {postal} {city}".lstrip(", "),
            }})


DIST = os.path.join(ROOT, "dist")
app.mount("/assets", StaticFiles(directory=os.path.join(DIST, "assets")), name="assets")


@app.middleware("http")
async def spa_fallback(request: Request, call_next):
    path = request.url.path
    if not path.startswith("/api/"):
        # the pages' real headers, CSP included (vercel.json, from
        # services/security_headers): the browser tests run under them
        from services import security_headers as _SH
        if path.startswith("/assets/"):
            response = await call_next(request)
        else:
            candidate = os.path.join(DIST, path.lstrip("/"))
            response = FileResponse(candidate if path != "/" and os.path.isfile(candidate)
                                    else os.path.join(DIST, "index.html"))
        for k, v in _SH.page_headers().items():
            response.headers[k] = v
        return response
    return await call_next(request)


def _offline_addresses():
    """E2E_OFFLINE=1 (Playwright): the address search answers from a fixed
    list instead of the national geocoder, and an e-mail's domain is not
    looked up (DNS) — the browser tests never depend on the network. The
    address tokens are signed like real ones; the rules themselves are covered
    by the API tests (api/tests/test_admin_add_commerce.py)."""
    from services import addresses as A, email_check
    email_check.domain_receives_mail = lambda d: None
    book = [("12 Rue Nationale", "37000", "Tours", 47.3941, 0.6848),
            ("5 Place Plumereau", "37000", "Tours", 47.3953, 0.6823)]

    def fake(q, kind, limit, country="FR"):
        if kind == "city":
            return [A._item("city", country, "", "37000", "Tours", 47.39, 0.69, "Tours 37000")] if "tour" in q.lower() else []
        return [A._item("address", country, st, pc, city, lat, lng, f"{st} {pc} {city}")
                for st, pc, city, lat, lng in book if q.lower() in st.lower()][:limit]
    A._ban = fake
    A._photon = lambda q, kind, country, limit: fake(q, kind, limit, country)

    # The e-mails stay here: GET /api/__e2e/mails?to=… lets a browser test
    # open the link an owner receives (« Créer mon mot de passe »).
    from services import mailer
    box = []

    def keep(to, subject, html, text=None, to_name=None, reply_to=None):
        box.append({"to": (to or "").lower(), "subject": subject, "html": html})
        return {"sent": True, "message_id": f"e2e-{len(box)}"}
    mailer.send = keep

    @app.get("/api/__e2e/mails")
    def e2e_mails(to: str = ""):
        return {"mails": [m for m in box if not to or m["to"] == to.lower()]}


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8765"))
    _backfill_seed_addresses()
    if os.environ.get("E2E_OFFLINE") == "1":
        _offline_addresses()
    print(f"[dev_local] serving dist/ + api on http://localhost:{port}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
