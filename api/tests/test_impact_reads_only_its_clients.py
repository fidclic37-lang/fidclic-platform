"""
CA FidClic reads only the messages of the clients it judges (2026-12-09).

Judging today's visits on Analyses read every message the shop sent in the
last 90 days (a new message's window can be that long) — 39 422 rows for 230
clients in the load lab — to keep the 1 871 that were theirs. Now:

    a few clients → only their messages, their wallet pushes and the
      campaigns that named them are read
    the answer is exactly the one the shop-wide read gives (source, témoin,
      what brought it), message by message
    many clients → the shop-wide read, as before (one long $in is no faster)
    no client → nothing is read
    the Analyses page shows the same CA FidClic either way

    cd api && python3 tests/test_impact_reads_only_its_clients.py
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import io
import os
import sys

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_SEED"] = "1"

with mongomock.patch(servers=(("localhost", 27017),)):
    with contextlib.redirect_stdout(io.StringIO()):
        import server                      # noqa: F401 — boots the app + db
    from services import measure_window as _MWT
    _MWT._since = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)   # the new rules from the start
    from features import fidclic_impact as FI, analyses as A, visit_days as VD
    import auth
    import httpx

    db = server.db
    FI.init(db)
    passed = failed = 0

    def check(label, cond, info=None):
        global passed, failed
        passed += bool(cond); failed += (not cond)
        print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or info is None else f"  → {info}"))

    UTC = dt.timezone.utc
    now = dt.datetime.now(UTC).replace(microsecond=0)
    ago = lambda d, h=0: now - dt.timedelta(days=d, hours=h)

    # -- a shop with 400 clients who all get messages, 4 of them come today --
    db.tenants.insert_many([{"id": "t1", "name": "Café", "sector": "cafe", "plan": "vip"},
                            {"id": "t2", "name": "Rival", "sector": "cafe"}])
    db.users.insert_one({"email": "owner@t1.fr", "role": "business_owner", "tenant_id": "t1", "active": True})
    crowd = [f"c{i}" for i in range(400)]
    today = ["camp", "auto", "wallet", "plain"]
    db.customers.insert_many([{"id": c, "tenant_id": "t1", "name": c, "visits": 3, "created_at": ago(300)}
                              for c in crowd + today])
    db.automations.insert_one({"id": "a-relance", "tenant_id": "t1", "kind": "inactive", "scenario": "relance"})
    notes = []
    for i, c in enumerate(crowd):
        for d in (80, 50, 20, 5):
            notes.append({"id": f"n-{c}-{d}", "tenant_id": "t1", "customer_id": c, "type": "campaign",
                          "campaign_id": f"k{d}", "sent_at": ago(d), "title": f"Offre {d}"})
    # « camp » got the 50-day campaign's message (and the 5-day one names it below)
    notes.append({"id": "n-camp", "tenant_id": "t1", "customer_id": "camp", "type": "campaign",
                  "campaign_id": "k50", "sent_at": ago(50), "title": "Offre 50"})
    # « auto » got a relance 10 days ago
    notes.append({"id": "n-auto", "tenant_id": "t1", "customer_id": "auto", "type": "automation",
                  "automation_id": "a-relance", "scenario": "relance", "sent_at": ago(10), "title": "On vous attend"})
    # another shop's message to a client of the same id never counts
    notes.append({"id": "n-t2", "tenant_id": "t2", "customer_id": "plain", "type": "campaign",
                  "campaign_id": "x1", "sent_at": ago(2), "title": "Rival"})
    db.push_notifications.insert_many(notes)
    db.campaigns.insert_many([
        {"id": "k80", "tenant_id": "t1", "name": "K80", "sent_at": ago(80), "recipient_ids": crowd,
         "visible_until": ago(10)},
        {"id": "k50", "tenant_id": "t1", "name": "K50", "sent_at": ago(50), "recipient_ids": crowd + ["camp"],
         "visible_until": now + dt.timedelta(days=5), "holdout_ids": ["c1", "c2"]},
        {"id": "k20", "tenant_id": "t1", "name": "K20", "sent_at": ago(20), "recipient_ids": crowd},
        {"id": "k5", "tenant_id": "t1", "name": "K5", "sent_at": ago(5), "recipient_ids": crowd + ["camp"]},
    ])
    db.push_wallet_log.insert_many(
        [{"tenant_id": "t1", "customer_id": c, "sent_at": ago(3), "title": "Wallet", "trigger": "inactive"}
         for c in crowd[:200]] +
        [{"tenant_id": "t1", "customer_id": "wallet", "sent_at": ago(1), "title": "Wallet", "trigger": "inactive"},
         {"tenant_id": "t1", "customer_id": "plain", "sent_at": ago(1), "title": "Bravo", "trigger": "tier_up"}])
    visits = [{"id": f"v-{c}", "tenant_id": "t1", "customer_id": c, "amount_paid": 10.0,
               "visit_time": now - dt.timedelta(hours=1)} for c in today]
    db.visits.insert_many([dict(v) for v in visits])

    # -- a spy on what is read --
    class Spy:
        def __init__(self, real):
            self.real, self.reads = real, []

        def __getattr__(self, name):
            return self[name]

        def __getitem__(self, name):
            coll, reads = self.real[name], self.reads

            class C:
                def __getattr__(self, attr):
                    return getattr(coll, attr)

                def find(self, flt=None, *a, **k):
                    rows = list(coll.find(flt, *a, **k))
                    reads.append((name, flt, len(rows)))
                    return iter(rows)
            return C()

    def run(rows, limit=None):
        spy = Spy(db)
        old_db, old_lim = FI._db, FI.CLIENTS_ONE_BY_ONE
        FI._db = spy
        if limit is not None:
            FI.CLIENTS_ONE_BY_ONE = limit
        try:
            return FI.explain("t1", rows), spy.reads
        finally:
            FI._db, FI.CLIENTS_ONE_BY_ONE = old_db, old_lim

    def read(reads, coll):
        return [(f, n) for c, f, n in reads if c == coll]

    print("— a few clients: only theirs is read")
    got, reads = run(visits)
    notes_read = read(reads, "push_notifications")
    check("the messages are read for these clients only",
          notes_read and all((f or {}).get("customer_id") == {"$in": sorted(today)} for f, _ in notes_read),
          notes_read[:1])
    check("…2 rows, not the shop's 1 600", sum(n for _, n in notes_read) == 2, sum(n for _, n in notes_read))
    wal = read(reads, "push_wallet_log")
    check("the wallet pushes too: 2 rows, not 202",
          wal and all((f or {}).get("customer_id") == {"$in": sorted(today)} for f, _ in wal)
          and sum(n for _, n in wal) == 2, wal)
    camps = [f for f, _ in read(reads, "campaigns") if "sent_at" in (f or {})]
    check("the campaigns that list recipients: only those naming one of them",
          camps and all((f or {}).get("recipient_ids") == {"$in": sorted(today)} for f in camps), camps)
    check("every read stays in this shop", all((f or {}).get("tenant_id") == "t1" for _, f, _ in reads))

    print("— the same answer as the shop-wide read")
    wide, wide_reads = run(visits, limit=0)
    check("(the shop-wide read really reads it all)",
          sum(n for _, n in read(wide_reads, "push_notifications")) > 1000)
    check("every visit: same source, témoin, attendus and what brought it", got == wide,
          [(a[:3], b[:3]) for a, b in zip(got, wide) if a != b])
    by = {v["customer_id"]: x for v, x in zip(visits, got)}
    check("« camp » → campagnes, the 5-day campaign (latest whose window is open)",
          by["camp"][0] == "campagnes" and (by["camp"][3] or {}).get("campaign_id") == "k5", by["camp"])
    check("« auto » → automatisations (its relance 10 days ago)", by["auto"][0] == "automatisations", by["auto"])
    check("« wallet » → automatisations (a wallet relance)", by["wallet"][0] == "automatisations", by["wallet"])
    check("« plain » → nothing (a tier-up « bravo » and another shop's message never count)",
          by["plain"][0] is None, by["plain"])

    print("— a témoin campaign keeps its témoin")
    rows = [{"customer_id": "c3", "visit_time": ago(40), "amount_paid": 5.0},
            {"customer_id": "c4", "visit_time": ago(70), "amount_paid": 5.0}]
    got, _ = run(rows)
    wide, _ = run(rows, limit=0)
    check("same as the shop-wide read", got == wide, (got, wide))
    check("c3 40 days ago → K50, a témoin measured it", got[0][0] == "campagnes" and got[0][1] is False
          and (got[0][3] or {}).get("campaign_id") == "k50", got[0])

    print("— many clients: the shop-wide read, as before")
    many = [{"customer_id": c, "visit_time": now - dt.timedelta(hours=2), "amount_paid": 3.0} for c in crowd]
    got, reads = run(many, limit=50)
    check("no 400-id $in", all("customer_id" not in (f or {}) for c, f, _ in reads if c == "push_notifications"))
    wide, _ = run(many, limit=0)
    check("…and the same answers", got == wide)
    got1, reads1 = run(many[:50], limit=50)
    n1 = read(reads1, "push_notifications")
    check("50 clients is still « a few »", n1 and all((f or {}).get("customer_id") for f, _ in n1), n1[:1])
    check("…same answers there too", got1 == run(many[:50], limit=0)[0])
    _, reads51 = run(many[:51], limit=50)
    check("51 is « many »", all("customer_id" not in (f or {}) for f, _ in read(reads51, "push_notifications")))

    print("— edges")
    got, reads = run([])
    check("no visit → nothing read", got == [] and reads == [], reads)
    got, reads = run([{"customer_id": None, "visit_time": now}, {"visit_time": now}])
    check("visits with no client → nothing read, no source", reads == [] and [g[0] for g in got] == [None, None])
    got, reads = run([{"customer_id": "ghost", "visit_time": now - dt.timedelta(hours=1)}])
    check("a client nobody wrote to → no source", got[0][0] is None)
    check("…found with one small read", sum(n for c, f, n in reads if c == "push_notifications") == 0, reads)
    got, reads = run([{"customer_id": "camp", "visit_time": None}])
    check("a visit with no time → no source, nothing read", got[0][0] is None and reads == [], reads)
    check("the limit is a real limit (several hundred clients)", 100 <= FI.CLIENTS_ONE_BY_ONE <= 2000,
          FI.CLIENTS_ONE_BY_ONE)

    print("— the Analyses page: the same CA FidClic")
    H = {"Authorization": "Bearer " + auth.create_access_token(
        {"sub": "owner@t1.fr", "role": "business_owner", "tenant_id": "t1"})}

    async def page():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://t") as ac:
            r = await ac.get("/api/owner/analyses?tab=vue&days=30", headers=H)
            return r.status_code, (r.json().get("data") or {}).get("impact")

    def fresh_page(limit):
        db.visit_days.delete_many({})
        old = FI.CLIENTS_ONE_BY_ONE
        FI.CLIENTS_ONE_BY_ONE = limit
        try:
            return asyncio.run(page())
        finally:
            FI.CLIENTS_ONE_BY_ONE = old

    st, few = fresh_page(FI.CLIENTS_ONE_BY_ONE)
    st0, wide = fresh_page(0)
    check("Analyses answers 200", st == 200 and st0 == 200, (st, st0))
    check("the same Impact FidClic both ways", few == wide and few is not None, (few, wide))
    check("…with today's 3 credited visits in it", (few or {}).get("visits", 0) >= 3, few)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
