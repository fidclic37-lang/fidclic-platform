"""
PR C — a small send's odd number is pulled toward the average (user,
2026-12-10: « ajeeb numbers ko average ki taraf kheenchna »).

On ten clients, two or three people change everything: 5 back where 1 was
expected reads « +4 », 40 % of them, mostly luck. The « ≈ » of a send with no
témoin is mixed with the average of the shop's other sends, weighed as
STEADY_CLIENTS clients: ten clients barely count, 150 mostly speak for
themselves.

    which average    the shop's other finished sends (3 sends and 100 clients
                     at least); else its sector's (3 shops at least, no name,
                     no figure shown); else the number stays as it is
    where            that campaign's result only: never a témoin's figure,
                     never the total of Impact FidClic
    the real number  kept in `raw`, for « Comment c'est calculé ? »
    frozen           only sends from this code's start, and the average is
                     kept once the campaign is over: the number never moves

    cd api && python3 tests/test_temoin_steady.py
"""
from __future__ import annotations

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
os.environ.setdefault("JWT_SECRET", "test-secret-steady")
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
    now = dt.datetime.now(MW.PARIS).replace(hour=12, minute=0, second=0, microsecond=0).astimezone(UTC)
    D = lambda n: now - dt.timedelta(days=n)                            # noqa: E731
    MW._since = D(200)
    MW._steady = D(100)                                                 # PR C's code started 100 days ago
    MW._calibrated = D(-60)                                             # PR D's later: test_temoin_calibration.py
    seq = iter(range(10 ** 6))

    def shop(tid, sector="cafe"):
        db.tenants.insert_one({"id": tid, "slug": tid, "name": f"Chez {tid}", "sector": sector, "plan": "vip",
                               "subscription_status": "active", "is_active": True,
                               "branches": [{"id": "main", "name": "Centre"}, {"id": "b2", "name": "Gare"}]})
        db.card_templates.insert_one({"tenant_id": tid, "programme": "stamps"})
        db.users.insert_one({"email": f"o@{tid}.fr", "role": "business_owner", "tenant_id": tid, "active": True})

    def send(tid, n, came, at, held=0, held_came=0, **kw):
        """A send to n new clients of whom `came` came back once (10 €)."""
        k = kw.pop("id", None) or f"k{next(seq)}"
        ids = [f"{k}-{i}" for i in range(n)]
        out = [f"{k}-h{i}" for i in range(held)]
        db.customers.insert_many([{"id": c, "tenant_id": tid, "name": c, "created_at": D(400),
                                   "branch_id": "b2" if i % 2 else "main"} for i, c in enumerate(ids + out)])
        for c in ids[:came] + out[:held_came]:
            db.visits.insert_one({"id": f"v{next(seq)}", "tenant_id": tid, "customer_id": c, "amount_paid": 10.0,
                                  "visit_time": at + dt.timedelta(days=1)})
        db.campaigns.insert_one({"id": k, "tenant_id": tid, "name": k, "content": "x", "status": "sent",
                                 "sent_at": at, "recipient_ids": ids, "holdout_ids": out, **kw})
        return k

    camp = lambda k: db.campaigns.find_one({"id": k}, {"_id": 0})        # noqa: E731
    block = lambda tid, k, at=None: T.campaign_block(tid, camp(k), at or now)   # noqa: E731

    print("The calculation alone")
    p = T.pulled
    check("10 clients, +4, shop at 6 % : about +1", round(p(4, 10, 5, 6.0)) == 1, p(4, 10, 5, 6.0))
    check("150 clients, +60 (40 %), shop at 6 %: still most of it (+47)", 45 <= p(60, 150, 60, 6.0) <= 48, p(60, 150, 60, 6.0))
    check("5 000 clients: barely moves", abs(p(2000, 5000, 2000, 6.0) - 2000) < 20, p(2000, 5000, 2000, 6.0))
    check("already at the average: the same", abs(p(6, 100, 6, 6.0) - 6) < 1e-9)
    check("an unlucky send is pulled up", p(-2, 10, 1, 6.0) > -2)
    check("never more clients brought than clients who came", p(0, 40, 0, 6.0) == 0 and p(1, 30, 1, 50.0) == 1, p(0, 40, 0, 6.0))
    check("a shop whose sends bring nothing: pulled to 0", abs(p(4, 10, 5, 0.0)) < 1)
    check("a shop under zero pulls below", p(1, 10, 2, -20.0) < 0)
    check("no client: 0, no crash", p(0, 0, 0, 6.0) == 0)

    print("\nThe shop's own average")
    shop("t1")
    check("no send yet: none", T.shop_average("t1", now) is None)
    for d in (60, 55):
        send("t1", 50, 3, D(d))
    check("two sends: none (3 at least)", T.shop_average("t1", now) is None)
    send("t1", 50, 3, D(50))
    a = T.shop_average("t1", now)
    check("three sends of 50, 3 back each: 6 clients in 100", a is not None and abs(a - 6.0) < 0.2, a)
    check("only those finished by then", T.shop_average("t1", D(45)) is None)
    shop("few")
    for d in (60, 55, 50, 45):
        send("few", 20, 10, D(d))
    check("four sends but 80 clients in all: none (100 at least)", T.shop_average("few", now) is None)
    send("few", 1, 1, D(40))
    check("a message to one client counts for nothing", T.shop_average("few", now) is None)
    shop("old")
    for d in (500, 450, 400):
        send("old", 50, 25, D(d))
    check("over a year old: not read", T.shop_average("old", now) is None)
    shop("before")
    for d in (330, 300, 270):
        send("before", 50, 10, D(d))
    b = T.shop_average("before", now)
    check("sends from before the new rules teach too (20 in 100)", b is not None and abs(b - 20.0) < 0.2, b)
    shop("held")
    send("held", 200, 60, D(60), held=40, held_came=4)                  # 30 % against 10 %: +20
    send("held", 50, 1, D(55))
    check("a témoin send and a small one: two sends, none", T.shop_average("held", now) is None)
    send("held", 50, 1, D(50))
    h = T.shop_average("held", now)
    check("a témoin send weighs by its clients", h is not None and abs(h - (20 * 200 + 2 * 100) / 300) < 0.3, h)
    check("another shop's sends are not read", T.shop_average("nobody", now) is None)

    print("\nOn the campaign")
    k = send("t1", 10, 5, D(25), id="odd")
    t = block("t1", "odd")
    check("« +1 », not « +5 »", t["extra_clients"] in (1, 2) and t["raw"]["extra_clients"] == 5, t)
    check("the real number is kept", t["raw"]["extra_revenue"] == 50.0 and t["raw"]["points"] == 50.0, t.get("raw"))
    check("why: the shop's other sends, 6 in 100", t["steady"]["source"] == "shop" and abs(t["steady"]["points"] - 6.0) < 0.2, t["steady"])
    check("the € follow (per client who came)", 10 <= t["extra_revenue"] <= 20, t["extra_revenue"])
    check("headline from the pulled figure", t["headline"] == "clients")
    check("what happened does not change: 5 of 10 back", t["sent"]["n"] == 10 and t["sent"]["came"] == 5 and t["expected_clients"] == 0)
    check("points follow", abs(t["points"] - 100 * (5 + 50 * .06) / 60) < 0.3, t["points"])
    run = send("t1", 10, 5, D(5))
    r = block("t1", run)
    check("still running: nothing yet, nothing pulled", r["pending"] == 10 and r["extra_clients"] is None and not r.get("steady"), r)
    check("…and nothing kept yet", "steady" not in (db.campaign_habits.find_one({"campaign_id": run}) or {}))
    w = send("held", 200, 60, D(40), held=40, held_came=4)
    wb = block("held", w)
    check("a témoin's figure is never touched", wb["method"] == "temoin" and not wb.get("steady") and not wb.get("raw"), wb)
    was = send("t1", 10, 5, D(100) - dt.timedelta(seconds=1))
    wo = block("t1", was)
    check("sent before this code: as it was (+5)", wo["extra_clients"] == 5 and not wo.get("steady"), wo)
    first = send("t1", 10, 0, D(100))
    check("sent at its very start: pulled", block("t1", first) is not None)
    shop("alone", sector="boutique-de-trucs")
    al = send("alone", 10, 5, D(30))
    ab = block("alone", al)
    check("no average anywhere: the real number, nothing said", ab["extra_clients"] == 5 and not ab.get("steady")
          and not ab.get("raw"), ab)
    zero = send("t1", 40, 0, D(30))
    zb = block("t1", zero)
    check("nobody came: 0, never « +1 »", zb["extra_clients"] == 0 and zb["extra_revenue"] == 0, zb)

    print("\nImpact FidClic's total does not move")
    u = T.period("t1", D(26), D(24), now)
    check("the odd send alone: +5, 50 €, as it happened", u["extra_clients"] == 5 and u["extra_revenue"] == 50.0
          and not u.get("steady"), u)

    print("\nIt does not move once the campaign is over")
    before = (t["extra_clients"], t["extra_revenue"], t["points"])
    for d in (48, 47, 46):
        send("t1", 60, 60, D(d))                                        # a later import of other sends
    t2 = block("t1", "odd")
    check("other sends found later: the same", (t2["extra_clients"], t2["extra_revenue"], t2["points"]) == before, t2)
    kept = db.campaign_habits.find_one({"campaign_id": "odd"}) or {}
    check("kept on the send's habit row", (kept.get("steady") or {}).get("source") == "shop", kept.get("steady"))
    for d in (28, 27, 26):
        send("alone", 50, 3, D(d))
    check("a send with no average then keeps none after", block("alone", al)["extra_clients"] == 5)
    db.campaign_habits.delete_one({"campaign_id": "odd"})
    check("a lost habit row: still an answer, no crash", block("t1", "odd")["extra_clients"] is not None)

    print("\nThe sector, when the shop has too few")
    for i, came in enumerate((5, 10, 40)):                              # 10, 20 and 80 in 100: the middle one
        shop(f"s{i}", sector="bakery")
        for d in (60, 55, 50):
            send(f"s{i}", 50, came, D(d))
    for i in range(2):                                                  # two restaurants only
        shop(f"r{i}", sector="restaurant")
        for d in (60, 55, 50):
            send(f"r{i}", 50, 5, D(d))
    shop("new", sector="Boulangerie")                                   # the same sector, typed otherwise
    T._sector_cache.clear()
    T.learn_sectors(now)
    nk = send("new", 10, 9, D(25))
    nb = block("new", nk)
    check("a new bakery: pulled to the bakeries' middle (20)", nb["steady"]["source"] == "sector"
          and abs(nb["points"] - 100 * (9 + 50 * .20) / 60) < 0.5, nb)
    check("the sector's figure is not shown", nb["steady"].get("points") is None)
    doc = db.platform_settings.find_one({"key": T.SECTOR_KEY}) or {}
    check("stored with no shop id nor name", not any(x in str(doc) for x in ("s0", "s1", "s2", "Chez")), doc)
    check("two shops are not enough (restaurants)", "restaurant" not in (doc.get("by") or {}), doc)
    shop("misc", sector="truc")
    mk = send("misc", 10, 9, D(25))
    check("no known sector: the real number", block("misc", mk)["extra_clients"] == 9)
    check("learned once a day", T.learn_due(now + dt.timedelta(hours=2)) is None and T.learn_due(now + dt.timedelta(hours=25)) is not None)
    check("a shop with its own average never reads the sector", T._average("s0", camp(send("s0", 10, 9, D(25))), now)["source"] == "shop")

    print("\nThe start of these rules")
    MW._steady = None
    db.platform_settings.delete_many({"key": MW.STEADY_KEY})
    os.environ["VERCEL_ENV"] = "preview"
    check("a preview never starts them", MW.steady_since() is None
          and not db.platform_settings.find_one({"key": MW.STEADY_KEY}))
    check("…and pulls nothing", not block("t1", "odd").get("steady"))
    os.environ.pop("VERCEL_ENV")
    s1 = MW.steady_since()
    check("the first start writes it, once", s1 is not None and MW.steady_since() == s1
          and db.platform_settings.count_documents({"key": MW.STEADY_KEY}) == 1)
    MW._steady = None
    check("…the next ones read it", abs((MW.steady_since() - s1).total_seconds()) < 1)
    MW._steady, real = None, MW._db

    class Down:
        def __getattr__(self, _):
            raise RuntimeError("down")
    MW._db = Down()
    check("database down: nothing pulled, no crash", MW.steady_since() is None)
    MW._db, MW._steady = real, D(100)

    print("\nA manager, and the API")
    db.users.insert_one({"email": "m@t1.fr", "role": "manager", "tenant_id": "t1", "active": True, "branch_ids": ["b2"]})
    tok = lambda e, r, t: {"Authorization": "Bearer " + auth.create_access_token({"sub": e, "role": r, "tenant_id": t})}  # noqa: E731

    def http(url, headers):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.get(url, headers=headers)
        return asyncio.get_event_loop().run_until_complete(run())
    k2 = send("t1", 10, 6, D(24), id="api")
    r = http(f"/api/owner/campaigns/{k2}/detail", {**tok("o@t1.fr", "business_owner", "t1"), "X-FidClic-Store": "main"})
    tb = ((r.json() or {}).get("stats") or {}).get("temoin") or {}
    check("the campaign page: pulled, with its real number", r.status_code == 200 and tb.get("steady") and tb.get("raw"), r.text[:300])
    rm = http(f"/api/owner/campaigns/{k2}/detail", tok("m@t1.fr", "manager", "t1"))
    tm = ((rm.json() or {}).get("stats") or {}).get("temoin") or {}
    check("a Gare manager: their 5 clients, pulled too", rm.status_code == 200 and (tm.get("sent") or {}).get("n") == 5
          and tm.get("steady"), rm.text[:300])
    r = http(f"/api/owner/campaigns/{k2}/detail", tok("o@few.fr", "business_owner", "few"))
    check("another shop: 404", r.status_code == 404, r.status_code)

    print("\nThe Copilote says the same number")
    from features import copilot_tools as CT, store_scope as S

    class Tok:
        tenant_id, role, email = "t1", "business_owner", "o@t1.fr"
    out, _ = CT.t_campagnes(CT.Ctx(token=Tok(), request=None, scope=S.resolve(Tok(), None, "all"), now=now),
                            {"du": D(26).date().isoformat(), "au": D(24).date().isoformat()})
    row = next((x for x in out["campagnes"] if x["nom"] == "odd"), {})
    check("the pulled number, and why", row.get("clients_en_plus_estimes") == block("t1", "odd")["extra_clients"]
          and "moyenne" in str(row.get("estimation", "")), row)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
