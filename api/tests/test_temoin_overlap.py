"""
Each visit counts once in « ≈ » on Impact FidClic (user, 2026-12-09: « har
visit ek hi baar »).

Small sends to the same clients overlap (21-day windows): the same visits were
added again for every send — 10 sends to 50 clients made 1 000 € of visits
read 10 000 €. Now a visit goes to one send, the latest whose window is open
(like CA FidClic), and what the client's habit announced is shared out the
same way, so a regular's figure does not go below zero either.

    same day          several sends on one day are one message to that client
    short in long     the long send takes over again when the short one ends
    across periods    November + December = the two together, whichever is read
    a témoin send     keeps the visits of the clients it messaged: its own
                      figure never moves, the « ≈ » part leaves them out
    campaign detail   unchanged: its own window

    cd api && python3 tests/test_temoin_overlap.py
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import io
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-overlap")
os.environ.setdefault("DISABLE_SEED", "1")

passed = failed = 0
UTC = dt.timezone.utc


def check(label, cond, show=None):
    global passed, failed
    cond = bool(cond)
    if not cond and show is not None:
        print("    →", str(show)[:600])
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        import server
    from services import measure_window as MW
    import auth
    import httpx
    from features import temoin as T

    db = server.db
    # noon in Paris, so « the same day » never depends on when the test runs
    now = dt.datetime.now(MW.PARIS).replace(hour=12, minute=0, second=0, microsecond=0).astimezone(UTC)
    MW._since = now - dt.timedelta(days=200)
    D = lambda n: now - dt.timedelta(days=n)                            # noqa: E731
    seq = iter(range(10 ** 6))

    def shop(tid, clients, joined=400):
        db.tenants.insert_one({"id": tid, "slug": tid, "name": tid, "sector": "cafe", "plan": "vip",
                               "subscription_status": "active", "is_active": True})
        db.card_templates.insert_one({"tenant_id": tid, "programme": "stamps"})
        db.users.insert_one({"email": f"o@{tid}.fr", "role": "business_owner", "tenant_id": tid, "active": True})
        db.customers.insert_many([{"id": c, "tenant_id": tid, "name": c, "created_at": D(joined)} for c in clients])
        return clients

    def send(tid, cid, at, people, held=(), **kw):
        db.campaigns.insert_one({"id": cid, "tenant_id": tid, "name": cid, "content": "x", "status": "sent",
                                 "sent_at": at, "recipient_ids": list(people), "holdout_ids": list(held), **kw})

    def visit(tid, cust, at, amount=10.0):
        db.visits.insert_one({"id": f"v{next(seq)}", "tenant_id": tid, "customer_id": cust,
                              "amount_paid": amount, "visit_time": at})

    def small(tid, since, until, at=None, ids=None):
        p = T.period(tid, since, until, at or now, ids)
        return (p.get("parts") or {}).get("attendus") or p

    until_day = lambda t: t.astimezone(MW.PARIS).date().isoformat()     # noqa: E731

    print("Ten sends the same day to the same clients")
    for tid in ("one", "ten"):
        shop(tid, [f"{tid}{i}" for i in range(50)])
        for i in range(25):
            visit(tid, f"{tid}{i}", D(27), 20.0)
    send("one", "one-k", D(30), [f"one{i}" for i in range(50)])
    for k in range(10):
        send("ten", f"ten-{k}", D(30) + dt.timedelta(minutes=10 * k), [f"ten{i}" for i in range(50)])
    a, b = small("one", D(40), now), small("ten", D(40), now)
    check("one send: 25 of 50 back, 500 €", a["sent"]["n"] == 50 and a["sent"]["came"] == 25
          and a["sent"]["revenue"] == 500.0, a)
    check("ten sends: still 50 clients, 25 back, 500 €", b["sent"]["n"] == 50 and b["sent"]["came"] == 25
          and b["sent"]["revenue"] == 500.0, b["sent"])
    check("…the same « ≈ » as one", (b["extra_revenue"], b["extra_clients"]) == (a["extra_revenue"], a["extra_clients"]),
          (a["extra_revenue"], b["extra_revenue"]))
    check("…by campagnes too", T.period("ten", D(40), now, now)["by"]["campagnes"]["sent"]["revenue"] == 500.0)

    print("\nA regular is not expected ten times")
    for tid in ("reg1", "reg10"):
        shop(tid, [f"{tid}-{i}" for i in range(20)])
        for i in range(20):
            for w in range(40):
                visit(tid, f"{tid}-{i}", D(27) - dt.timedelta(days=7 * (w - 3)) if w <= 3
                      else D(27) - dt.timedelta(days=7 * (w - 3)))
    send("reg1", "reg1-k", D(30), [f"reg1-{i}" for i in range(20)])
    for k in range(10):
        send("reg10", f"reg10-{k}", D(30) + dt.timedelta(minutes=k), [f"reg10-{i}" for i in range(20)])
    a, b = small("reg1", D(40), now), small("reg10", D(40), now)
    check("expected the same for one or ten sends", abs(a["expected_clients"] - b["expected_clients"]) <= 0.1,
          (a["expected_clients"], b["expected_clients"]))
    check("expected never more than the clients", b["expected_clients"] <= 20, b["expected_clients"])

    print("\nA send every week to the same clients (windows of 21 days)")
    shop("week", ["w1", "w2"])
    for k, d in enumerate((63, 56, 49, 42)):
        send("week", f"w-{k}", D(d), ["w1", "w2"])
    for d in (60, 53, 46, 39, 25):                                      # 25: after the last window? 42 − 21 = 21 → still in
        visit("week", "w1", D(d), 10.0)
    b = small("week", D(70), now)
    check("five visits, 50 € — once each", b["sent"]["revenue"] == 50.0, b["sent"])
    check("each send keeps its own week: 4 messages × 2 clients", b["sent"]["n"] == 8 and b["sent"]["came"] == 4, b["sent"])

    print("\nNothing overlaps: both sends count in full")
    shop("apart", ["a1", "a2"])
    send("apart", "a-1", D(80), ["a1", "a2"])
    send("apart", "a-2", D(40), ["a1", "a2"])
    visit("apart", "a1", D(75))
    visit("apart", "a1", D(35))
    b = small("apart", D(90), now)
    one = T.measure("apart", T._small_rows(db.campaigns.find_one({"id": "a-1"})), now)
    check("4 messages, 2 back, 20 €", b["sent"]["n"] == 4 and b["sent"]["came"] == 2 and b["sent"]["revenue"] == 20.0, b)
    check("…expected as before the fix", one["expected_clients"] is not None, one)

    print("\nA short send inside a long one")
    shop("in", ["s1", "s2"])
    send("in", "long", D(40), ["s1", "s2"])                             # 40 → 19 days ago
    send("in", "short", D(35), ["s1", "s2"], visible_until=until_day(D(32)))
    visit("in", "s1", D(38), 1.0)                                       # long
    visit("in", "s1", D(34), 2.0)                                       # short
    visit("in", "s1", D(25), 4.0)                                       # long again
    visit("in", "s1", D(15), 8.0)                                       # nobody's
    b = small("in", D(50), now)
    check("7 € (not 9), 2 messages that brought someone", b["sent"]["revenue"] == 7.0 and b["sent"]["came"] == 2, b["sent"])
    camp = T.campaign_block("in", db.campaigns.find_one({"id": "long"}, {"_id": 0}), now)
    check("the long campaign's own page: unchanged (its whole window, 7 €)", camp["sent"]["revenue"] == 7.0, camp["sent"])

    print("\nAcross two periods")
    shop("per", ["p1", "p2"])
    send("per", "p-1", D(50), ["p1", "p2"])
    send("per", "p-2", D(45), ["p1", "p2"])
    visit("per", "p1", D(48), 3.0)
    visit("per", "p1", D(40), 5.0)
    first, second = small("per", D(60), D(46)), small("per", D(46), now)
    both = small("per", D(60), now)
    check("the first period keeps only its own visit", first["sent"]["revenue"] == 3.0, first["sent"])
    check("the second takes the rest", second["sent"]["revenue"] == 5.0, second["sent"])
    check("together = the two", both["sent"]["revenue"] == 8.0, both["sent"])
    check("expected adds up too", abs(first["expected_clients"] + second["expected_clients"] - both["expected_clients"]) <= 0.1,
          (first, second, both))

    print("\nOnce read, it does not move")
    shop("still", ["x1", "x2"])
    send("still", "x-1", D(60), ["x1", "x2"])
    visit("still", "x1", D(50), 6.0)
    before = small("still", D(70), D(38), D(38))
    send("still", "x-2", D(38), ["x1", "x2"])
    visit("still", "x1", D(37), 100.0)
    check("a later send changes nothing to a finished one", small("still", D(70), D(38), now)["sent"] == before["sent"],
          (before, small("still", D(70), D(38), now)))

    print("\nStill running")
    shop("run", ["u1", "u2"])
    send("run", "u-1", D(30), ["u1", "u2"])
    send("run", "u-2", D(5), ["u1", "u2"])
    visit("run", "u1", D(28), 1.0)
    b = small("run", D(40), now)
    check("the finished one is measured, the running one pending", b["sent"]["n"] == 2 and b["pending"] == 2
          and b["sent"]["revenue"] == 1.0, b)

    print("\nA client in a témoin campaign and in small sends")
    crowd = [f"t{i}" for i in range(70)]
    shop("mix", crowd)
    for i, c in enumerate(crowd):
        if i % 2 == 0:
            visit("mix", c, D(25), 12.0)
    send("mix", "mix-t", D(30), crowd[:40], crowd[40:])
    alone = T.period("mix", D(60), now, now)
    send("mix", "mix-s", D(28), crowd[:4] + crowd[40:42])               # 4 it messaged, 2 of its témoin
    m = T.period("mix", D(60), now, now)
    part = m["parts"]["attendus"]
    check("the témoin part does not move", m["parts"]["temoin"]["sent"] == alone["sent"]
          and m["parts"]["temoin"]["extra_revenue"] == alone["extra_revenue"], m["parts"]["temoin"])
    check("« ≈ » leaves out the visits it already counts (only the 2 témoin's: 12 €)",
          part["sent"]["revenue"] == 12.0, part["sent"])
    check("the total's visits: each once", m["sent"]["revenue"] == alone["sent"]["revenue"] + 12.0, m["sent"])
    later = small("mix", D(29), now)                                    # the témoin send is before this period
    check("…the same when the témoin send is outside the period", later["sent"]["revenue"] == 12.0, later["sent"])

    print("\nA relance with a témoin keeps its client's visits")
    shop("rel", ["r1", "r2", "r3"])
    for c, st in (("r3", "holdout"), ("r1", "sent")):
        db.automation_log.insert_one({"id": f"al{next(seq)}", "tenant_id": "rel", "automation_id": "auto", "customer_id": c, "status": st,
                                      "scenario": "inactive", "sent_at": D(30) + dt.timedelta(minutes=c == "r1")})
    send("rel", "rel-s", D(29), ["r1", "r2"])
    visit("rel", "r1", D(26), 7.0)
    visit("rel", "r2", D(26), 9.0)
    m = T.period("rel", D(60), now, now)
    p = m.get("parts") or {}
    check("7 € in the relance, 9 € in « ≈ »", (p.get("temoin") or {}).get("sent", {}).get("revenue") == 7.0
          and (p.get("attendus") or {}).get("sent", {}).get("revenue") == 9.0, p)
    db.tenants.insert_one({"id": "rel0", "slug": "rel0"})
    db.customers.insert_many([{"id": c, "tenant_id": "rel0", "name": c, "created_at": D(400)} for c in ("z1", "z2")])
    db.automation_log.insert_one({"id": f"al{next(seq)}", "tenant_id": "rel0", "automation_id": "auto0", "customer_id": "z1", "status": "sent",
                                  "scenario": "inactive", "sent_at": D(30)})
    send("rel0", "rel0-s", D(29), ["z1", "z2"])
    visit("rel0", "z1", D(26), 7.0)
    check("a relance with no témoin (measured nowhere) takes nothing", small("rel0", D(60), now)["sent"]["revenue"] == 7.0)

    print("\nEdges")
    shop("edge", ["e1", "e2"])
    send("edge", "e-1", D(40), ["e1", "e1", "e2"])
    visit("edge", "e1", D(39), 5.0)
    b = small("edge", D(50), now)
    check("a client twice in one list: counted once", b["sent"]["n"] == 2 and b["sent"]["revenue"] == 5.0, b["sent"])
    b = small("edge", D(50), now, None, {"e2"})
    check("a manager's clients only", b["sent"]["n"] == 1 and b["sent"]["revenue"] == 0, b["sent"])
    shop("none", ["n1"])
    p = T.period("none", D(50), now, now)
    check("a shop with no send: nothing, no crash", p["sent"]["n"] == 0 and p["pending"] == 0, p)
    shop("edge-b", ["e1", "e2"])
    db.campaigns.insert_one({"id": "other", "tenant_id": "edge-b", "status": "sent", "sent_at": D(39),
                             "recipient_ids": ["e1", "e2"], "holdout_ids": []})
    check("another shop's sends take nothing here", small("edge", D(50), now)["sent"]["revenue"] == 5.0)
    night = dt.datetime(2026, 10, 24, 23, 30, tzinfo=MW.PARIS)          # the night the clocks change
    rows = [("c", t.astimezone(UTC), False, t.astimezone(UTC) + dt.timedelta(days=21))
            for t in (night, night + dt.timedelta(hours=1))]
    check("23:30 and 00:30 in Paris: two days, two messages", len(T._one_a_day(rows)) == 2)
    check("the same Paris day across the clock change: one", len(T._one_a_day(
        [("c", dt.datetime(2026, 10, 24, 22, 30, tzinfo=UTC), False, now), ("c", dt.datetime(2026, 10, 25, 22, 30, tzinfo=UTC), False, now)])) == 1)

    print("\nAny mix of sends: the latest open one, by brute force")
    rng = random.Random(7)
    ok = disjoint = True
    for trial in range(300):
        base = D(150)
        rows = []
        for _ in range(rng.randint(1, 7)):
            at = base + dt.timedelta(hours=24 * rng.randint(0, 60))      # one a day at most once merged
            rows.append(("c", at, False, at + dt.timedelta(days=rng.choice([1, 3, 21, 40, 90]))))
        rows = T._one_a_day(rows)
        s = base + dt.timedelta(days=rng.randint(0, 60))
        taken = {"c": [(s, s + dt.timedelta(days=10)), (s + dt.timedelta(days=5), s + dt.timedelta(days=12))]} if trial % 2 else {}
        own = T._own_time(rows, taken)
        for _ in range(20):
            t = base + dt.timedelta(hours=rng.randint(1, 24 * 160), minutes=7)
            mine = [r[1] for r in rows if any(x < t <= y for x, y in own.get(("c", r[1]), []))]
            open_ = [r[1] for r in rows if r[1] < t <= r[3]]
            blocked = any(x < t <= y for x, y in taken.get("c", []))
            disjoint &= len(mine) <= 1
            ok &= mine == ([] if blocked or not open_ else [max(open_)])
    check("300 random mixes: exactly the latest open send", ok)
    check("…and never two sends for one moment", disjoint)

    print("\nThrough the API")
    H = {"Authorization": "Bearer " + auth.create_access_token({"sub": "o@ten.fr", "role": "business_owner", "tenant_id": "ten"})}

    async def get():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
            return await ac.get("/api/owner/analyses?tab=vue&days=40", headers=H)
    r = asyncio.get_event_loop().run_until_complete(get())
    up = (((r.json() or {}).get("data") or {}).get("impact") or {}).get("uplift") or {}
    check("Analyses: 50 clients, 500 € once", r.status_code == 200 and (up.get("sent") or {}).get("n") == 50
          and up["sent"]["revenue"] == 500.0, r.text[:300])

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
