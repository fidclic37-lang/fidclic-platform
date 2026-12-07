"""
/api/health (user, 2026-12-06: « isi PR mein daal do »): public, read every
5 minutes by the uptime check (.github/workflows/uptime.yml).

- up: 200 {"status": "ok"} after one « ping » to the database: the same tiny
  cost with 50 cards or 5 million (no count of whole collections any more);
- it says nothing else: no counts of users / shops / cards (business figures),
  no seed error, no setting;
- database down: 503 {"status": "error", "code": "db_unavailable"} with
  Retry-After, and never the driver's text (it named the cluster host);
  the real reason goes to the server log only;
- never cached (no-store), so a stale « ok » can never hide an outage.

Run: cd api && python3 tests/test_health_endpoint.py
"""
import asyncio
import contextlib
import io
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo
from pymongo import errors as PE

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-health")
os.environ.setdefault("DISABLE_SEED", "1")
passed = failed = 0


def check(label, cond, show=None):
    global passed, failed
    cond = bool(cond)
    if not cond and show is not None:
        print("    →", str(show)[:400])
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        import server
    import httpx

    def get(url="/api/health"):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.get(url)
        return asyncio.get_event_loop().run_until_complete(run())

    db = server.db
    db.customers.insert_many([{"id": f"c{i}", "tenant_id": "t1"} for i in range(3000)])
    db.users.insert_one({"email": "o@x.fr"})
    db.tenants.insert_one({"id": "t1"})

    counted = []
    real_count = mongomock.collection.Collection.count_documents

    def spy_count(self, *a, **k):
        counted.append(self.name)
        return real_count(self, *a, **k)
    mongomock.collection.Collection.count_documents = spy_count

    print("En ligne")
    r = get()
    check("200", r.status_code == 200, (r.status_code, r.text[:200]))
    body = r.json() if r.status_code == 200 else {}
    check("…{\"status\": \"ok\"}", body.get("status") == "ok", body)
    check("…nothing else said: no counts, no seed error, no setting", set(body) == {"status"}, body)
    check("…no collection counted (same cost with 3 000 cards or 5 million)", counted == [], counted)
    check("…never cached", "no-store" in r.headers.get("cache-control", ""), dict(r.headers))

    pinged = []
    real_command = db.command

    def spy_command(cmd, *a, **k):
        pinged.append(cmd)
        return {"ok": 1.0}
    db.command = spy_command
    r = get()
    check("…the database is asked with one « ping »", r.status_code == 200 and pinged == ["ping"], (r.status_code, pinged))

    print("Base de données en panne : 503 sans le texte du pilote")
    secret = 'No replica set members match selector "Primary()", Topology cluster0-shard-00-01.abcd.mongodb.net:27017'
    for name, exc in (("server selection timeout", PE.ServerSelectionTimeoutError(secret)),
                      ("connection failure", PE.ConnectionFailure(secret)),
                      ("auth failed", PE.OperationFailure("bad auth : Authentication failed. " + secret)),
                      ("anything else", RuntimeError(secret))):
        def boom(cmd, *a, _e=exc, **k):
            raise _e
        db.command = boom
        log = io.StringIO()
        h = logging.StreamHandler(log)
        logging.getLogger().addHandler(h)
        try:
            r = get()
        finally:
            logging.getLogger().removeHandler(h)
        check(f"{name} → 503", r.status_code == 503, (r.status_code, r.text[:200]))
        try:
            b = r.json()
        except ValueError:
            b = {}
        check(f"…{name}: status error, code db_unavailable", b.get("status") == "error" and b.get("code") == "db_unavailable", b)
        check(f"…{name}: no host / driver text in the answer",
              "mongodb.net" not in r.text and "replica" not in r.text.lower() and "auth" not in r.text.lower(), r.text)
        check(f"…{name}: Retry-After and no-store", r.headers.get("retry-after") and "no-store" in r.headers.get("cache-control", ""),
              dict(r.headers))
        check(f"…{name}: the real reason is in the server log", type(exc).__name__ in log.getvalue(), log.getvalue()[:300])
    db.command = real_command
    mongomock.collection.Collection.count_documents = real_count

    print()
    print(f"{passed} passed, {failed} failed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
