"""
PR B — a send with no groupe témoin still gets its number (user, 2026-12-09).

A campaign under 200 clients or under 7 days holds nobody back (PR A), and a
shop that switched the témoin off holds nobody either. Its result is EXPECTED
VS ACTUAL: the clients who came back in its window, minus the ones their own
habit said would come anyway. That habit is snapshotted once, at the send —
from what was known before it — and never moves after.

    which sends         group campaigns (2+ clients) with no témoin, sent
                        from the new rules' start (older ones stay as they
                        were: yesterday's figures never move); never one
                        client, never a draft
    the snapshot        written once at the send (composer, scheduled send,
                        Clients › « Contacter », the old triggers), or the
                        first time it is read; a later import of old visits
                        changes nothing
    campaign detail     « ≈ », counts only, why there was no témoin (small /
                        short / switched off), the result date while it runs
    Impact FidClic      pooled with the témoin sends: « mixte », both parts
                        shown; a manager sees only their establishment's
    Copilote, Produits  never « pas assez de clients », the estimated gain

    cd api && python3 tests/test_temoin_small_sends.py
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
os.environ.setdefault("JWT_SECRET", "test-secret-small-sends")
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
    from features import temoin as T, campaigns_page as CPG, copilot_tools as CT, product_actions as PA
    from features import wallet_passes as WP, push_subscriptions as PS

    db = server.db
    now = dt.datetime.now(UTC).replace(microsecond=0)
    MW._since = now - dt.timedelta(days=60)            # the new rules started 60 days ago
    server.dispatch_to_customer = lambda tid, cust, title, body, kind="campaign", url=None: {"sent": True}
    WP.notify_passes = lambda *a, **k: {"sent": 0}
    WP.notify_customer = lambda *a, **k: {}
    PS.fan_out_to_customer = lambda *a, **k: {"sent": 0}

    def http(method, url, headers=None, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    for tid in ("t1", "t2", "t3"):
        db.tenants.insert_one({"id": tid, "slug": tid, "name": tid, "sector": "cafe", "plan": "vip",
                               "subscription_status": "active", "is_active": True,
                               **({"branches": [{"id": "main", "name": "Centre"}, {"id": "b2", "name": "Gare"}]}
                                  if tid == "t1" else {})})
        db.card_templates.insert_one({"tenant_id": tid, "programme": "stamps"})
        db.users.insert_one({"email": f"o@{tid}.fr", "role": "business_owner", "tenant_id": tid, "active": True})
    db.users.insert_one({"email": "m@t1.fr", "role": "manager", "tenant_id": "t1", "active": True, "branch_ids": ["b2"]})
    tok = lambda e, r, t: {"Authorization": "Bearer " + auth.create_access_token({"sub": e, "role": r, "tenant_id": t})}  # noqa: E731
    H, H2 = tok("o@t1.fr", "business_owner", "t1"), tok("o@t2.fr", "business_owner", "t2")
    HM = tok("m@t1.fr", "manager", "t1")

    # -- clients: « reg » comes every week, « sleep » had not come for 200 days, « none » never came --
    sent = now - dt.timedelta(days=25)                 # no date of its own: 21 days, over
    db.customers.insert_many([{"id": c, "tenant_id": "t1", "name": c, "created_at": now - dt.timedelta(days=400),
                               "branch_id": "b2" if c == "sleep" else "main"}
                              for c in ("reg", "sleep", "none")])
    for k in range(20):
        db.visits.insert_one({"id": f"r{k}", "tenant_id": "t1", "customer_id": "reg", "amount_paid": 10.0,
                              "visit_time": sent - dt.timedelta(days=4 + 7 * k)})
    db.visits.insert_one({"id": "r-in", "tenant_id": "t1", "customer_id": "reg", "amount_paid": 10.0,
                          "visit_time": sent + dt.timedelta(days=3)})
    db.visits.insert_one({"id": "s-old", "tenant_id": "t1", "customer_id": "sleep", "amount_paid": 20.0,
                          "visit_time": sent - dt.timedelta(days=200)})
    db.visits.insert_one({"id": "s-in", "tenant_id": "t1", "customer_id": "sleep", "amount_paid": 20.0,
                          "visit_time": sent + dt.timedelta(days=5), "branch_id": "b2"})
    trio = ["reg", "sleep", "none"]
    db.campaigns.insert_one({"id": "k1", "tenant_id": "t1", "name": "Bonjour", "content": "x", "status": "sent",
                             "sent_at": sent, "recipient_ids": trio, "holdout_ids": []})

    print("Which sends")
    k1 = db.campaigns.find_one({"id": "k1"}, {"_id": 0})
    check("a sent group campaign with no témoin: yes", T.small_send(k1))
    check("one client: no", not T.small_send({**k1, "recipient_ids": ["reg"]}))
    check("a draft (never sent): no", not T.small_send({**k1, "sent_at": None, "status": "draft"}))
    check("a témoin campaign: no (its own block)", not T.small_send({**k1, "holdout_ids": ["x"]}))
    check("sent before the new rules: no (yesterday's figures never move)",
          not T.small_send({**k1, "sent_at": MW._since - dt.timedelta(seconds=1)}))
    check("sent at the very start of the rules: yes", T.small_send({**k1, "sent_at": MW._since}))
    check("no recipients at all: no", not T.small_send({**k1, "recipient_ids": []}))
    check("a bad date: no, never a crash", not T.small_send({**k1, "sent_at": "pas une date"}))

    print("\nThe habit snapshot")
    snap = T.snapshot("t1", k1)
    row = db.campaign_habits.find_one({"campaign_id": "k1"}, {"_id": 0})
    check("written once, for this shop", row and row["tenant_id"] == "t1" and row["n"] == 3, row)
    p = dict(row["p"]) if row else {}
    check("one chance per client, between 0 and 1", set(p) == set(trio) and all(0 <= x <= 1 for x in p.values()), p)
    check("the regular is far more expected than the sleeper or the one who never came",
          p.get("reg", 0) > p.get("sleep", 1) and p.get("reg", 0) > p.get("none", 1), p)
    check("expected = the sum of the chances", abs(row["expected"] - sum(p.values())) < 1e-9, row)
    before = dict(p)
    # an import of old visits after the send: the snapshot stays
    for k in range(10):
        db.visits.insert_one({"id": f"imp{k}", "tenant_id": "t1", "customer_id": "sleep", "amount_paid": 5.0,
                              "visit_time": sent - dt.timedelta(days=3 + 5 * k)})
    T.snapshot("t1", k1)
    check("taken again: unchanged (an import of old visits moves nothing)",
          dict(db.campaign_habits.find_one({"campaign_id": "k1"})["p"]) == before)
    check("…still one row", db.campaign_habits.count_documents({"campaign_id": "k1"}) == 1)
    check("snapshot() returns it", snap and snap.get("n") == 3, snap)
    check("a témoin campaign gets none", T.snapshot("t1", {**k1, "id": "kx", "holdout_ids": ["a"]}) is None
          and not db.campaign_habits.find_one({"campaign_id": "kx"}))
    check("another shop's id: nothing read from t1, nothing written",
          T.snapshot("t2", k1) is None and db.campaign_habits.count_documents({"campaign_id": "k1"}) == 1)

    print("\nThe campaign detail")
    r = http("GET", "/api/owner/campaigns/k1/detail", headers=H)
    b = ((r.json() or {}).get("stats") or {}).get("temoin")
    exp = sum(before.values())
    check("200 and a result block", r.status_code == 200 and b, r.text[:300])
    b = b or {}
    check("« ≈ » (expected vs actual), no témoin", b.get("method") == "attendus" and b.get("counts") == {"sent": 3, "temoin": 0}, b)
    check("2 of 3 came back", (b.get("sent") or {}).get("came") == 2 and (b.get("sent") or {}).get("n") == 3, b.get("sent"))
    check("expected = the snapshot's", b.get("expected_clients") == round(exp, 1), (b.get("expected_clients"), exp))
    check("+clients = came − expected", b.get("extra_clients") == round(2 - exp), b)
    check("+€ = those clients × 15 € a visitor", b.get("extra_revenue") == round((2 - exp) * 15.0, 2), b)
    check("under 100 €: the clients lead", b.get("headline") == "clients", b)
    check("why no témoin: a small send", b.get("why") == "small", b)
    check("its window: 21 days, over", b.get("window_days") == 21 and not b.get("pending"), b)
    check("never « enough » (that is a témoin's word)", b.get("enough") is False, b)
    check("counts only, no names", not any(x in str(b) for x in trio), b)
    check("another shop: 404", http("GET", "/api/owner/campaigns/k1/detail", headers=H2).status_code == 404)

    print("\nWhile it runs")
    db.campaigns.insert_one({"id": "k2", "tenant_id": "t1", "name": "En cours", "content": "x", "status": "sent",
                             "sent_at": now - dt.timedelta(days=2), "recipient_ids": trio,
                             "visible_until": now + dt.timedelta(days=8)})
    b2 = http("GET", "/api/owner/campaigns/k2/detail", headers=H).json()["stats"]["temoin"]
    check("pending, no number yet, the result date", b2["pending"] == 3 and b2.get("extra_clients") is None
          and b2.get("ready_on", "").startswith((now + dt.timedelta(days=8)).date().isoformat()), b2)
    check("…and the snapshot is already there (taken on first read)", db.campaign_habits.find_one({"campaign_id": "k2"}))
    db.campaigns.insert_one({"id": "k3", "tenant_id": "t1", "name": "Court", "content": "x", "status": "sent",
                             "sent_at": now - dt.timedelta(days=10), "recipient_ids": ["reg", "sleep"],
                             "visible_until": now - dt.timedelta(days=7)})
    b3 = http("GET", "/api/owner/campaigns/k3/detail", headers=H).json()["stats"]["temoin"]
    check("a 3-day campaign: why = short", b3["why"] == "short", b3)

    print("\nOld sends stay as they were")
    db.campaigns.insert_one({"id": "k0", "tenant_id": "t1", "name": "Vieux", "content": "x", "status": "sent",
                             "sent_at": MW._since - dt.timedelta(days=5), "recipient_ids": trio})
    st0 = http("GET", "/api/owner/campaigns/k0/detail", headers=H).json()["stats"]
    check("no result block, as before", st0.get("temoin") is None, st0.get("temoin"))
    check("no snapshot written", not db.campaign_habits.find_one({"campaign_id": "k0"}))

    print("\nTémoin switched off: still a number")
    db.customers.insert_many([{"id": f"z{i:03d}", "tenant_id": "t3", "name": f"Z{i}", "created_at": now - dt.timedelta(days=400)}
                              for i in range(240)])
    db.tenants.update_one({"id": "t3"}, {"$set": {"temoin": {"enabled": False}}})
    H3 = tok("o@t3.fr", "business_owner", "t3")
    r = http("POST", "/api/owner/campaigns/compose", headers=H3,
             json={"title": "Pour tous", "message": "Bonjour", "audience": {"mode": "all"}})
    cid3 = r.json().get("id")
    c3 = db.campaigns.find_one({"id": cid3}, {"_id": 0}) or {}
    check("240 clients, témoin off: nobody held", r.status_code == 200 and not c3.get("holdout_ids")
          and len(c3.get("recipient_ids") or []) == 240, r.text[:200])
    check("the snapshot is taken at the send (composer)", db.campaign_habits.find_one({"campaign_id": cid3}))
    b4 = http("GET", f"/api/owner/campaigns/{cid3}/detail", headers=H3).json()["stats"]["temoin"]
    check("its block: « ≈ », why = off", b4 and b4["method"] == "attendus" and b4["why"] == "off", b4)

    print("\nThe other ways a send leaves")
    db.customers.insert_many([{"id": f"y{i}", "tenant_id": "t2", "name": f"Y{i}", "created_at": now - dt.timedelta(days=90)}
                              for i in range(5)])
    r = http("POST", "/api/owner/campaigns/compose", headers=H2,
             json={"title": "Plus tard", "message": "Bonjour", "audience": {"mode": "all"},
                   "schedule_at": (now + dt.timedelta(minutes=5)).isoformat()})
    sid = r.json().get("id")
    check("scheduled: no snapshot before it leaves", r.status_code == 200 and not db.campaign_habits.find_one({"campaign_id": sid}),
          r.text[:200])
    CPG.run_due(now + dt.timedelta(minutes=6))
    sh = db.campaign_habits.find_one({"campaign_id": sid}) or {}
    check("…taken when it leaves, dated by its real send",
          sh.get("n") == 5 and MW.aware(sh.get("sent_at")) == now + dt.timedelta(minutes=6), sh)
    r = http("POST", "/api/owner/campaigns/send-to-group", headers=H2,
             json={"name": "Groupe", "content": "Bonjour", "customer_ids": ["y0", "y1", "y2"]})
    typed = db.campaigns.find_one({"tenant_id": "t2", "name": "Groupe"}, {"_id": 0}) or {}
    check("Clients › « Contacter (3) »: snapshot taken", r.status_code == 200
          and db.campaign_habits.find_one({"campaign_id": typed.get("id")}), r.text[:200])
    server._dispatch_campaign_to_customers(db.tenants.find_one({"id": "t2"}), "Rappel", "x",
                                           list(db.customers.find({"tenant_id": "t2"}, {"_id": 0})), "manual")
    trig = db.campaigns.find_one({"tenant_id": "t2", "name": "Rappel"}, {"_id": 0}) or {}
    check("an old trigger send: snapshot taken", db.campaign_habits.find_one({"campaign_id": trig.get("id")}))
    one = http("POST", "/api/owner/campaigns/send-to-group", headers=H2,
               json={"name": "Seul", "content": "Bonjour", "customer_ids": ["y4"]})
    solo = db.campaigns.find_one({"tenant_id": "t2", "name": "Seul"}, {"_id": 0}) or {}
    check("a message to one client: no snapshot", one.status_code == 200
          and not db.campaign_habits.find_one({"campaign_id": solo.get("id")}))

    print("\nAnalyses › Impact FidClic: pooled with the témoin sends")
    # a témoin campaign in t1: 40 messaged (half came back), 30 témoin (a third came back)
    tc = [f"q{i:02d}" for i in range(70)]
    tsent = now - dt.timedelta(days=30)
    db.customers.insert_many([{"id": c, "tenant_id": "t1", "name": c, "created_at": now - dt.timedelta(days=400),
                               "branch_id": "main"} for c in tc])
    for i, c in enumerate(tc):
        if (i < 40 and i % 2 == 0) or (i >= 40 and i % 3 == 0):
            db.visits.insert_one({"id": f"tv{i}", "tenant_id": "t1", "customer_id": c, "amount_paid": 12.0,
                                  "visit_time": tsent + dt.timedelta(days=4), "branch_id": "main"})
    db.campaigns.insert_one({"id": "kt", "tenant_id": "t1", "name": "Témoin", "content": "x", "status": "sent",
                             "sent_at": tsent, "recipient_ids": tc[:40], "holdout_ids": tc[40:]})
    u = T.period("t1", now - dt.timedelta(days=40), now, now)
    parts = u.get("parts") or {}
    check("both kinds: « mixte »", u.get("method") == "mixte", u.get("method"))
    check("the témoin part is the témoin campaign alone", (parts.get("temoin") or {}).get("method") == "temoin"
          and (parts.get("temoin") or {}).get("sent", {}).get("n") == 40, parts.get("temoin"))
    check("the « ≈ » part is the small sends (k1, k3: done)", (parts.get("attendus") or {}).get("method") == "attendus"
          and (parts.get("attendus") or {}).get("sent", {}).get("n") == 5, parts.get("attendus"))
    check("the total adds both", u.get("extra_revenue") == round(parts["temoin"]["extra_revenue"] + parts["attendus"]["extra_revenue"], 2)
          and u.get("extra_clients") == parts["temoin"]["extra_clients"] + parts["attendus"]["extra_clients"], u)
    check("k2 still running: pending", u.get("pending", 0) >= 3, u.get("pending"))
    check("by campagnes: the same pooling", (u.get("by") or {}).get("campagnes", {}).get("method") == "mixte", u.get("by"))
    only = T.period("t1", now - dt.timedelta(days=27), now, now)
    check("a period with only small sends: « ≈ »", only.get("method") == "attendus", only.get("method"))
    old = T.period("t1", MW._since - dt.timedelta(days=30), MW._since, now)
    check("a period from before the rules: nothing new in it", not (old.get("parts") or {}).get("attendus")
          and old.get("extra_clients") in (None, 0), old)
    mine = T.period("t1", now - dt.timedelta(days=40), now, now, {"sleep"})
    check("a manager's clients only (Gare): the sleeper's sends alone",
          (mine.get("sent") or {}).get("n") == 2 and mine.get("method") == "attendus", mine)
    r = http("GET", "/api/owner/analyses?tab=vue&days=40", headers=H)
    up = (((r.json() or {}).get("data") or {}).get("impact") or {}).get("uplift") or {}
    check("Analyses: 200, the pooled figure", r.status_code == 200 and up.get("method") == "mixte", r.text[:300])
    r = http("GET", "/api/owner/analyses?tab=vue&days=40", headers=HM)
    upm = (((r.json() or {}).get("data") or {}).get("impact") or {}).get("uplift") or {}
    check("…the Gare manager: only Gare's clients", r.status_code == 200 and (upm.get("sent") or {}).get("n", 0) <= 2, upm)
    r = http("GET", "/api/owner/analyses?tab=vue&days=40", headers=H3)
    up3 = (((r.json() or {}).get("data") or {}).get("impact") or {}).get("uplift") or {}
    check("témoin off: the panel still has its figure (not « pas mesuré »)", r.status_code == 200 and up3.get("enabled") is False
          and "pending" in up3, up3)

    print("\nCopilote and « Produits qui font revenir »")
    from features import store_scope as S

    class Tok:
        tenant_id, role, email = "t1", "business_owner", "o@t1.fr"
    ctx = CT.Ctx(token=Tok(), request=None, scope=S.resolve(Tok(), None, "all"), now=now)
    if True:
        try:
            out, _ = CT.t_campagnes(ctx, {"du": (now - dt.timedelta(days=30)).date().isoformat(), "au": now.date().isoformat()})
        except Exception as exc:                   # noqa: BLE001
            out = {"error": repr(exc)}
        text = str(out)
        check("never « pas assez de clients »", "pas assez" not in text, text[:400])
        k1row = next((x for x in out.get("campagnes", []) if x.get("nom") == "Bonjour"), {}) if isinstance(out, dict) else {}
        check("k1: « estimé d'après leurs habitudes », with its gain", k1row.get("groupe_temoin", "").startswith("estimé")
              and "gain_estime_eur" in k1row, k1row)
    db.campaigns.update_one({"id": "k1"}, {"$set": {"template": PA.OS_PREFIX + "croissant"}})
    got = PA.tests("t1", ["croissant"], now)
    g = got.get("croissant") or {}
    check("a product test sent small: its « ≈ » rate, no témoin rate", g.get("method") == "attendus"
          and g.get("temoin_rate") is None and g.get("expected_rate") is not None, g)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
