"""
Groupe témoin, PR A (user, 2026-12-09), through the real endpoints:

    Drawn only when      the campaign lasts ≥ 7 days AND ≥ 30 clients would be
                         in the témoin (≈ 200 recipients). Below: everyone gets
                         the message, nobody is held back.
    Measured over        the campaign's own dates (offer end, event day, défi
                         end, « Sur la carte jusqu'au »); 21 days without one.
                         The same window for « Clients revenus », « CA généré »
                         and Impact FidClic: one count per thing.
    Always a number      under 30 matured témoin clients (relances fill up over
                         weeks, old small sends) the figure is expected vs
                         actual, never « pas encore assez de données ».
    Headline             under 100 € the clients come first, the € behind
                         « Comment c'est calculé ? ».

Run: cd api && /usr/local/bin/python3 tests/test_temoin_gate.py
"""
import asyncio
import contextlib
import datetime as dt
import io
import json
import os
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-temoin-gate")
os.environ.setdefault("DISABLE_SEED", "1")
passed = failed = 0
UTC = dt.timezone.utc
PARIS = ZoneInfo("Europe/Paris")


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
        from services import measure_window as _MWT  # noqa: E402 — the new rules from the start
        _MWT._since = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)   # (the old ones: test_rules_since)
    import auth
    import httpx
    import features.wallet_passes as WP
    import features.push_subscriptions as PS
    from features import automations as AU
    from features import campaign_learning as CL
    from features import fidclic_impact as FI
    from features import temoin as T
    from services import campaign_figures as CF

    db = server.db
    pushed = []
    server.dispatch_to_customer = lambda tid, cust, title, body, kind="campaign", url=None: (
        pushed.append((cust["id"], kind)) or {"sent": True})
    WP.notify_passes = lambda *a, **k: {"sent": 0}
    WP.notify_customer = lambda *a, **k: {}
    PS.fan_out_to_customer = lambda *a, **k: {"sent": 0}

    def http(method, url, headers=None, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    now = dt.datetime.now(UTC).replace(microsecond=0)
    today = now.astimezone(PARIS).date()
    iso = lambda d: d.isoformat()                       # noqa: E731
    for tid, slug in (("t1", "grand"), ("t2", "petit"), ("t3", "attrib")):
        db.tenants.insert_one({"id": tid, "slug": slug, "name": slug, "sector": "cafe", "plan": "vip",
                               "subscription_status": "active", "is_active": True})
        db.card_templates.insert_one({"tenant_id": tid, "programme": "stamps"})
        db.users.insert_one({"email": f"o@{slug}.fr", "role": "business_owner", "tenant_id": tid, "active": True})
    tok = lambda e, r, t: {"Authorization": "Bearer " + auth.create_access_token({"sub": e, "role": r, "tenant_id": t})}  # noqa: E731
    H1, H2 = tok("o@grand.fr", "business_owner", "t1"), tok("o@petit.fr", "business_owner", "t2")
    old = now - dt.timedelta(days=400)
    db.customers.insert_many([{"id": f"c{i:03d}", "tenant_id": "t1", "name": f"Client {i}", "visits": 2,
                               "created_at": old, "barcode_id": f"B{i}"} for i in range(260)])
    db.customers.insert_many([{"id": f"p{i:02d}", "tenant_id": "t2", "name": f"Petit {i}", "visits": 2,
                               "created_at": old, "barcode_id": f"P{i}"} for i in range(40)])

    def compose(h, **body):
        body.setdefault("title", "Une attention")
        body.setdefault("message", "Bonjour")
        body.setdefault("audience", {"mode": "all"})
        r = http("POST", "/api/owner/campaigns/compose", headers=h, json=body)
        return r, (db.campaigns.find_one({"id": r.json().get("id")}) if r.status_code == 200 else None)

    def offer(days, start=None):
        s = start or today
        return {"start_date": iso(s), "end_date": iso(s + dt.timedelta(days=days)), "all_day": True}

    print("Quand le témoin est tiré (composer)")
    r, c = compose(H1, kind="offre", offer=offer(10))
    check("260 clients, a 10-day offer: 39 held (15 %), 221 messaged", r.status_code == 200
          and r.json()["temoin"] == 39 and len(c["recipient_ids"]) == 221 and len(c["holdout_ids"]) == 39, r.json())
    r, c = compose(H1, kind="offre", offer=offer(5))
    check("a 5-day offer: nobody held, all 260 get it", r.json()["temoin"] == 0 and len(c["recipient_ids"]) == 260
          and not c.get("holdout_ids"), r.json())
    r, c = compose(H1, kind="nouveaute", visible_until=iso(today + dt.timedelta(days=7)))
    check("a nouveauté on the card 7 days: drawn", r.json()["temoin"] == 39, r.json())
    r, c = compose(H1, kind="nouveaute", visible_until=iso(today + dt.timedelta(days=6)))
    check("… 6 days: not drawn", r.json()["temoin"] == 0, r.json())
    r, c = compose(H1)
    check("no date of its own (21 days): drawn", r.json()["temoin"] == 39, r.json())
    later = now + dt.timedelta(days=3)
    r, c = compose(H1, kind="offre", offer=offer(8), schedule_at=later.isoformat())
    check("scheduled in 3 days, the offer ends in 8: 5 days from its send → nobody held",
          r.status_code == 200 and not c.get("holdout_ids"), r.json())
    r, c = compose(H2)
    check("a 40-client shop: nobody held, all 40 get it", r.json()["temoin"] == 0 and len(c["recipient_ids"]) == 40)

    print("Ce que le composer annonce")
    pv = lambda h, **b: http("POST", "/api/owner/campaigns/audience-preview", headers=h,   # noqa: E731
                             json={"audience": {"mode": "all"}, **b}).json()
    check("10-day end: 39 announced", pv(H1, ends_on=iso(today + dt.timedelta(days=10)))["temoin"] == 39)
    check("5-day end: 0 announced", pv(H1, ends_on=iso(today + dt.timedelta(days=5)))["temoin"] == 0)
    check("no end: 39 (21 days)", pv(H1)["temoin"] == 39)
    check("scheduled: counted from its send", pv(H1, ends_on=iso(today + dt.timedelta(days=8)),
                                                 schedule_at=later.isoformat())["temoin"] == 0)
    check("the small shop: 0", pv(H2)["temoin"] == 0)
    check("a garbled date is « no date », never a 500", pv(H1, ends_on="31/12")["temoin"] == 39)
    # the pentest's 500 (2026-12-09): a send « on » the calendar's last day
    for when in ("9999-12-31T23:59:59", "9999-12-31T23:59:59+00:00", "0001-01-01T00:00:00Z"):
        try:
            r = http("POST", "/api/owner/campaigns/audience-preview", headers=H1,
                     json={"audience": {"mode": "all"}, "schedule_at": when, "ends_on": "9999-12-31"})
            ok = r.status_code == 200 and isinstance(r.json().get("temoin"), int)
        except Exception as e:
            ok = repr(e)[:80]
        check(f"schedule_at {when}: an answer, never a 500", ok is True, ok)

    print("Clients › « Contacter (N) » et anciennes campagnes récurrentes")
    ids250 = [f"c{i:03d}" for i in range(250)]
    r = http("POST", "/api/owner/campaigns/send-to-group", headers=H1,
             json={"customer_ids": ids250, "name": "Coucou", "content": "Bonjour"})
    check("250 clients: 37 held", r.json()["temoin"] == 37, r.json())
    r = http("POST", "/api/owner/campaigns/send-to-group", headers=H1,
             json={"customer_ids": ids250[:20], "name": "Coucou", "content": "Bonjour"})
    check("20 clients: everyone gets it (the old minimum of 4 is gone)", r.json()["temoin"] == 0
          and r.json()["targeted_count"] == 20, r.json())
    big = server._dispatch_campaign_to_customers(db.tenants.find_one({"id": "t1"}), "Chaque lundi", "Bonjour",
                                                 list(db.customers.find({"tenant_id": "t1"}, {"_id": 0})), "scheduled")
    small = server._dispatch_campaign_to_customers(db.tenants.find_one({"id": "t2"}), "Chaque lundi", "Bonjour",
                                                   list(db.customers.find({"tenant_id": "t2"}, {"_id": 0})), "scheduled")
    check("an old recurring one: 39 held at 260, none at 40",
          len(db.campaigns.find_one({"id": big["id"]})["holdout_ids"]) == 39
          and not db.campaigns.find_one({"id": small["id"]})["holdout_ids"])

    print("Relances automatiques")
    row = {"id": "a-in", "tenant_id": "t1", "scenario": "inactive", "status": "active"}
    fixed = dt.datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
    drawn = [i for i in range(400) if T.holds_automation("t1", row, f"x{i}", fixed)]
    check("no offer: still 15 % per message (they fill up over weeks)", 45 <= len(drawn) <= 75, len(drawn))
    check("with an offer valid 5 days: never held",
          not any(T.holds_automation("t1", row, f"x{i}", fixed, fixed + dt.timedelta(days=5)) for i in drawn))
    check("… valid 7 days: the same draw",
          [i for i in range(400) if T.holds_automation("t1", row, f"x{i}", fixed, fixed + dt.timedelta(days=7))] == drawn)

    print("Mesuré sur la durée de la campagne")
    S = [f"s{i:03d}" for i in range(170)]
    Hd = [f"h{i:02d}" for i in range(30)]
    db.customers.insert_many([{"id": x, "tenant_id": "t1", "name": x, "created_at": old} for x in S + Hd])
    sent7 = now - dt.timedelta(days=30)
    d0 = sent7.astimezone(PARIS).date()
    db.campaigns.insert_one({"id": "w7", "tenant_id": "t1", "name": "Sept jours", "content": "x", "status": "sent",
                             "kind": "offre", "offer": {"start_date": iso(d0), "end_date": iso(d0 + dt.timedelta(days=7)),
                                                        "all_day": True},
                             "sent_at": sent7, "created_at": sent7, "recipient_ids": S, "holdout_ids": Hd,
                             "channels": {"push": True, "wallet": False}})
    for i, x in enumerate(S):
        if i % 10 < 4:
            db.visits.insert_one({"tenant_id": "t1", "customer_id": x, "amount_paid": 20.0, "visit_time": sent7 + dt.timedelta(days=3)})
        if i % 10 == 9:          # after the offer ended: not this campaign's any more
            db.visits.insert_one({"tenant_id": "t1", "customer_id": x, "amount_paid": 50.0, "visit_time": sent7 + dt.timedelta(days=10)})
    for i, x in enumerate(Hd):
        if i % 10 < 2:
            db.visits.insert_one({"tenant_id": "t1", "customer_id": x, "amount_paid": 20.0, "visit_time": sent7 + dt.timedelta(days=3)})
        if i % 10 == 9:
            db.visits.insert_one({"tenant_id": "t1", "customer_id": x, "amount_paid": 50.0, "visit_time": sent7 + dt.timedelta(days=10)})
    w7 = db.campaigns.find_one({"id": "w7"}, {"_id": 0})
    b = T.campaign_block("t1", w7, now)
    check("only the 7 days count: 40 % vs 20 %", b["sent"]["rate"] == 40.0 and b["temoin"]["rate"] == 20.0, b)
    check("+680 € ((8 € − 4 €) × 170), +34 clients, by the témoin",
          b["extra_revenue"] == 680.0 and b["extra_clients"] == 34 and b["method"] == "temoin" and b["enough"], b)
    check("its window is told: 7 days, result on its last day", b["window_days"] == 7
          and b["ready_on"][:10] == iso(d0 + dt.timedelta(days=7)), b)
    check("over 100 €: the € is the headline", b["headline"] == "euros")
    d = http("GET", "/api/owner/campaigns/w7/detail", headers=H1).json()["stats"]
    check("« Clients revenus » and « CA généré » use the same 7 days",
          d["came_back"] == 68 and d["revenue"] == 1360.0 and d["window_days"] == 7, d)

    f0 = (now - dt.timedelta(days=5)).astimezone(PARIS).date()
    fresh = dict(w7, id="w7b", sent_at=now - dt.timedelta(days=5),
                 offer={"start_date": iso(f0), "end_date": iso(f0 + dt.timedelta(days=7)), "all_day": True})
    fb = T.campaign_block("t1", fresh, now)
    check("inside its 7 days: in progress, the day it ends is given", fb["pending"] == 200 and fb["extra_revenue"] is None
          and fb["ready_on"][:10] == iso((now - dt.timedelta(days=5)).astimezone(PARIS).date() + dt.timedelta(days=7)), fb)
    nodate = {"id": "nd", "sent_at": now - dt.timedelta(days=18), "recipient_ids": S, "holdout_ids": Hd}
    check("no date of its own, sent 18 days ago: still measuring (21 days)",
          T.campaign_block("t1", nodate, now)["pending"] == 200)
    check("… sent 22 days ago: measured", T.campaign_block("t1", dict(nodate, sent_at=now - dt.timedelta(days=22)), now)["pending"] == 0)

    print("Toujours un chiffre (moins de 30 témoins mûrs)")
    L = [f"l{i:02d}" for i in range(60)]
    LH = [f"lh{i}" for i in range(10)]
    db.customers.insert_many([{"id": x, "tenant_id": "t1", "name": x, "created_at": old} for x in L + LH])
    legs = now - dt.timedelta(days=30)
    for i, x in enumerate(L):
        if i % 3 == 0:
            db.visits.insert_one({"tenant_id": "t1", "customer_id": x, "amount_paid": 20.0, "visit_time": legs + dt.timedelta(days=5)})
    leg = {"id": "leg", "tenant_id": "t1", "status": "sent", "sent_at": legs, "recipient_ids": L, "holdout_ids": LH}
    lb = T.campaign_block("t1", leg, now)
    check("an old send with 10 témoin: expected vs actual, a real number",
          lb["method"] == "attendus" and lb["extra_clients"] == 20 and lb["extra_revenue"] == 400.0, lb)
    check("never « pas encore assez de données »", "assez" not in json.dumps(lb).lower())
    for i in range(40):
        db.automation_log.insert_one({"id": f"ar-{i}", "tenant_id": "t1", "automation_id": "a-r", "scenario": "inactive",
                                      "customer_id": L[i], "sent_at": legs, "status": "sent"})
    for x in LH[:5]:
        db.automation_log.insert_one({"id": f"ar-{x}", "tenant_id": "t1", "automation_id": "a-r", "scenario": "inactive",
                                      "customer_id": x, "sent_at": legs, "status": "holdout"})
    ab = T.automation_block("t1", "a-r", now)
    check("a relance with 5 témoin so far: expected vs actual", ab and ab["method"] == "attendus"
          and ab["extra_clients"] is not None and ab["counts"] == {"sent": 40, "temoin": 5}, ab)
    check("headline: under 100 € the clients come first", T.headline(99.99) == "clients" and T.headline(100) == "euros"
          and T.headline(None) == "clients" and T.headline(-50) == "clients")

    print("Le même calcul partout : CA généré, Impact FidClic, l'apprentissage")
    db.customers.insert_many([{"id": f"x{i}", "tenant_id": "t3", "name": f"x{i}", "created_at": old} for i in range(1, 8)])
    s40 = now - dt.timedelta(days=40)
    e40 = s40.astimezone(PARIS).date()

    def camp(cid, who, at, **kw):
        db.campaigns.insert_one({"id": cid, "tenant_id": "t3", "name": cid, "content": "x", "status": "sent",
                                 "sent_at": at, "recipient_ids": [who], **kw})

    def visit(who, at, amount=30.0):
        v = {"id": f"v-{who}-{at.isoformat()}", "tenant_id": "t3", "customer_id": who, "amount_paid": amount, "visit_time": at}
        db.visits.insert_one(dict(v))
        return v

    camp("A14", "x1", s40, kind="offre", offer={"start_date": iso(e40), "end_date": iso(e40 + dt.timedelta(days=14)), "all_day": True})
    camp("B7", "x2", s40, kind="nouveaute", visible_until=iso(e40 + dt.timedelta(days=7)))
    camp("C0", "x3", s40)
    vA, vB, vC = visit("x1", s40 + dt.timedelta(days=10)), visit("x2", s40 + dt.timedelta(days=10)), visit("x3", s40 + dt.timedelta(days=18))
    s60 = now - dt.timedelta(days=60)
    e60 = s60.astimezone(PARIS).date()
    camp("D30", "x4", s60, kind="offre", offer={"start_date": iso(e60), "end_date": iso(e60 + dt.timedelta(days=30)), "all_day": True})
    s50 = now - dt.timedelta(days=50)
    camp("E2", "x4", s50, kind="offre", offer={"start_date": iso(s50.astimezone(PARIS).date()),
                                              "end_date": iso(s50.astimezone(PARIS).date() + dt.timedelta(days=2)), "all_day": True})
    vD = visit("x4", now - dt.timedelta(days=45))
    cams = list(db.campaigns.find({"tenant_id": "t3"}, {"_id": 0}))
    att = CF.attribution(db, "t3", cams)
    check("CA généré: day 10 of a 14-day offer counts", att["A14"]["revenue"] == 30.0, att)
    check("… day 10 of a 7-day nouveauté does not", att["B7"]["revenue"] == 0.0, att)
    check("… day 18 of a message with no date counts (21 days)", att["C0"]["revenue"] == 30.0, att)
    check("… a visit after a finished flash offer goes to the long offer still running",
          att["D30"]["revenue"] == 30.0 and att["E2"]["revenue"] == 0.0, att)

    # an anniversaire offer valid 7 days, a flash sale with no date of its own
    db.automations.insert_one({"id": "a-bd", "tenant_id": "t3", "scenario": "birthday", "status": "active"})
    for who, day in (("x5", 9), ("x6", 5)):
        at = now - dt.timedelta(days=30)
        db.automation_log.insert_one({"id": f"log-{who}", "tenant_id": "t3", "automation_id": "a-bd", "scenario": "birthday",
                                      "customer_id": who, "sent_at": at, "status": "sent",
                                      "offer_until": (at + dt.timedelta(days=7)).isoformat()})
        db.push_notifications.insert_one({"tenant_id": "t3", "customer_id": who, "type": "birthday", "sent_at": at,
                                          "automation_id": "a-bd", "log_id": f"log-{who}", "scenario": "birthday",
                                          "automatic": True})
    vE, vF = visit("x5", now - dt.timedelta(days=21)), visit("x6", now - dt.timedelta(days=25))
    db.push_notifications.insert_one({"tenant_id": "t3", "customer_id": "x7", "type": "flash_sale", "sent_at": now - dt.timedelta(days=30)})
    vG = visit("x7", now - dt.timedelta(days=12))
    got = {v["customer_id"]: src for v, src in FI.source_by_visit("t3", [vA, vB, vC, vD, vE, vF, vG])}
    check("Impact FidClic: the same windows as CA généré",
          got["x1"] == "campagnes" and got["x2"] is None and got["x3"] == "campagnes" and got["x4"] == "campagnes", got)
    check("… an anniversaire offer: its 7 days (day 9 no, day 5 yes)", got["x5"] is None and got["x6"] == "automatisations", got)
    check("… a flash sale with no date: 21 days (day 18 yes)", got["x7"] == "offres", got)
    ex = FI.explain("t3", [vD])
    check("… and the detail names the long offer", ex and (ex[0][3] or {}).get("campaign_id") == "D30", ex)

    m = CL.measure("t1", w7, now)
    check("the learning reads a 7-day campaign over its 7 days", m and m["mature"] and m["day"] == 7, m)
    y0 = (now - dt.timedelta(days=10)).astimezone(PARIS).date()
    young = dict(w7, sent_at=now - dt.timedelta(days=10),
                 offer={"start_date": iso(y0), "end_date": iso(y0 + dt.timedelta(days=7)), "all_day": True})
    check("… mature after 7 days, not 15", CL.measure("t1", young, now)["mature"])

    print("Paramètres")
    g = http("GET", "/api/owner/temoin", headers=H1).json()
    check("the rule is told: 15 %, 30 témoin, 7 days, 21 without a date",
          g["share"] == 15 and g["min_hold"] == 30 and g["min_window_days"] == 7 and g["no_duration_days"] == 21
          and "min_hold_send" not in g, g)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
