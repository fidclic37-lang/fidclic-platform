"""
Une question au Copilote lit la base un nombre FIXE de fois (2026-12-10): the
palier idea asked for the card's template and its paliers again for every
client. Inside a request services/doc_cache answers (63 operations, 0.3 s with
6 000 clients); outside one — a cron, a script — nothing does: 12 018
operations, 1.7 s. More clients must not mean more reads, either way.

    cd api && python3 tests/test_copilot_reads.py
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import io
import json
import os
import sys

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_SEED"] = "1"
os.environ.setdefault("JWT_SECRET", "test-secret-copilot-reads")

UTC = dt.timezone.utc
passed = failed = 0


def check(label, cond, info=None):
    global passed, failed
    passed += bool(cond)
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or info is None else f"  → {str(info)[:600]}"))


with mongomock.patch(servers=(("localhost", 27017),)):
    with contextlib.redirect_stdout(io.StringIO()):
        import server                      # noqa: F401
    import auth
    import httpx
    from features import copilot as K, loyalty_card as LC
    from services import llm

    db = server.db
    now = dt.datetime.now(UTC)
    loop = asyncio.new_event_loop()
    llm._force_complete = lambda s, u: json.dumps({"reponse": "Voici."})

    def http(method, url, tid, **kw):
        head = {"Authorization": "Bearer " + auth.create_access_token({"sub": f"o@{tid}", "role": "business_owner", "tenant_id": tid})}

        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=head, **kw)
        return loop.run_until_complete(go())

    calls = []
    for name in ("find", "find_one", "aggregate", "count_documents", "distinct", "insert_one", "insert_many", "update_one", "update_many"):
        def wrap(real, name=name):
            def counted(self, *a, **k):
                calls.append((self.name, name))
                return real(self, *a, **k)
            return counted
        setattr(mongomock.collection.Collection, name, wrap(getattr(mongomock.collection.Collection, name)))

    def shop(tid, n, visits=lambda i: i % 12):
        db.tenants.insert_one({"id": tid, "slug": tid, "name": tid, "sector": "salon", "plan": "vip", "is_active": True,
                               "subscription_status": "active"})
        db.users.insert_one({"email": f"o@{tid}", "role": "business_owner", "tenant_id": tid, "active": True})
        db.customers.insert_many([{"id": f"{tid}-{i}", "tenant_id": tid, "name": f"C {i}", "visits": visits(i), "total_amount_paid": 20.0 * visits(i),
                                   "created_at": now - dt.timedelta(days=200), "last_visit_date": now - dt.timedelta(days=i % 90)} for i in range(n)])
        db.visits.insert_many([{"id": f"v-{tid}-{i}", "tenant_id": tid, "customer_id": f"{tid}-{i % n}", "amount_paid": 20.0,
                                "visit_time": now - dt.timedelta(days=i % 60)} for i in range(200)])

    def reads(method, url, tid, **kw):
        http(method, url, tid, **kw)                      # the first one fills what is kept for a while
        calls.clear()
        r = http(method, url, tid, **kw)
        return r.status_code, len(calls)

    print("Le nombre de lectures ne dépend pas du nombre de clients")
    shop("small", 30)
    shop("large", 600)
    for label, args in (("une question", ("POST", "/api/owner/copilot/chat", dict(json={"message": "Que faire pour remplir mes mardis ?"}))),
                        ("une question de chiffres", ("POST", "/api/owner/copilot/chat", dict(json={"message": "Mes visites des 7 derniers jours"}))),
                        ("la page FidClic IA", ("GET", "/api/owner/copilot/page", {}))):
        m, u, kw = args
        (s1, a), (s2, b) = reads(m, u, "small", **kw), reads(m, u, "large", **kw)
        check(f"{label}: 30 clients → {a}, 600 clients → {b}", s1 == s2 == 200 and b <= a + 10, (s1, s2, a, b))

    def outside(tid):
        calls.clear()
        K.recommendations(K._engine().Shop(tid, now))
        return len(calls)
    a, b = outside("small"), outside("large")
    check(f"outside a request (a cron): 30 clients → {a}, 600 clients → {b}", b <= a + 10, (a, b))

    print("\nLes mêmes idées qu'avant")
    E = K._engine()

    def palier(tid):
        return next((r for r in K._library(E.Shop(tid, now)) if r["key"] == "palier_vip"), None)

    def by_hand(tid, ladder):
        near = []
        for c in db.customers.find({"tenant_id": tid}):
            nxt = next(((k, m) for k, m in ladder if c["visits"] < m), None)
            if c["visits"] > 0 and nxt and nxt[1] - c["visits"] <= K.NEAR_TIER:
                near.append(c["id"])
        return sorted(near)
    ladder = [(r["key"], r["min"]) for r in LC.tiers_for("small")]
    check("the shop's own paliers decide who is near the next one", sorted(palier("small")["ids"]) == by_hand("small", ladder),
          (palier("small") or {}).get("ids"))
    for v in (0, 1, 8, 9, 10, 19, 25, 39, 40, 500):
        want = next(((k, m) for k, m in ladder if v < m), None)
        check(f"{v} visits: next palier {want}", K._next_tier(v, K._ladder("small")) == want, K._next_tier(v, K._ladder("small")))
    db.card_templates.insert_one({"id": "p", "tenant_id": "small", "programme": "points", "points_mode": "per_visit"})
    check("a points card: the usual paliers, in visits", K._ladder("small") == list(K.TIERS) or not LC._is_points(LC._programme(LC._template("small"))),
          K._ladder("small"))
    real = LC.tiers_for
    LC.tiers_for = lambda tid: (_ for _ in ()).throw(RuntimeError("down"))
    check("paliers unreadable: the usual ones, no crash", K._ladder("large") == K.TIERS)
    LC.tiers_for = real
    shop("none", 5, visits=lambda i: 0)
    check("nobody has come yet: no palier idea", palier("none") is None)
    db.tenants.insert_one({"id": "void", "slug": "void", "name": "void", "plan": "vip", "is_active": True, "subscription_status": "active"})
    db.users.insert_one({"email": "o@void", "role": "business_owner", "tenant_id": "void", "active": True})
    check("no client at all: the page opens", http("GET", "/api/owner/copilot/page", "void").status_code == 200)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
