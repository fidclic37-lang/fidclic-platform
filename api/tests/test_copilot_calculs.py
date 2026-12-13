"""
« Comment c'est calculé » (user, 2026-12-09): the Copilote said « 28 visites »
and, asked how it counted them, that it did not know. Every figure of the
platform now has its rule in one list (features/calculs.json) that the « ? »
bubbles, the page « Comment c'est calculé » and the Copilote all read — the
Copilote with the shop's own numbers, and never « je ne sais pas ».

Run: cd api && /usr/local/bin/python3 tests/test_copilot_calculs.py
"""
import asyncio
import contextlib
import datetime as dt
import io
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-calculs")
os.environ.setdefault("DISABLE_SEED", "1")
passed = failed = 0
UTC = dt.timezone.utc


def check(label, cond, show=None):
    global passed, failed
    cond = bool(cond)
    if not cond and show is not None:
        print("    →", str(show)[:1200])
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        import server
    import auth
    import httpx
    from features import calculs as C
    from features import clients_page as CP
    from features import copilot as K
    from features import copilot_tools as CT
    from features import insights_page as E
    from features import role_perms as RP
    from features import store_scope as S
    from services import llm

    db = server.db
    now = dt.datetime(2026, 12, 9, 10, tzinfo=UTC)           # a Wednesday, 11:00 in Paris
    clock = {"t": now}

    def tick():
        clock["t"] += dt.timedelta(seconds=1)
        return clock["t"]
    K._now = tick
    CT.NOW = lambda: now
    C.NOW = lambda: now
    K.weather_forecast = lambda pos: None
    K.events_nearby = lambda *a: {}

    def http(method, url, headers=None, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    def tok(email, role, tid):
        return {"Authorization": "Bearer " + auth.create_access_token({"sub": email, "role": role, "tenant_id": tid})}

    def T(email, role, tid):
        return type("TD", (), {"email": email, "role": role, "tenant_id": tid, "view_by": None, "view_only": False})()

    # ---------------------------------------------------------------- a shop
    db.tenants.insert_many([
        {"id": "t", "slug": "t", "name": "Chez Test", "sector": "restaurant", "plan": "vip", "is_active": True,
         "subscription_status": "active", "branches": [{"id": "b1", "name": "Centre"}, {"id": "b2", "name": "Gare"}]},
        {"id": "x", "slug": "x", "name": "Autre", "sector": "restaurant", "plan": "vip", "is_active": True},
    ])
    db.users.insert_many([
        {"email": "o@t.fr", "role": "business_owner", "tenant_id": "t", "active": True},
        {"email": "o@x.fr", "role": "business_owner", "tenant_id": "x", "active": True},
        # a manager without Analyses, Insights or Clients
        {"email": "m@t.fr", "role": "manager", "tenant_id": "t", "active": True,
         "branch_ids": ["b1", "b2"],
         "perms": {b: {p: ("edit" if p == "ai" else "none") for p in RP.PAGE_KEYS} for b in ("b1", "b2")}},
    ])
    O, M, X = tok("o@t.fr", "business_owner", "t"), tok("m@t.fr", "manager", "t"), tok("o@x.fr", "business_owner", "x")
    OT = T("o@t.fr", "business_owner", "t")
    for i in range(60):
        seen = now - dt.timedelta(days=(i * 2) % 110 + 1)
        db.customers.insert_one({"id": f"c{i}", "tenant_id": "t", "name": f"Client {i}", "branch_id": "b1" if i % 3 else "b2",
                                 "visits": 1 + i % 6, "points": 10, "total_amount_paid": 20.0 * (1 + i % 6),
                                 "created_at": now - dt.timedelta(days=200), "last_visit_date": seen, "deleted_at": None})
    # visits: each day of the last 8 weeks, as many as the weekday says (none on Mondays)
    per_wd = {0: 0, 1: 20, 2: 22, 3: 24, 4: 30, 5: 50, 6: 24}
    n = 0
    for back in range(1, 60):
        day = now - dt.timedelta(days=back)
        for j in range(per_wd[day.weekday()]):
            db.visits.insert_one({"id": f"v{n}", "tenant_id": "t", "customer_id": f"c{n % 60}", "amount_paid": 20.0,
                                  "branch_id": "b1" if n % 3 else "b2", "visit_time": day})
            n += 1
    db.visits.insert_one({"id": "vx", "tenant_id": "x", "customer_id": "x1", "amount_paid": 987.0,
                          "visit_time": now - dt.timedelta(days=2)})

    db.visits.update_many({"tenant_id": "t", "customer_id": {"$in": ["c1", "c2"]}},
                          {"$set": {"items": [{"name": "Café", "qty": 2, "price": 10.0, "line_total": 20.0}]}})
    db.campaigns.insert_one({"id": "k1", "tenant_id": "t", "name": "Relance", "status": "sent", "kind": "message",
                             "sent_at": now - dt.timedelta(days=20), "recipient_ids": [f"c{i}" for i in range(20)], "holdout_ids": []})
    db.automations.insert_one({"id": "a1", "tenant_id": "t", "scenario": "birthday", "name": "Anniversaire",
                               "status": "active", "trigger": {}, "message": "Joyeux anniversaire"})
    db.referral_redemptions.insert_one({"tenant_id": "t", "referrer_customer_id": "c1", "referee_customer_id": "c2",
                                        "created_at": now - dt.timedelta(days=10)})
    db.rewards_redeemed.insert_one({"id": "r1", "tenant_id": "t", "customer_id": "c1", "reward_name": "Café offert",
                                    "redeemed_at": now - dt.timedelta(days=5), "branch_id": "b1", "status": "redeemed"})

    shop = E.Shop("t", now, S.resolve(OT, None))
    fc = K.forecast_week(shop)
    mean = fc["mean"]
    shown = str(round(mean))
    figs = C.load()

    # ---------------------------------------------------------------- 1. the list
    print("La liste des chiffres")
    check("every entry has a name, a page and a rule in plain words",
          all(e.get("t") and e.get("page") in RP.PAGE_KEYS and len(e.get("how", "")) > 25 for e in figs.values()),
          [k for k, e in figs.items() if not (e.get("t") and e.get("page") in RP.PAGE_KEYS and len(e.get("how", "")) > 25)])
    check("each says whether it is an exact figure or an estimate", all(e.get("type") in ("exact", "estimation") for e in figs.values()))
    src = os.path.join(os.path.dirname(__file__), "..", "..", "src")
    used = set()
    for root, _d, files in os.walk(src):
        for f in files:
            if f.endswith(".jsx") and "Legacy" not in f:
                txt = open(os.path.join(root, f), encoding="utf-8").read()
                for m in re.finditer(r"<InfoTip\b[^>]*?\bk=\"([^\"]+)\"(?:[^>]*?\bpage=\"([^\"]+)\")?", txt):
                    used.add((m.group(1), m.group(2)))
    check("every « ? » of the pages finds its text", used and all(k in figs or f"{p}:{k}" in figs for k, p in used),
          [x for x in used if x[0] not in figs and f"{x[1]}:{x[0]}" not in figs])
    js = open(os.path.join(src, "lib", "metricHelp.js"), encoding="utf-8").read()
    check("the « ? » bubbles read the same list (one text, never two)", "calculs.json" in js and len(js) < 2000)

    print("\nUne règle qui change dans le code fait échouer ce test")
    txt = lambda k: figs[k]["how"]   # noqa: E731
    pr = [round((a + b) / 2 * 100, 1) for _lim, (a, b) in E.P_RANGE]
    check("chances of coming back (estimated gain)", pr == [30.0, 17.5, 12.5, 7.5] and all(x in txt("gain_estime") for x in ("30 %", "17,5 %", "12,5 %", "7,5 %")), pr)
    check("« décroche »: 4 visits, 45 days", CP.AT_RISK_MIN_VISITS == 4 and CP.AT_RISK_SILENT_DAYS == 45 and "4 visites" in txt("a_risque") and "45 jours" in txt("a_risque"))
    from features import segmentation as SEG
    from features import temoin as TM
    from services import card_opens as CO, measure_window as MW
    check("loyal, opens, campaign length, témoin", CP.LOYAL_VISITS == 5 and "5 visites" in txt("loyal")
          and CO.OPEN_WINDOW_H == 72 and "72 h" in txt("open_rate")
          and MW.NO_DURATION_DAYS == 21 and MW.MAX_DAYS == 90 and MW.LEGACY_DAYS == 15 and all(x in txt("duree_campagne") for x in ("21", "90", "15"))
          and TM.MIN_HOLD == 30 and "30 clients témoins" in txt("derniere_fois"))
    check("segment potential", [round(p * 100) for _l, p in SEG.P_BANDS] == [30, 18, 12, 8], getattr(SEG, "P_BANDS", None))

    print("\nAucun chiffre du Copilote sans explication")
    act = K.activity("t", 30, now, None)
    recs = K.recommendations(shop)
    facts = {**K._facts(shop, recs, fc, K.period_of("ce mois", now)), "recommandations": K._ideas_facts(shop, recs[:6])}
    missing = set()

    def walk(x, path=()):
        if isinstance(x, dict):
            for k, v in x.items():
                walk(v, path + (k,))
        elif isinstance(x, list):
            for v in x:
                walk(v, path)
        elif isinstance(x, (int, float)) and not isinstance(x, bool):
            if not C.key_of(path):
                missing.add(".".join(map(str, path)))
    walk(facts)
    check("each number of the facts has its rule", not missing, missing)
    missing.clear()
    args = {"clients_chercher": {"nom": "client"}, "client_fiche": {"id": "c1"}, "clients_segment": {"segment": "inactifs"},
            "aide": {"question": "créer une campagne"}, "conversation": {"mots": "visites"}, "calcul": {"statistique": "visites"}}
    for name in CT.TOOLS:
        r = CT.run(OT, None, S.resolve(OT, None), name, args.get(name, {"periode": "30 derniers jours"}), now)
        if r["ok"] and name not in ("aide", "conversation", "calcul"):
            walk(r["data"], (name,))
    check("each number of each tool has its rule", not missing, missing)
    check("…and every rule it points to exists", all(v in figs for v in C.FIELDS.values() if v), [v for v in C.FIELDS.values() if v and v not in figs])
    here = os.path.join(os.path.dirname(__file__), "..", "features")
    code = "".join(open(os.path.join(here, f), encoding="utf-8").read() for f in ("copilot.py", "copilot_tools.py", "product_actions.py"))
    money = set(re.findall(r'"([a-z0-9_]+_(?:eur|pct))"', code))
    check("…every amount or % the code can give has one, even without data here", len(money) > 8 and all(C.key_of(("x", k)) for k in money), [k for k in money if not C.key_of(("x", k))])

    # ---------------------------------------------------------------- 2. understanding
    print("\nComprendre « comment c'est calculé ? »")
    for q in ("how did u count 28 visits as average of weekends", "comment tu as calculé ça ?", "d'où vient ce chiffre ?",
              "28 visites, d'où ça sort ?", "kaise calculate kiya ye", "how is this calculated?", "comment avez-vous obtenu 254 visites ?",
              "pourquoi 28 ?", "c'est quoi le CA FidClic ?", "explique-moi le panier moyen", "what does retention mean",
              "sur quelle base ?", "28 kahan se aaya", "comment est calculé le chiffre d'affaires", "Where does 28 come from?",
              "montre-moi le calcul", "d'où viennent mes 254 visites ?", "comment tu arrives à 28 visites"):
        check(f"« {q} » → yes", C.asks_how(q))
    for q in ("comment créer une campagne ?", "combien de visites ce mois ?", "comment ajouter un produit", "how do I add a client",
              "relance les inactifs", "bonjour", "et ce mois ?", "comment faire revenir mes clients ?", "quel est mon panier moyen ?",
              "how many visits today", "comment vont mes ventes ?", "pourquoi mes clients ne reviennent pas ?"):
        check(f"« {q} » → no", not C.asks_how(q))
    names = lambda q: C.find(q)   # noqa: E731
    check("« panier moyen » → basket", names("comment est calculé le panier moyen")[:1] == ["basket"], names("comment est calculé le panier moyen"))
    check("« panier moyen par client » → its own rule", names("panier moyen par client")[:1] == ["basket_bands"], names("panier moyen par client"))
    check("« fidclic impact » → the impact", names("how is fidclic impact calculated")[:1] in (["fidclic"], ["impact"]), names("how is fidclic impact calculated"))
    check("« clients inactifs » → inactive", names("d'où viennent mes clients inactifs ?")[:1] == ["inactive"], names("d'où viennent mes clients inactifs ?"))
    check("« taux d'ouverture » → open rate", names("c'est quoi le taux d'ouverture")[:1] == ["open_rate"], names("c'est quoi le taux d'ouverture"))
    check("« ça » is not « le CA »", names("comment tu as calculé ça ?") == [] and names("c'est quoi le ca ?")[:1] == ["revenue"], names("comment tu as calculé ça ?"))
    check("nothing known → nothing guessed", names("bonjour tout le monde") == [], names("bonjour tout le monde"))

    # ---------------------------------------------------------------- 3. the shop's own numbers
    print("\nLe calcul avec les chiffres du commerce")
    ctx = C.Ctx(OT, None, S.resolve(OT, None), now)
    lines = C.lines("frequentation", ctx)
    blob = " ".join(lines)
    check("frequentation: each weekday's average, with its visits and days", "samedi" in blob and "50" in blob and re.search(r"samedi : .*visites.*jours", blob), lines)
    check("…and the sum that gives the figure", f"{mean:.1f}".replace(".", ",") in blob, (mean, lines))
    check("…a weekday left out is named (no visits on Mondays)", "lundi" in blob and ("pas compté" in blob or "non compté" in blob), lines)
    vals = [float(x.replace(",", ".")) for x in re.findall(r"^(?:\w+) : (\d+(?:,\d)?)", "\n".join(lines), re.M)]
    check("…the averages shown really make that mean", vals and abs(sum(vals) / len(vals) - mean) < 0.11, (vals, mean))
    lines = C.lines("basket", ctx)
    f30 = K.period_figures("t", K.period_of("", now), None)
    check("basket: revenue ÷ visits = the figure", any("÷" in x and str(f30["visits"]) in x.replace(" ", "").replace(" ", "") for x in lines), (lines, f30))
    rec = next(r for r in recs if r["key"] == "relance_inactifs")
    lines = C.lines("gain_estime", ctx)
    blob = " ".join(lines)
    check("estimated gain: clients × chance for each group, and the total", "×" in blob and "7,5 %" in blob and str(rec["audience"]) in blob, lines)
    check("inactive: the shop's own number of days", any("30" in x for x in C.lines("inactive", ctx)), C.lines("inactive", ctx))
    broken = {k: C.lines(k, ctx) for k in figs}
    check("no figure's calculation ever crashes", all(isinstance(v, list) for v in broken.values()))
    empty = C.Ctx(T("o@x.fr", "business_owner", "x"), None, S.resolve(T("o@x.fr", "business_owner", "x"), None), now)
    check("a shop with nothing yet: no crash either", all(isinstance(C.lines(k, empty), list) for k in figs))
    check("another shop's numbers never appear", "987" not in json.dumps(broken, ensure_ascii=False))
    one = C.Ctx(OT, None, S.resolve(OT, None, requested="b2"), now)
    check("one establishment chosen: its own numbers", C.lines("visits", one) != C.lines("visits", ctx), C.lines("visits", one))

    # ---------------------------------------------------------------- 4. the Copilote
    print("\nLe Copilote explique — la question du client, mot pour mot")
    llm_ready = K._llm_ready
    K._llm_ready = lambda: True
    seen = {}
    reply = {"v": ""}

    def fake(system, user, **kw):
        seen["system"], seen["user"] = system, user
        return json.dumps({"reponse": reply["v"]}, ensure_ascii=False)
    llm.complete = fake

    def ask(q, h=O):
        return http("POST", "/api/owner/copilot/chat", h, json={"message": q}).json()
    reply["v"] = f"Votre moyenne habituelle est d'environ {shown} visites par jour."
    ask("donne moi les visites de tous les samedis depuis le 1er novembre")
    dodge = (f"Bonne question ! Le chiffre de {shown} visites n'est pas une moyenne de week-end. Je n'ai pas le détail "
             "exact de la façon dont il est calculé. Je vous conseille d'ouvrir vos Analyses.")
    reply["v"] = dodge
    r = ask(f"how did u count {shown} visits as average of weekends")
    check("the model is given the calculation before it answers", '"calcul"' in seen["user"] and "samedi" in seen["user"], seen["user"][-1500:])
    check("the model is told it must explain, never « je ne sais pas »", "calcul" in seen["system"] and "ne sais pas" in seen["system"])
    check("« je n'ai pas le détail » never reaches the owner", "pas le détail" not in r["reply"], r["reply"])
    check("…they read the real calculation", "samedi" in r["reply"] and shown in r["reply"] and "8" in r["reply"], r["reply"])
    check("…and can open the page that explains it", any("calculs" in (a.get("to") or "") for a in r["actions"]), r["actions"])
    reply["v"] = f"C'est la moyenne de vos jours ouverts : {shown} visites."
    r = ask(f"how did u count {shown} visits as average of weekends")
    check("a real answer of the model is kept as it is", r["reply"] == reply["v"], r["reply"])
    reply["v"] = dodge
    r = ask("comment tu as calculé ça ?")
    check("« comment tu as calculé ça ? » : the figure of the last answer", shown in r["reply"] and "pas le détail" not in r["reply"], r["reply"])
    check("a number nobody gave → no guess from the last answer",
          C.explain("comment est calculé 98765 ?", C.Ctx(OT, None, S.resolve(OT, None), now), before="Vos clients inactifs : 12.") == [])
    for bad in ("Je ne sais pas comment ce chiffre est calculé.", "I don't have the exact details of how it was calculated.",
                "Je ne dispose pas de la méthode de calcul.", "Je n'ai pas accès à la formule.",
                "Je ne peux pas vous expliquer ce calcul.", "Malheureusement, je ne connais pas la méthode utilisée."):
        check(f"caught: « {bad[:45]}… »", C.dodges(bad), bad)
    for ok in ("Je n'ai pas encore assez de données sur ce produit.", "Vous avez 12 visites.", "Je ne peux pas envoyer la campagne à votre place.",
               "Cette règle est calculée sur 8 semaines."):
        check(f"left alone: « {ok[:45]}… »", not C.dodges(ok), ok)
    reply["v"] = "Je ne sais pas comment c'est calculé."
    r = ask("comment est calculé le panier moyen ?")
    check("a figure named in the question → its rule and its numbers", "÷" in r["reply"] and "visites" in r["reply"], r["reply"])
    reply["v"] = "Je n'ai pas le détail du calcul."
    r = ask("comment est calculé le blorg ?")
    check("an unknown figure: never « je n'ai pas le détail », the list instead", "pas le détail" not in r["reply"] and any("calculs" in (a.get("to") or "") for a in r["actions"]), r)
    llm.complete = lambda *a, **k: None
    r = ask("comment est calculé le panier moyen ?")
    check("the model is down: still the calculation", "÷" in r["reply"], r["reply"])
    llm.complete = fake

    print("\nL'outil « calcul »")
    run = lambda a, tk=OT: CT.run(tk, None, S.resolve(tk, None), "calcul", a, now)   # noqa: E731
    r = run({"statistique": "panier moyen"})
    check("calcul: the rule and the shop's numbers", r["ok"] and r["data"]["calculs"][0]["regle"] and r["data"]["calculs"][0]["chez_vous"], r)
    r = run({"statistique": f"{shown} visites"})
    check("calcul: found by the number shown", r["ok"] and "frequentation" in json.dumps(r["data"]), r)
    check("calcul: an unknown figure → an error the model reads", not run({"statistique": "zzz qqq"})["ok"] or not run({"statistique": "zzz qqq"})["data"]["calculs"])
    for bad in ({}, {"statistique": None}, {"statistique": ["a"]}, {"statistique": "x" * 5000}, {"statistique": "(((.*"}):
        r = run(bad)
        check(f"odd argument {str(bad)[:30]} → no crash", isinstance(r, dict))

    # ---------------------------------------------------------------- 5. who sees what
    print("\nDroits")
    MT = T("m@t.fr", "manager", "t")
    with contextlib.suppress(Exception):
        r = run({"statistique": "chiffre d'affaires"}, MT)
        check("no Analyses: the rule, without one figure", r["ok"] and r["data"]["calculs"][0]["regle"] and not r["data"]["calculs"][0].get("chez_vous"), r)
    reply["v"] = "Je ne sais pas comment c'est calculé."
    r = ask("comment est calculé le chiffre d'affaires ?", M)
    ca = f"{f30['revenue']:.0f}"
    check("…the same in the chat: no revenue leaks", ca not in re.sub(r"\D", "", r.get("reply", "")), r)
    r = http("GET", "/api/owner/calculs")
    check("the page without a login → refused", r.status_code in (401, 403), r.status_code)
    r = http("GET", "/api/owner/calculs", O)
    body = r.json() if r.status_code == 200 else {}
    keys = [i["key"] for p in body.get("pages", []) for i in p["items"]]
    check("the owner: every figure, by page", r.status_code == 200 and set(keys) == set(figs) and all(p["label"] for p in body["pages"]), (r.status_code, len(keys)))
    check("…each once, with its name, rule and kind", len(keys) == len(set(keys)) and all(i["nom"] and i["regle"] and i["type"] for p in body["pages"] for i in p["items"]))
    r = http("GET", "/api/owner/calculs/frequentation", O)
    check("one figure: its live calculation", r.status_code == 200 and any("samedi" in x for x in r.json()["chez_vous"]), r.text[:300])
    check("an unknown figure → 404", http("GET", "/api/owner/calculs/nope", O).status_code == 404)
    r = http("GET", "/api/owner/calculs", M)
    mk = [i["key"] for p in r.json().get("pages", []) for i in p["items"]] if r.status_code == 200 else []
    check("an account without Analyses does not list its figures", "revenue" not in mk, (r.status_code, mk[:10]))
    r = http("GET", "/api/owner/calculs/revenue", M)
    check("…nor opens one", r.status_code in (403, 404), (r.status_code, r.text[:200]))
    r = http("GET", "/api/owner/calculs/visits", X)
    check("another shop reads its own numbers only", r.status_code == 200 and "1 visite" in " ".join(r.json()["chez_vous"]), r.text[:300])

    K._llm_ready = llm_ready
    print(f"\n{passed} passed, {failed} failed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
