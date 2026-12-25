"""
« en 15 jours » on a campaign's detail, across the clock change (CI,
2026-12-23): a campaign sent between 00:00 and 01:00 in Paris before the
October change was shown as measured over 14 days, one sent between 23:00 and
midnight before the March one over a day too many. Only the number written was
wrong: the visits counted never moved, and still do not.

Through the real endpoint, on mongomock.

Run: cd api && /usr/local/bin/python3 tests/test_campaign_day_count.py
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
os.environ.setdefault("JWT_SECRET", "test-secret-day-count")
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
    import auth
    import httpx
    from services import measure_window as W
    from features import campaign_learning as CL

    db = server.db

    def detail(cid, tenant="t1"):
        H = {"Authorization": "Bearer " + auth.create_access_token(
            {"sub": f"o@{tenant}.fr", "role": "business_owner", "tenant_id": tenant})}

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.get(f"/api/owner/campaigns/{cid}/detail", headers=H)
        return asyncio.get_event_loop().run_until_complete(run())

    for t in ("t1", "t2"):
        db.tenants.insert_one({"id": t, "slug": t, "name": t, "sector": "cafe", "plan": "vip",
                               "subscription_status": "active", "is_active": True})
        db.users.insert_one({"email": f"o@{t}.fr", "role": "business_owner", "tenant_id": t, "active": True})

    # the October change of 2025 and the March one of 2026: both in the past
    autumn = dt.datetime(2025, 10, 25, 22, 9, tzinfo=UTC)      # 00:09 on the 26th in Paris
    spring = dt.datetime(2026, 3, 20, 22, 30, tzinfo=UTC)      # 23:30 on the 20th in Paris

    def campaign(cid, sent, **more):
        """One recipient, back an hour before the 21 days are over (20 €) and
        another an hour after (50 €: outside)."""
        for who, amount, hours in (("in", 20.0, -1), ("out", 50.0, 1)):
            c = f"{cid}-{who}"
            db.customers.insert_one({"id": c, "tenant_id": "t1", "name": c, "created_at": sent - dt.timedelta(days=200)})
            db.push_notifications.insert_one({"tenant_id": "t1", "customer_id": c, "type": "campaign",
                                              "campaign_id": cid, "sent_at": sent})
            db.visits.insert_one({"id": f"v-{c}", "tenant_id": "t1", "customer_id": c, "amount_paid": amount,
                                  "visit_time": sent + dt.timedelta(days=21, hours=hours)})
        db.campaigns.insert_one({"id": cid, "tenant_id": "t1", "name": cid, "status": "sent", "sent_at": sent,
                                 "recipient_ids": [f"{cid}-in", f"{cid}-out"], **more})

    campaign("autumn", autumn)
    campaign("spring", spring)
    campaign("own", autumn, kind="offre", offer={"end_date": "2025-11-02"})

    W._since = dt.datetime(2000, 1, 1, tzinfo=UTC)
    print("La fiche d'une campagne, nouvelles règles")
    for cid in ("autumn", "spring"):
        r = detail(cid)
        st = r.json().get("stats") or {}
        check(f"{cid}: « en 21 jours »", r.status_code == 200 and st.get("window_days") == 21, (r.status_code, st))
        check(f"{cid}: the visits counted are those of the 21 × 24 h (1 client, 20 €)",
              (st.get("came_back"), st.get("revenue")) == (1, 20.0), st)
        m = CL.measure("t1", db.campaigns.find_one({"id": cid}, {"_id": 0}))
        check(f"{cid}: learning says 21 too, finished on day 21",
              m and (m["window_days"], m["day"], m["mature"], m["came"]) == (21, 21, True, 1), m)
    st = detail("own").json().get("stats") or {}
    check("an offer until 2 Nov: calendar days, as before (26 oct. → 2 nov. = 7)", st.get("window_days") == 7, st)

    print("\nEnvoyée avant les nouvelles règles")
    W._since = dt.datetime(2026, 12, 1, tzinfo=UTC)
    for cid in ("autumn", "spring", "own"):
        st = detail(cid).json().get("stats") or {}
        check(f"{cid}: « en 15 jours »", st.get("window_days") == 15, st)

    print("\nUn autre commerce")
    check("its owner cannot read it: 404", detail("autumn", "t2").status_code == 404)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
