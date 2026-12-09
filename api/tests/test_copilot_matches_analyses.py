"""
Le Copilote et Analyses disent le même chiffre (user, 2026-12-09).

On Royal Trim the Copilote answered « 207 visites, 4 596 € le mois précédent »
where Analyses, on 1–9 novembre, shows 213 visites and 4 733 €. The Copilote
had cut the 9 November at the hour of the question (today is not over either),
which compares fairly, and said so nowhere. And « les 30 derniers jours » began
at the hour of the question where Analyses begins at midnight.

    every period reads the figures Analyses reads for it
    the period before is given whole, with its dates: what Analyses shows
    when today is not over, the evolution is « à la même heure », and says so
    the prompt and the answer without a model say it too

    cd api && python3 tests/test_copilot_matches_analyses.py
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
os.environ.setdefault("JWT_SECRET", "test-secret-copilot-match")
for k in ("ANTHROPIC_API_KEY", "GROQ_API_KEY", "NVIDIA_API_KEY", "LLM_PROVIDER", "LLM_MODEL"):
    os.environ.pop(k, None)

UTC = dt.timezone.utc
passed = failed = 0


def check(label, cond, info=None):
    global passed, failed
    passed += bool(cond)
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or info is None else f"  → {str(info)[:700]}"))


with mongomock.patch(servers=(("localhost", 27017),)):
    with contextlib.redirect_stdout(io.StringIO()):
        import server                      # noqa: F401
    import auth
    import httpx
    from features import analyses as A, copilot as K, copilot_tools as CT, period as P
    from features import store_scope as S, insights_page as E
    from services import llm

    db = server.db
    PARIS = P.PARIS

    def at_paris(y, m, d, h=12, mi=0):
        return dt.datetime(y, m, d, h, mi, tzinfo=PARIS).astimezone(UTC)

    def clock(now):
        CT.NOW = lambda: now
        A._now = lambda: now
        K._now = lambda: now
        E._now = lambda: now

    now = at_paris(2026, 12, 9, 16, 40)                     # a Wednesday, the shop still open
    clock(now)

    def T(store=None):
        return type("TD", (), {"email": "o@rt.fr", "role": "business_owner", "tenant_id": "rt", "view_by": None, "view_only": False})()

    class Req:
        def __init__(self, store=None):
            self.query_params, self.headers = ({"store": store} if store else {}), {}

    db.tenants.insert_one({"id": "rt", "slug": "rt", "name": "Royal Test", "sector": "salon", "plan": "vip", "is_active": True,
                           "subscription_status": "active",
                           "branches": [{"id": "lib", "name": "Liberté"}, {"id": "pal", "name": "Palissy"}]})
    db.users.insert_one({"email": "o@rt.fr", "role": "business_owner", "tenant_id": "rt", "active": True})
    for i in range(6):
        db.customers.insert_one({"id": f"c{i}", "tenant_id": "rt", "name": f"C{i}", "branch_id": "lib" if i % 2 == 0 else "pal",
                                 "deleted_at": None, "visits": 5, "created_at": at_paris(2026, 9, 1)})
    n = [0]

    def visit(when, amount=20.0, store="lib"):
        n[0] += 1
        db.visits.insert_one({"id": f"v{n[0]}", "tenant_id": "rt", "customer_id": f"c{n[0] % 6}", "branch_id": store,
                              "amount_paid": amount, "visit_time": when})

    for d in range(1, 10):                                  # 1–9 November: two a day at 11:00 and 15:00, other store too
        visit(at_paris(2026, 11, d, 11), 22.0); visit(at_paris(2026, 11, d, 15), 25.0); visit(at_paris(2026, 11, d, 12), 30.0, "pal")
    for h in (17, 18, 19):                                  # the 9 November, after 16:40
        visit(at_paris(2026, 11, 9, h), 40.0)
    visit(at_paris(2026, 11, 9, 23, 59), 7.0)               # its last minute
    visit(at_paris(2026, 11, 10, 0, 0), 900.0)              # the 10th: never in it
    for d in range(1, 10):                                  # December so far
        visit(at_paris(2026, 12, d, 10), 21.0)
    for h in (9, 20):                                       # 30 days back: 10 Nov 09:00 and 20:00 both in Analyses' 30 days
        visit(at_paris(2026, 11, 10, h), 11.0)
    for d in (20, 21, 28):
        visit(at_paris(2026, 11, d, 14), 33.0)
    for d in (2, 5, 24, 25, 31):                            # October (the 25th: clocks change), with a 1–9 of its own
        visit(at_paris(2026, 10, d, 13), 19.0)
    for h in (9, 18):                                       # yesterday, before and after 16:40
        visit(at_paris(2026, 12, 8, h), 5.0)

    def scope(store=None):
        return S.resolve(T(), Req(store))

    def ask(args, store="lib", when=None):
        r = CT.run(T(), Req(store), scope(store), "chiffres", args, when or now)
        assert r["ok"], r
        return r["data"]

    def page(store="lib", **kw):
        kw.setdefault("days", 30)
        for k in ("date_from", "date_to"):
            kw.setdefault(k, None)
        d = A.analyses(tab="vue", request=Req(store), token_data=T(), **kw)["data"]
        s = {x["key"]: x for x in d["strip"]}
        return s

    STRIP = page()
    VK = next(k for k in STRIP if k in ("visits", "visites", "total_visits"))
    RK = next(k for k in STRIP if k in ("revenue", "ca"))

    def same(label, got, strip):
        check(label, (got["visites"], round(got["chiffre_affaires_eur"])) == (strip[VK]["value"], round(strip[RK]["value"])),
              (got["visites"], got["chiffre_affaires_eur"], strip[VK]["value"], strip[RK]["value"]))

    # ------------------------------------------------------------------ the bug
    print("« Ce mois-ci » : le mois d'avant, comme Analyses le montre")
    m = ask({"periode": "ce mois"})
    same("December so far = Analyses « Ce mois-ci »", m, page(date_from="2026-12-01", date_to="2026-12-09"))
    prev = m["periode_precedente"]
    nov = page(date_from="2026-11-01", date_to="2026-11-09")
    same("the period before = Analyses on 1–9 novembre, the whole 9th in it", prev, nov)
    check("…22 visits, its 23:59 in and the 10th's midnight out", prev["visites"] == 22, prev)
    check("…with its dates", (prev.get("du"), prev.get("au")) == ("2026-11-01", "2026-11-09"), prev)
    cut = m.get("comparaison_a_la_meme_heure") or {}
    check("today not over: the same hour's figures are beside it", cut.get("visites") == 18, cut)
    check("…and until when is said (9 novembre, 16 h 40)", "09/11/2026" in str(cut.get("jusqu_a")) and "16" in str(cut.get("jusqu_a")), cut)
    want = round((m["visites"] - cut.get("visites", 1)) / (cut.get("visites") or 1) * 100)
    check("…the evolution compares with the same hour", m["evolution_visites_pct"] == want, (m["evolution_visites_pct"], want))

    # ------------------------------------------------------------------ every period the page offers
    print("\nLes autres périodes")
    for days in (7, 30, 90, 365):
        words = {7: "7 derniers jours", 30: "30 derniers jours", 90: "90 derniers jours", 365: "12 derniers mois"}[days]
        if days != 365:
            same(f"« {words} » = Analyses {days} jours", ask({"periode": words}), page(days=days))
    d30 = K.period_of("30 derniers jours", now)
    check("« 30 derniers jours » begins at midnight in Paris, 30 days with today",
          d30["start"] == P.window(30, now)[0] and d30["end"] == now, d30)
    for days in (7, 30):
        sp, pr = P.span(days, now=now), K.period_of(f"{days} derniers jours", now)
        check(f"« {days} derniers jours »: the period before is Analyses' own",
              abs(pr["prev_start"] - sp.prev_start) < dt.timedelta(seconds=1)
              and abs(pr["prev_end"] - sp.prev_end) < dt.timedelta(seconds=1), (pr, sp))
    lm = ask({"periode": "le mois dernier"})
    same("« le mois dernier » = Analyses novembre 2026", lm, page(date_from="2026-11-01", date_to="2026-11-30"))
    same("…its month before = Analyses octobre 2026 (the clocks changed)", lm["periode_precedente"],
         page(date_from="2026-10-01", date_to="2026-10-31"))
    check("…a finished month is never « à la même heure »", "comparaison_a_la_meme_heure" not in lm, lm)
    r9 = ask({"du": "2026-11-01", "au": "2026-11-09"})
    same("« du 1er au 9 novembre » = Analyses", r9, nov)
    same("…the period before is Analyses' (1–9 octobre)", r9["periode_precedente"], page(date_from="2026-10-01", date_to="2026-10-09"))
    check("…dates given", (r9["periode_precedente"]["du"], r9["periode_precedente"]["au"]) == ("2026-10-01", "2026-10-09"), r9)
    r_live = ask({"du": "2026-12-01", "au": "2026-12-09"})
    check("« du 1er au 9 décembre » with today in it reads like « ce mois »",
          (r_live["visites"], r_live["periode_precedente"], r_live.get("comparaison_a_la_meme_heure")) ==
          (m["visites"], prev, m.get("comparaison_a_la_meme_heure")), r_live)
    td = ask({"periode": "aujourd'hui"})
    check("« aujourd'hui »: yesterday whole, and at the same hour", td["periode_precedente"]["visites"] == 3
          and td["comparaison_a_la_meme_heure"]["visites"] == 2, td)
    wk = ask({"periode": "cette semaine"})
    check("« cette semaine »: last Monday to Wednesday whole, and at the same hour",
          (wk["periode_precedente"]["du"], wk["periode_precedente"]["au"]) == ("2026-11-30", "2026-12-02")
          and wk.get("comparaison_a_la_meme_heure"), wk)
    old = ask({"du": "2023-01-01", "au": "2023-01-05"})
    check("older than the shop: since the day it came, never an error", old["arrivee_fidclic"] and old["du"] == "2026-10-02", old)

    print("\nLes autres établissements, les autres mois")
    p_ = ask({"periode": "ce mois"}, store="pal")
    same("Palissy: its own figures", p_["periode_precedente"], page(store="pal", date_from="2026-11-01", date_to="2026-11-09"))
    late = at_paris(2026, 3, 31, 18)
    clock(late)
    x = K.period_of("ce mois", late)
    sp = P.span(date_from="2026-03-01", date_to="2026-03-31", now=late)
    check("31 mars: against 1–28 février, as Analyses", (x["prev_start"], x["prev_end"]) == (sp.prev_start, sp.prev_end), (x, sp))
    first = at_paris(2026, 12, 1, 0, 0)
    x = K.period_of("ce mois", first)
    check("the 1st at midnight: an empty period, never a negative one", x["start"] <= x["end"] and x["prev_start"] <= x["prev_end"], x)
    clock(now)

    # ------------------------------------------------------------------ CA FidClic
    print("\nImpact FidClic : la même règle")
    r = CT.run(T(), Req("lib"), scope("lib"), "impact_fidclic", {"periode": "ce mois"}, now)["data"]
    check("its period before: the whole 1–9 novembre", (r["periode_precedente"]["du"], r["periode_precedente"]["au"]) == ("2026-11-01", "2026-11-09"), r)
    check("…and « à la même heure » beside it", "jusqu_a" in (r.get("comparaison_a_la_meme_heure") or {}), r)

    # ------------------------------------------------------------------ what the model reads, what is said without it
    print("\nCe que l'IA lit, ce qui est dit sans elle")
    def http(method, url, **kw):
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers={"Authorization": "Bearer " + auth.create_access_token(
                    {"sub": "o@rt.fr", "role": "business_owner", "tenant_id": "rt"}), "X-FidClic-Store": "lib"}, **kw)
        return asyncio.get_event_loop().run_until_complete(go())
    seen = []
    llm._force_complete = lambda system, user, **kw: (seen.append((system, user)), '{"reponse": "ok"}')[1]
    http("POST", "/api/owner/copilot/chat", json={"message": "et ce mois-ci ?"})
    system, user = seen[0]
    check("the prompt asks for the dates of the period before", "dates de la période précédente" in system, system[:300])
    check("…and for « à la même heure »", "à la même heure" in system)
    check("the facts carry it: 1–9 November whole, with its dates", "2026-11-09" in user or "09/11/2026" in user, user[:600])
    llm._force_complete = lambda system, user, **kw: None
    out = http("POST", "/api/owner/copilot/chat", json={"message": "mes résultats ce mois-ci"}).json()
    check("without a model: the dates are said", "01/11/2026" in out["reply"] and "09/11/2026" in out["reply"], out.get("reply"))
    check("…and « à la même heure »", "à la même heure" in out["reply"], out.get("reply"))

    # ------------------------------------------------------------------ every page (user, 2026-12-09)
    print("« 7 derniers jours » : le même chiffre sur la page FidClic IA, la Carte, le Catalogue, le Dashboard")
    from features import loyalty_card as LC, catalogue_page as CAT, dashboard_home as DH
    LC._now = CAT._now = DH._now = lambda: now
    visit(at_paris(2026, 12, 2, 20), 60.0)                  # inside « 168 h back », the day before Analyses' 7 days
    visit(at_paris(2026, 11, 9, 8), 60.0)                   # the same for 30 days
    visit(at_paris(2026, 12, 3, 0, 0), 4.0)                 # the first minute of the first day
    for days in (7, 30, 90):
        strip, cards = page(days=days), {c["key"]: c for c in K.activity("rt", days, now, scope("lib"))["cards"]}
        check(f"FidClic IA, {days} jours: visits, revenue = Analyses",
              (cards["visits"]["value"], round(cards["revenue"]["value"])) == (strip[VK]["value"], round(strip[RK]["value"])),
              (cards["visits"]["value"], cards["revenue"]["value"], strip[VK]["value"], strip[RK]["value"]))
        check("…their evolutions too", (cards["visits"]["delta"], cards["revenue"]["delta"])
              == (strip[VK]["delta_pct"], strip[RK]["delta_pct"]), (cards["visits"]["delta"], strip[VK]["delta_pct"]))
        check("…the chat says the same", K.period_figures("rt", K.period_of(f"{days} derniers jours", now), scope("lib"))["visits"]
              == cards["visits"]["value"])
        check("…the bars add up to the figure", sum(cards["visits"]["series"]) == cards["visits"]["value"], cards["visits"]["series"])
        card = LC.card_stats(days=days, token_data=T(), request=Req("lib"))["qr_scans"]
        check(f"Carte de fidélité, {days} jours: visits = Analyses", card["value"] == strip[VK]["value"], (card, strip[VK]))
    week = K.activity("rt", 7, now, scope("lib"))["cards"][0]["series"]
    check("7 bars = 7 days in Paris, the first one 3 décembre", week[0] == 2 and len(week) == 7, week)
    home = DH.overview(request=Req("lib"), days=7, date_from=None, date_to=None, token_data=T())
    check("Tableau de bord, 7 jours = Analyses", str(page(days=7)[VK]["value"]) in str(home), home.keys())
    late = at_paris(2026, 12, 9, 0, 20)                     # just after midnight: UTC is still the 8th
    clock(late)
    check("just after midnight: 7 Paris days, never 8", [x["value"] for x in K.activity("rt", 7, late, scope("lib"))["cards"][:1]]
          == [page(days=7)[VK]["value"]])
    clock(now)
    m7 = ask({"periode": "7 derniers jours"})
    b7 = m7["periode_precedente"]
    same("the 7 days before = Analyses on those very dates", b7, page(date_from=b7["du"], date_to=b7["au"]))
    early = at_paris(2026, 12, 9, 9, 0)                     # 9 h in the morning: the 26th before 15 h counts too
    visit(at_paris(2026, 11, 26, 10), 8.0)
    clock(early)
    e7 = ask({"periode": "7 derniers jours"}, when=early)["periode_precedente"]
    same("…asked at 9 h: the first of those days is whole", e7, page(date_from="2026-11-26", date_to="2026-12-02"))
    clock(now)
    check("…7 whole days", (b7["du"], b7["au"]) == ("2026-11-26", "2026-12-02"), b7)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
