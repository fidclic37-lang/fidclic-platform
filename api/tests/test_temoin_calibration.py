"""
PR D — « ≈ » is set against what really happens (user, 2026-12-10: « merge
kar diya, PR D shuru karo »).

A send with no groupe témoin is read as « came, less those their habit
announced ». That habit was a formula (visits spread at random over 180 days)
and it was wrong both ways: a client who comes every three weeks was « 63 %
sure » to come in three weeks, and one whose card is ten days old was « 88 %
sure » to come back — so a steady shop's « ≈ » read too high, and a young
shop's read « ≈ 0 » whatever its campaign did.

    the shop's own ordinary days   what clients like these (as many visits, as
        long since the last) did here over the last periods of that length
    the big sends' témoin          the clients a big send held back got no
        message: how many really came against how many were expected corrects
        the small ones — the shop's own first, else the middle of 3 shops of
        its sector at least, with no name
    what never moves               only sends from this code's start, and each
        one's expectation is frozen at its send

    cd api && python3 tests/test_temoin_calibration.py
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
os.environ.setdefault("JWT_SECRET", "test-secret-calibration")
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
    import auth
    import httpx
    from services import measure_window as MW
    from features import temoin as T, usual_return as U

    db = server.db
    now = dt.datetime.now(MW.PARIS).replace(hour=12, minute=0, second=0, microsecond=0).astimezone(UTC)
    D = lambda n: now - dt.timedelta(days=n)                            # noqa: E731
    MW._since, MW._steady = D(400), None
    MW.steady_since = lambda: None                                      # PR C apart: the number alone here
    MW._calibrated = D(100)                                             # PR D's code started 100 days ago
    seq = iter(range(10 ** 6))

    def shop(tid, sector="cafe"):
        db.tenants.insert_one({"id": tid, "slug": tid, "name": f"Chez {tid}", "sector": sector, "plan": "vip",
                               "subscription_status": "active", "is_active": True,
                               "branches": [{"id": "main", "name": "Centre"}]})
        db.card_templates.insert_one({"tenant_id": tid, "programme": "stamps"})
        db.users.insert_one({"email": f"o@{tid}.fr", "role": "business_owner", "tenant_id": tid, "active": True})

    def client(tid, cid, created, *visits):
        db.customers.insert_one({"id": cid, "tenant_id": tid, "name": cid, "created_at": created, "branch_id": "main"})
        if visits:
            db.visits.insert_many([{"id": f"v{next(seq)}", "tenant_id": tid, "customer_id": cid, "amount_paid": 10.0,
                                    "visit_time": t} for t in visits])

    def regulars(tid, n, every, until=0, start=300):
        """n clients who come every `every` days like clockwork, staggered."""
        for i in range(n):
            first = start - (i * every / n)
            client(tid, f"{tid}-r{i}", D(first), *[D(first - k * every) for k in range(int((first - until) / every) + 1)])
        return [f"{tid}-r{i}" for i in range(n)]

    def newcomers(tid, n, over=60, back_every=7):
        """n cards made over `over` days, at their first visit; one in
        `back_every` came back, ten days later. Nobody else ever did."""
        for i in range(n):
            t = over - over * i / n
            client(tid, f"{tid}-n{i}", D(t), *([D(t), D(t - 10)] if i % back_every == 0 and t > 10 else [D(t)]))
        return [f"{tid}-n{i}" for i in range(n)]

    def send(tid, ids, at, days=21, held=(), **kw):
        k = kw.pop("id", None) or f"k{next(seq)}"
        until = {} if days == 21 else {"visible_until": (at + dt.timedelta(days=days)).astimezone(MW.PARIS).date().isoformat()}
        db.campaigns.insert_one({"id": k, "tenant_id": tid, "name": k, "content": "x", "status": "sent", "sent_at": at,
                                 "recipient_ids": list(ids), "holdout_ids": list(held), **until, **kw})
        return k

    camp = lambda k: db.campaigns.find_one({"id": k}, {"_id": 0})        # noqa: E731
    block = lambda tid, k, at=None: T.campaign_block(tid, camp(k), at or now)   # noqa: E731
    habit = lambda k: db.campaign_habits.find_one({"campaign_id": k}, {"_id": 0}) or {}   # noqa: E731

    print("How long a past period to look at")
    L = U.periods
    check("a year of history, 21 days: 6 periods of 21", L(D(365), now, 21) == (21, 6), L(D(365), now, 21))
    check("90 days: one period, never 18 months of visits read", L(D(365), now, 90) == (90, 1), L(D(365), now, 90))
    check("a 3-day campaign: periods of 3 days", L(D(365), now, 3) == (3, 6), L(D(365), now, 3))
    lg, k = L(D(40), now, 21)
    check("40 days of history, 21 days: one period (a week at least before it)", (lg, k) == (21, 1), (lg, k))
    lg, k = L(D(20), now, 21)
    check("20 days of history: a shorter one, 13 days", k == 1 and abs(lg - 13) < .01, (lg, k))
    check("10 days of history: none", L(D(10), now, 21) is None)
    check("no visit at all: none", L(None, now, 21) is None)
    check("a first visit in the future (a crafted date): none", L(D(-5), now, 21) is None)

    print("\nClients like these")
    c = U.like
    check("no visit yet, a new card", c([], D(5), now, 21)[1] == c([], D(25), now, 21)[1] != c([], D(90), now, 21)[1])
    check("one visit last week ≠ one visit two months ago", c([D(3)], D(3), now, 21)[1] != c([D(60)], D(60), now, 21)[1])
    reg = [D(x) for x in range(150, 0, -20)]
    lost = [D(x) for x in range(170, 100, -10)]
    check("a regular still in rhythm ≠ a regular who stopped", c(reg, D(200), now, 21)[1] != c(lost, D(200), now, 21)[1])
    check("a visit after the send is never read", c([D(3), D(-1)], D(30), now, 21) == c([D(3)], D(30), now, 21))
    check("a visit over 180 days ago neither", c([D(200)], D(300), now, 21)[0] == 0)
    check("two visits at the same second: no crash", c([D(5), D(5), D(5)], D(30), now, 21) is not None)
    check("a card made after the moment: no crash", c([], D(-2), now, 21) is not None)

    print("\nWhat was seen, mixed with the formula")
    t = U.Table([(0.63, ("3", 0, 1), True)] * 200)
    check("always came: near 1, never 1", 0.93 < t.chance(0.63, ("3", 0, 1)) <= 0.97, t.chance(0.63, ("3", 0, 1)))
    t = U.Table([(0.63, ("1", 1), i % 10 == 0) for i in range(200)])
    check("one in ten came: about 0,1 whatever the formula says", 0.08 < t.chance(0.63, ("1", 1)) < 0.14, t.chance(0.63, ("1", 1)))
    q = t.chance(0.63, ("1", 3))
    check("a kind never seen: what its neighbours taught, not the formula", 0.05 < q < 0.25, q)
    q = t.chance(0.5, ("3", 0, 1))
    check("no neighbour either: the shop's own bias", 0.02 < q < 0.3, q)
    t = U.Table([(0.0, ("0", 0), i < 30) for i in range(200)])
    check("never came yet: 15 %, where the formula said 0", 0.12 < t.chance(0.0, ("0", 0)) < 0.17, t.chance(0.0, ("0", 0)))
    t = U.Table([(0.5, ("2", 0), False)] * 100)
    check("nobody ever came: near 0, never under", 0 <= t.chance(0.5, ("2", 0)) < 0.03, t.chance(0.5, ("2", 0)))
    check("the table is never above 1 nor under 0", all(0 <= U.Table([(0.9, ("3", 0, 3), True)] * 50).chance(p, ("3", 0, 3)) <= .97
                                                        for p in (0, .5, .95, 1)))

    print("\nA shop whose clients come like clockwork (every 3 weeks)")
    shop("reg")
    ids = regulars("reg", 120, 21)
    got = U.chances("reg", ids[:40], D(25), 21)
    check("the formula: about 63 % each", 0.5 < sum(T._chances("reg", [(i, D(25), False, D(4)) for i in ids[:40]])) / 40 < 0.75)
    check("their ordinary days: nearly sure", got and sum(got.values()) / 40 > 0.9, got and sum(got.values()) / 40)
    r = block("reg", send("reg", ids[:40], D(25), id="reg1"))
    check("a send that changed nothing: « ≈ 0 », no longer « +15 »", abs(r["extra_clients"]) <= 3 and r["sent"]["came"] == 40, r)
    check("why, said: the shop's ordinary days", r.get("basis") == "boutique", r.get("basis"))
    r7 = block("reg", send("reg", ids[:60], D(25), days=7, id="reg7"))
    check("7 days, to the very clients who were due: still « ≈ 0 »", abs(r7["extra_clients"]) <= 5 and r7["sent"]["came"] > 10, r7)

    print("\nA young shop: cards made at the first visit, one in seven comes back")
    shop("neuf")
    nid = newcomers("neuf", 300)
    to = nid[110:170]                                                   # cards made between 38 and 26 days ago
    f = sum(T._chances("neuf", [(i, D(25), False, D(4)) for i in to])) / 60
    g = U.chances("neuf", to, D(25), 21)
    check("the formula: over half would have come", f > 0.5, f)
    check("their ordinary days: under one in four", g and sum(g.values()) / 60 < 0.25, g and sum(g.values()) / 60)
    for cid in to[:25]:
        db.visits.insert_one({"id": f"v{next(seq)}", "tenant_id": "neuf", "customer_id": cid, "amount_paid": 10.0, "visit_time": D(20)})
    n = block("neuf", send("neuf", to, D(25), id="neuf1"))
    check("25 of 60 came: a real result, not « ≈ 0 »", n["extra_clients"] >= 10, n)

    print("\nWhat a message did is not « ordinary »")
    shop("msg")
    mid = regulars("msg", 100, 40)
    for cid in mid:                                                     # a first campaign that brought everybody
        db.visits.insert_one({"id": f"v{next(seq)}", "tenant_id": "msg", "customer_id": cid, "amount_paid": 10.0, "visit_time": D(45)})
    plain = sum(U.chances("msg", mid, D(25), 21).values())
    send("msg", mid, D(46))
    clean = sum(U.chances("msg", mid, D(25), 21).values())
    check("its visits are left out of the ordinary days", clean < plain - 2, (clean, plain))
    for x in range(200, 25, -5):
        send("msg", mid, D(x))
    allm = U.chances("msg", mid, D(25), 21)
    check("a shop that writes every week: its usual days, with them", allm is not None)

    print("\nToo little to learn from: the formula, as before")
    shop("bebe")
    b = newcomers("bebe", 50, over=9)
    check("a nine-day-old shop: nothing learnt", U.chances("bebe", b, now, 21) is None)
    shop("petit")
    p = newcomers("petit", 12, over=40)
    check("a dozen clients: nothing learnt", U.chances("petit", p, D(1), 21) is None)
    shop("vide")
    check("a shop with no client, no visit: nothing, no crash", U.chances("vide", [], now, 21) is None
          and U.chances("vide", ["x", "y"], now, 21) is None)
    k = send("petit", p, D(25))
    check("its send still has a number", block("petit", k)["extra_clients"] is not None and block("petit", k).get("basis") == "habitudes",
          block("petit", k))
    check("an unknown recipient (deleted since): no crash", (U.chances("reg", ids[:3] + ["parti"], D(25), 21) or {}).get("parti") is not None)

    print("\nFrozen at the send")
    h = habit("reg1")
    was = {cid: x for cid, x in h["p"]}
    check("written on the send's habit row, with its basis", h.get("basis") == "boutique" and abs(h["expected"] - sum(was.values())) < .01, h.get("basis"))
    before = (r["extra_clients"], r["expected_clients"])
    for cid in ids:
        db.visits.insert_one({"id": f"v{next(seq)}", "tenant_id": "reg", "customer_id": cid, "amount_paid": 5.0, "visit_time": D(90)})
    r2 = block("reg", "reg1")
    check("old visits imported later: the same figure", (r2["extra_clients"], r2["expected_clients"]) == before, r2)

    print("\nOnly sends from this code's start")
    old = send("reg", ids[:40], D(100) - dt.timedelta(seconds=1), id="avant")
    o = block("reg", old)
    check("sent one second before: the formula, as it was", habit("avant").get("basis") == "habitudes" and o["extra_clients"] >= 8, o)
    check("…and nothing new said on it", o.get("basis") == "habitudes")
    db.campaign_habits.insert_one({"tenant_id": "reg", "campaign_id": "prb", "sent_at": D(150), "n": 2, "expected": 0.5,
                                   "p": [[ids[0], .25], [ids[1], .25]], "taken_at": D(150)})
    send("reg", ids[:2], D(150), id="prb")
    check("a row written by PR B stays", block("reg", "prb")["expected_clients"] == 0.5)
    real = MW._calibrated
    MW._calibrated = None
    db.platform_settings.delete_many({"key": MW.CALIBRATED_KEY})
    os.environ["VERCEL_ENV"] = "preview"
    check("a preview never starts the rules", MW.calibrated_since() is None and not db.platform_settings.find_one({"key": MW.CALIBRATED_KEY}))
    kp = send("reg", ids[:40], D(26))
    check("…and uses the formula", block("reg", kp).get("basis") == "habitudes")
    os.environ.pop("VERCEL_ENV")
    s1 = MW.calibrated_since()
    check("the first start writes it, once", s1 is not None and db.platform_settings.count_documents({"key": MW.CALIBRATED_KEY}) == 1)
    MW._calibrated = None
    check("…the next ones read it", abs((MW.calibrated_since() - s1).total_seconds()) < 1)
    MW._calibrated = real

    print("\nThe big sends' témoin corrects the small ones")
    shop("big", "bakery")
    bid = regulars("big", 400, 30)
    kb = send("big", bid[60:], D(60), held=bid[:60], id="gros")
    T.snapshot("big", camp(kb))
    hb = habit("gros")
    check("a big send keeps what was expected of its held clients", len(hb.get("held") or []) == 60 and "p" not in hb, hb.keys())
    check("…and no one else's", {x for x, _ in hb["held"]} == set(bid[:60]))
    check("the témoin block itself is untouched", block("big", "gros")["method"] == "temoin" and block("big", "gros")["extra_clients"] is not None)
    fac = T.own_check("big", now)
    check("held clients came as expected: no correction", fac is not None and 0.8 < fac < 1.25, fac)
    db.campaign_habits.update_one({"campaign_id": "gros"}, {"$set": {"held": [[x, 0.9] for x in bid[:60]]}})
    db.visits.delete_many({"tenant_id": "big", "customer_id": {"$in": bid[:30]}, "visit_time": {"$gt": D(60), "$lte": D(39)}})
    fac = T.own_check("big", now)
    check("fewer came than expected: the next expectations go down", fac is not None and fac < 0.9, fac)
    base = sum(U.chances("big", bid[200:240], D(25), 21).values())
    sk = send("big", bid[200:240], D(25), id="bigsmall")
    e = block("big", sk)["expected_clients"]
    check("the next small send is expected that much less", abs(e - base * fac) < 1.5 and e < base, (e, base, fac))
    check("kept on its row", (habit("bigsmall").get("check") or {}).get("source") == "boutique", habit("bigsmall").get("check"))
    check("still running: not read yet", T.own_check("big", D(55)) is None)
    db.campaign_habits.update_one({"campaign_id": "gros"}, {"$set": {"held": [[x, 0.01] for x in bid[:60]]}})
    check("never more than doubled", T.own_check("big", now) == 2.0)
    db.campaign_habits.update_one({"campaign_id": "gros"}, {"$set": {"held": [[x, 0.9] for x in bid[:29]]}})
    check("under 30 held clients: says nothing", T.own_check("big", now) is None)
    check("a shop with none: nothing", T.own_check("reg", now) is None)

    print("\n…of the sector, when the shop has none")
    for i, share in enumerate((0.45, 0.6, 0.9)):
        tid = f"s{i}"
        shop(tid, "coiffeur")
        sid = regulars(tid, 40, 30)
        ks = send(tid, [f"{tid}-x{j}" for j in range(200)], D(60), held=sid, id=f"g{i}")
        db.campaign_habits.insert_one({"tenant_id": tid, "campaign_id": ks, "sent_at": D(60), "held_end": D(39),
                                       "held": [[x, share] for x in sid], "taken_at": D(60)})
    shop("salon", "Coiffeur")
    sal = regulars("salon", 120, 21)
    T.learn_sectors(now)
    doc = db.platform_settings.find_one({"key": T.SECTOR_KEY}) or {}
    of = [T.own_check(f"s{i}", now) for i in range(3)]
    from features import client_brain as CB
    check("the middle one of three shops", (doc.get("check") or {}).get(CB.sector_key("coiffeur")) == round(sorted(of)[1], 3), (doc.get("check"), of))
    check("stored with no shop in it", not any(x in str(doc) for x in ("s0", "s1", "s2", "Chez")), doc)
    ks = send("salon", sal[:40], D(25), id="salon1")
    block("salon", ks)
    check("a salon with no témoin of its own takes it", (habit("salon1").get("check") or {}) == {"source": "secteur", "factor": round(sorted(of)[1], 3)}, habit("salon1").get("check"))
    db.tenants.update_one({"id": "s2"}, {"$set": {"sector": "autre"}})
    T.learn_sectors(now)
    doc = db.platform_settings.find_one({"key": T.SECTOR_KEY}) or {}
    check("two shops left: none", CB.sector_key("coiffeur") not in (doc.get("check") or {}), doc.get("check"))
    check("the reg shop (a café): no correction", not habit("reg1").get("check"), habit("reg1").get("check"))

    print("\nThe average (PR C) no longer learns from the wrong numbers")
    shop("avg")
    aid = regulars("avg", 150, 21)
    for d in (160, 150, 140):
        send("avg", aid[:50], D(d))
    check("sends from before PR D only: no average", T.shop_average("avg", now) is None)
    for d in (90, 65, 40):
        T.snapshot("avg", camp(send("avg", aid[:50], D(d))))
    a = T.shop_average("avg", now)
    check("the new ones: what they really bring (about 0)", a is not None and abs(a) < 6, a)
    check("a figure finished before PR D keeps the average it had", T.shop_average("avg", D(101)) is not None)

    print("\nImpact FidClic says the same")
    u = T.period("neuf", D(26), D(24), now)
    check("the period's total = the campaign's number", abs(u["extra_clients"] - n["extra_clients"]) <= 1, (u["extra_clients"], n["extra_clients"]))

    print("\nNever another shop's clients")
    leak = U.chances("neuf", to[:5], D(25), 21)
    db.visits.insert_many([{"id": f"v{next(seq)}", "tenant_id": "reg", "customer_id": c, "amount_paid": 1.0, "visit_time": D(x)}
                           for c in to for x in (30, 40, 50)])
    check("another shop's visits under the same client id change nothing", U.chances("neuf", to[:5], D(25), 21) == leak)
    check("a campaign of another shop: no snapshot", T.snapshot("reg", camp("neuf1")) is None)

    print("\nThe database in trouble")
    class Down:
        def __getattr__(self, _):
            raise RuntimeError("down")
    keep = U._db
    U._db = Down()
    kd = send("reg", ids[:40], D(27))
    s = T.snapshot("reg", camp(kd))
    check("the formula, never an error", s and s.get("basis") == "habitudes", s and s.get("basis"))
    U._db = keep

    print("\nThe Copilote says the same number, and on what it rests")
    from features import copilot_tools as CT, store_scope as S

    class Tok:
        tenant_id, role, email = "neuf", "business_owner", "o@neuf.fr"
    out, _ = CT.t_campagnes(CT.Ctx(token=Tok(), request=None, scope=S.resolve(Tok(), None, "all"), now=now),
                            {"du": D(26).date().isoformat(), "au": D(24).date().isoformat()})
    row = next((x for x in out["campagnes"] if x["nom"] == "neuf1"), {})
    check("its number is the page's", row.get("clients_en_plus_estimes") == n["extra_clients"], row)
    check("said plainly", "dans la boutique" in str(row.get("groupe_temoin")), row)

    print("\nA real send, through the API")
    tok = lambda e, r, t: {"Authorization": "Bearer " + auth.create_access_token({"sub": e, "role": r, "tenant_id": t})}  # noqa: E731

    def http(method, url, headers, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers, **kw)
        return asyncio.get_event_loop().run_until_complete(run())
    H = {**tok("o@reg.fr", "business_owner", "reg"), "X-FidClic-Store": "main"}
    res = http("POST", "/api/owner/campaigns/compose", H, json={"title": "Coucou", "message": "Bonjour", "customer_ids": ids[:20]})
    cid = (res.json() or {}).get("id")
    hh = habit(cid)
    check("the expectation is frozen at the send, from ordinary days", res.status_code == 200 and hh.get("basis") == "boutique" and hh["n"] == 20, res.text[:200])
    det = http("GET", f"/api/owner/campaigns/reg1/detail", H)
    tb = ((det.json() or {}).get("stats") or {}).get("temoin") or {}
    check("the campaign page says on what it rests", det.status_code == 200 and tb.get("basis") == "boutique", det.text[:200])
    check("never a client's own chance, nor the correction", not any(x in det.text for x in ('"p"', '"check"', '"held"')))
    check("another shop: 404", http("GET", "/api/owner/campaigns/reg1/detail", {**tok("o@neuf.fr", "business_owner", "neuf")}).status_code == 404)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
