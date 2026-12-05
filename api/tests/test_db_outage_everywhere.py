"""
Panne de base (2026-11-03, M0 à 502/500 connexions), suite : la connexion
répond déjà 503 « Service momentanément indisponible ». Ici, TOUTES les portes
d'entrée du compte, et une base qui tombe au milieu d'un middleware (avant la
route), doivent dire la même chose : un 503 lisible, jamais un 500 muet
qu'une page prend pour « mot de passe incorrect » ou « code incorrect ».

Standalone script, like the others: python3 api/tests/test_db_outage_everywhere.py
"""
import sys, os
import asyncio

import mongomock
from pymongo import errors as PE

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_patch = mongomock.patch(servers=(("localhost", 27017),))
_patch.start()

import server as S                      # noqa: E402 — must come after the patch
import httpx                            # noqa: E402

passed = failed = 0


def check(label, cond):
    global passed, failed
    passed += bool(cond); failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def call(method, url, **kw):
    async def run():
        transport = httpx.ASGITransport(app=S.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.request(method, url, **kw)
    return asyncio.run(run())


OPS = ("find_one", "find", "insert_one", "insert_many", "update_one", "update_many", "replace_one",
       "delete_one", "delete_many", "count_documents", "aggregate", "find_one_and_update",
       "find_one_and_replace", "distinct", "bulk_write", "create_index")


def database_down(fn, exc=None):
    """Every collection operation raises while `fn` runs: the cluster is gone."""
    exc = exc or PE.ServerSelectionTimeoutError('No replica set members match selector "Primary()"')
    Coll = mongomock.collection.Collection
    saved = {op: getattr(Coll, op) for op in OPS if hasattr(Coll, op)}

    def boom(*_a, **_k):
        raise exc
    for op in saved:
        setattr(Coll, op, boom)
    try:
        return fn()
    finally:
        for op, f in saved.items():
            setattr(Coll, op, f)


def readable_503(r, label):
    body = {}
    try:
        body = r.json()
    except Exception:
        pass
    check(f"{label}: 503 (was {r.status_code})", r.status_code == 503)
    check(f"{label}: « Service momentanément indisponible »", body.get("detail") == S.DB_UNAVAILABLE_DETAIL)
    check(f"{label}: code db_unavailable", body.get("code") == "db_unavailable")
    check(f"{label}: nothing about the cluster leaks", "replica" not in r.text.lower() and "mongo" not in r.text.lower())


# A real session, made while the base is up.
import auth as A                       # noqa: E402
S.db.users.insert_one({"id": "u-outage", "email": "outage@example.fr", "role": "business_owner",
                       "tenant_id": "t-outage", "hashed_password": A.hash_password("Whatever-1A!")})
S.db.tenants.insert_one({"id": "t-outage", "name": "Outage Café", "slug": "outage-cafe", "plan": "vip"})
S.db.customers.insert_one({"id": "c-outage", "tenant_id": "t-outage", "barcode_id": "FT-OUTAGE01", "name": "Marie"})
token = A.create_access_token({"sub": "outage@example.fr", "role": "business_owner", "tenant_id": "t-outage"})
H = {"Authorization": f"Bearer {token}"} if token else {}

print("\nEvery account door, base down → readable 503")
doors = [
    ("POST", "/api/auth/login", {"json": {"email": "outage@example.fr", "password": "Whatever-1A!"}}),
    ("POST", "/api/auth/register", {"json": {"email": "new@example.fr", "password": "Whatever-1A!x", "first_name": "A",
                                               "last_name": "B", "phone": "0612345678", "accepted_terms": True,
                                               "role": "business_owner"}}),
    ("POST", "/api/auth/forgot-password", {"json": {"email": "outage@example.fr"}}),
    ("POST", "/api/auth/reset-password", {"json": {"token": "x" * 40, "new_password": "Whatever-1A!x"}}),
]
if H:
    doors.append(("GET", "/api/auth/me", {"headers": H}))
r = database_down(lambda: call("GET", "/api/auth/check-email", params={"email": "new@example.fr"}))
check(f"check-email reads no base (format, typo, domain): never a 500 (got {r.status_code})", r.status_code != 500)
for method, url, kw in doors:
    r = database_down(lambda: call(method, url, **kw))
    readable_503(r, f"{method} {url}")

print("\nThe base falls inside a middleware, before any route")
from features import admin_commerces as AC   # noqa: E402
real_closed = AC.closed_programs
AC.closed_programs = lambda: {"ids": {"t-closed"}, "slugs": set()}   # remembered from before the outage
try:
    r = database_down(lambda: call("GET", "/api/card/FT-OUTAGE01"))
    readable_503(r, "card page (closed-programme check)")
    r = database_down(lambda: call("GET", "/api/passes/v1/passes/pass.x/FT-OUTAGE01"))
    readable_503(r, "Wallet pass fetch (closed-programme check)")
finally:
    AC.closed_programs = real_closed

from features import plan_limits as PL      # noqa: E402
real_features = PL.tenant_features
PL.tenant_features = lambda tid: {}          # remembered; the AI quota still reads the base
try:
    if H:
        r = database_down(lambda: call("POST", "/api/owner/copilot/chat", headers=H, json={"message": "x"}))
        check(f"owner AI call through the plan guard: never a bare 500 (got {r.status_code})", r.status_code != 500)
        if r.status_code >= 500:
            readable_503(r, "owner AI call through the plan guard")
finally:
    PL.tenant_features = real_features

print("\nStill not an outage")
r = call("POST", "/api/auth/login", json={"email": "outage@example.fr", "password": "wrong-Password-1"})
check("wrong password with the base up: 400 « Incorrect credentials »",
      r.status_code == 400 and r.json().get("detail") == "Incorrect credentials")
r = database_down(lambda: call("POST", "/api/auth/login", json={"email": "a@b.fr", "password": "x"}),
                  exc=PE.OperationFailure("bad query"))
check("a query bug stays a 500, never hidden behind « réessayez »", r.status_code == 500)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
