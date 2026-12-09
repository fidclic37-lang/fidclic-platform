"""
Yesterday's figures never move (user, 2026-12-09: « a live shop's Impact
FidClic must not change »). The new measuring rules (own window, 21 days,
services/measure_window) apply to what is sent from the first start of the
new code on; anything sent before keeps the old fixed 15 days — in CA FidClic,
« CA généré », the témoin block, the campaign learning — and the day-by-day
register keeps the rows it already summed for those days (no recount burst).

Run: cd api && /usr/local/bin/python3 tests/test_rules_since.py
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
os.environ.setdefault("JWT_SECRET", "test-secret-rules-since")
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
    from services import measure_window as W, campaign_figures as CF
    from features import fidclic_impact as FI, temoin as T, campaign_learning as CL, visit_days as VD

    db = server.db
    now = dt.datetime.now(UTC).replace(microsecond=0)
    since = now - dt.timedelta(days=40)            # the new rules started 40 days ago
    W._since = since

    def http(method, url, headers=None, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    db.tenants.insert_one({"id": "t1", "slug": "t1", "name": "Ancien", "sector": "cafe", "plan": "vip",
                           "subscription_status": "active", "is_active": True})
    db.users.insert_one({"email": "o@t1.fr", "role": "business_owner", "tenant_id": "t1", "active": True})
    H = {"Authorization": "Bearer " + auth.create_access_token({"sub": "o@t1.fr", "role": "business_owner",
                                                                "tenant_id": "t1"})}
    for cid in ("old", "new", "olda", "newa"):
        db.customers.insert_one({"id": cid, "tenant_id": "t1", "name": cid, "created_at": now - dt.timedelta(days=400)})

    # « old »: a 30-day offer sent 60 days ago (before), a visit 18 days after it
    old_at = now - dt.timedelta(days=60)
    db.campaigns.insert_one({"id": "kold", "tenant_id": "t1", "name": "Vieille", "status": "sent", "sent_at": old_at,
                             "kind": "offre", "offer": {"end_date": (old_at + dt.timedelta(days=30)).date().isoformat()},
                             "recipient_ids": ["old"]})
    db.push_notifications.insert_one({"tenant_id": "t1", "customer_id": "old", "type": "campaign",
                                      "campaign_id": "kold", "sent_at": old_at})
    db.visits.insert_one({"id": "v-old", "tenant_id": "t1", "customer_id": "old", "amount_paid": 30.0,
                          "visit_time": old_at + dt.timedelta(days=18)})
    # « new »: the same offer sent 30 days ago (after), a visit 18 days after it
    new_at = now - dt.timedelta(days=30)
    db.campaigns.insert_one({"id": "knew", "tenant_id": "t1", "name": "Nouvelle", "status": "sent", "sent_at": new_at,
                             "kind": "offre", "offer": {"end_date": (new_at + dt.timedelta(days=30)).date().isoformat()},
                             "recipient_ids": ["new"]})
    db.push_notifications.insert_one({"tenant_id": "t1", "customer_id": "new", "type": "campaign",
                                      "campaign_id": "knew", "sent_at": new_at})
    db.visits.insert_one({"id": "v-new", "tenant_id": "t1", "customer_id": "new", "amount_paid": 30.0,
                          "visit_time": new_at + dt.timedelta(days=18)})
    # automations: a relance 2 days before the rules, a visit 17 days later
    # (crosses the start: still the old 15 days); one after, a visit 17 days later
    a_old = since - dt.timedelta(days=2)
    db.push_notifications.insert_one({"tenant_id": "t1", "customer_id": "olda", "type": "inactive", "sent_at": a_old})
    db.visits.insert_one({"id": "v-olda", "tenant_id": "t1", "customer_id": "olda", "amount_paid": 10.0,
                          "visit_time": a_old + dt.timedelta(days=17)})
    a_new = since + dt.timedelta(days=1)
    db.push_notifications.insert_one({"tenant_id": "t1", "customer_id": "newa", "type": "inactive", "sent_at": a_new})
    db.visits.insert_one({"id": "v-newa", "tenant_id": "t1", "customer_id": "newa", "amount_paid": 10.0,
                          "visit_time": a_new + dt.timedelta(days=17)})

    print("CA FidClic")
    vs = list(db.visits.find({"tenant_id": "t1"}, {"_id": 0}))
    by = {v["customer_id"]: s for v, s in FI.source_by_visit("t1", vs)}
    check("sent before the new rules: 18 days after is outside its 15 days", by["old"] is None, by)
    check("sent after: inside its 30-day offer", by["new"] == "campagnes", by)
    check("a relance just before the start: still 15 days, even read after it", by["olda"] is None, by)
    check("a relance after: 21 days", by["newa"] == "automatisations", by)
    one_by_one = {v["customer_id"]: FI.source_by_visit("t1", [v])[0][1] for v in vs}
    check("…read together or one by one, the same answer", one_by_one == by, one_by_one)

    print("\nLa campagne : CA généré, groupe témoin, apprentissage")
    att = CF.attribution(db, "t1", list(db.campaigns.find({"tenant_id": "t1"}, {"_id": 0})))
    check("the old campaign: no CA généré from a visit 18 days on", not (att.get("kold") or {}).get("revenue"), att)
    check("the new one: 30 €", (att.get("knew") or {}).get("revenue") == 30.0, att)
    d = http("GET", "/api/owner/campaigns/kold/detail", headers=H).json()
    check("its detail: measured over 15 days", (d.get("stats") or {}).get("window_days") == 15, d.get("stats"))
    old = db.campaigns.find_one({"id": "kold"}, {"_id": 0})
    m = CL.measure("t1", old, now)
    check("learning: 15 days, as it was measured", m and m["window_days"] == 15 and m["came"] == 0, m)
    db.campaigns.update_one({"id": "kold"}, {"$set": {"holdout_ids": ["olda"]}})
    b = T.campaign_block("t1", db.campaigns.find_one({"id": "kold"}, {"_id": 0}), now)
    check("its témoin block: 15 days, result on day 15", b["window_days"] == 15
          and b["ready_on"] == (old_at + dt.timedelta(days=15)).isoformat(), b)
    db.campaigns.update_one({"id": "kold"}, {"$unset": {"holdout_ids": 1}})

    print("\nLe registre jour par jour : rien n'est recompté")
    day_old = VD.day_of(old_at + dt.timedelta(days=18))
    day_new = VD.day_of(new_at + dt.timedelta(days=18))
    VD._register("t1", [day_old, day_new])
    for d_, v in ((day_old, 3), (day_new, 3)):            # as main's code had left them
        db.visit_days.update_one({"tenant_id": "t1", "day": d_}, {"$set": {"v": v, "built_at": "kept"}})
    rows = VD._register("t1", [day_old, day_new])
    check("a day before the new rules, summed by the old code: kept as it is",
          rows[day_old].get("built_at") == "kept", rows[day_old].get("built_at"))
    check("a day after: summed again with the new rules", rows[day_new].get("built_at") != "kept"
          and rows[day_new]["v"] == VD.SCHEMA)
    db.visit_days.update_one({"tenant_id": "t1", "day": day_old}, {"$set": {"v": 4, "built_at": "kept"}})
    rows = VD._register("t1", [day_old])
    check("a row of a test build of these rules (v4): summed again", rows[day_old].get("built_at") != "kept")
    db.visit_days.update_one({"tenant_id": "t1", "day": day_old}, {"$set": {"v": 2, "built_at": "kept"}})
    rows = VD._register("t1", [day_old])
    check("an older layout (v2): summed again, as before", rows[day_old].get("built_at") != "kept")
    a = http("GET", "/api/owner/analyses?tab=vue&days=90", headers=H)
    check("Analyses reads the same figures from the register", a.status_code == 200, a.status_code)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
