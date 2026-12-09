"""
« CA généré », the whole picture (user, 2026-12-09): a long campaign takes
every visit of its recipients until its end, those who would have come anyway
included. The headline stays; the campaign's detail splits it — the visits
the campaign brought, and the ones these clients make at their usual rhythm
(the client brain's « attendus », as Analyses › Impact FidClic counts them).

Run: cd api && /usr/local/bin/python3 tests/test_campaign_detail_habit.py
"""
import asyncio
import contextlib
import datetime as dt
import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-detail-habit")
os.environ.setdefault("DISABLE_SEED", "1")

passed = failed = 0
UTC = dt.timezone.utc


def check(label, cond, show=None):
    global passed, failed
    cond = bool(cond)
    if not cond and show is not None:
        print("    →", show)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        import server
    from services import measure_window as MW
    MW._since = dt.datetime(2000, 1, 1, tzinfo=UTC)        # the new rules (the old: test_rules_since)
    import auth
    import httpx

    db = server.db
    now = dt.datetime.now(UTC).replace(microsecond=0)

    def http(method, url, headers=None, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    for tid in ("t1", "t2"):
        db.tenants.insert_one({"id": tid, "slug": tid, "name": tid, "sector": "cafe", "plan": "vip",
                               "subscription_status": "active", "is_active": True})
        db.users.insert_one({"email": f"o@{tid}.fr", "role": "business_owner", "tenant_id": tid, "active": True})
    H = {"Authorization": "Bearer " + auth.create_access_token({"sub": "o@t1.fr", "role": "business_owner", "tenant_id": "t1"})}
    H2 = {"Authorization": "Bearer " + auth.create_access_token({"sub": "o@t2.fr", "role": "business_owner", "tenant_id": "t2"})}

    sent = now - dt.timedelta(days=25)                 # no date of its own: 21 days, over
    # « reg »: every Monday-ish for 20 weeks, the last 4 days before the send,
    # then once 3 days after it — on its rhythm
    # « sleep »: nothing for 200 days, then back 5 days after the send
    db.customers.insert_many([{"id": c, "tenant_id": "t1", "name": c, "created_at": now - dt.timedelta(days=400)}
                              for c in ("reg", "sleep", "none")])
    for k in range(20):
        db.visits.insert_one({"id": f"r{k}", "tenant_id": "t1", "customer_id": "reg", "amount_paid": 10.0,
                              "visit_time": sent - dt.timedelta(days=4 + 7 * k)})
    db.visits.insert_one({"id": "r-in", "tenant_id": "t1", "customer_id": "reg", "amount_paid": 10.0,
                          "visit_time": sent + dt.timedelta(days=3)})
    db.visits.insert_one({"id": "s-old", "tenant_id": "t1", "customer_id": "sleep", "amount_paid": 20.0,
                          "visit_time": sent - dt.timedelta(days=200)})
    db.visits.insert_one({"id": "s-in", "tenant_id": "t1", "customer_id": "sleep", "amount_paid": 20.0,
                          "visit_time": sent + dt.timedelta(days=5)})
    db.campaigns.insert_one({"id": "k1", "tenant_id": "t1", "name": "Bonjour", "content": "x", "status": "sent",
                             "sent_at": sent, "recipient_ids": ["reg", "sleep", "none"]})

    print("Le détail du CA généré")
    r = http("GET", "/api/owner/campaigns/k1/detail", headers=H)
    st = (r.json() or {}).get("stats") or {}
    by = st.get("came_by") or {}
    check("the headline is unchanged: 30 € from 2 clients back", st.get("revenue") == 30.0 and st.get("came_back") == 2, st)
    check("brought by the campaign: 1 visit, 20 € (the sleeper)",
          by.get("campaign") == {"visits": 1, "revenue": 20.0, "clients": 1}, by)
    check("at their usual rhythm: 1 visit, 10 € (the regular)",
          by.get("habit") == {"visits": 1, "revenue": 10.0, "clients": 1}, by)
    check("the two add up to « CA généré »", round(by["campaign"]["revenue"] + by["habit"]["revenue"], 2) == st["revenue"])
    check("counts only, no names", "reg" not in str(by) and "sleep" not in str(by))

    print("\nSans visites")
    db.campaigns.insert_one({"id": "k2", "tenant_id": "t1", "name": "Rien", "content": "x", "status": "sent",
                             "sent_at": now - dt.timedelta(days=2), "recipient_ids": ["none"]})
    st2 = http("GET", "/api/owner/campaigns/k2/detail", headers=H).json()["stats"]
    check("nobody back: zeros, never a crash", st2["came_by"] == {"campaign": {"visits": 0, "revenue": 0.0, "clients": 0},
                                                                 "habit": {"visits": 0, "revenue": 0.0, "clients": 0}}, st2)
    db.campaigns.insert_one({"id": "k3", "tenant_id": "t1", "name": "Brouillon", "content": "x", "status": "draft"})
    check("a draft: no stats at all", http("GET", "/api/owner/campaigns/k3/detail", headers=H).json().get("stats") is None)
    check("another shop: 404", http("GET", "/api/owner/campaigns/k1/detail", headers=H2).status_code == 404)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
