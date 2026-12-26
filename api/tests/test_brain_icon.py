"""
L'icône cerveau (user, 2026-12-10): whatever the shop writes in « Ce que
FidClic IA retient » is taken into account, and the ideas follow.

- « le samedi est complet » → no Saturday offer anywhere; FidClic IA offers
  the shop's quiet day instead. « remplir le mardi » → a Tuesday idea.
- any other sentence → the model says which ideas it changes and writes its
  own ideas from it, as drafts (never sent, no invented discount).
- each line of the brain says what it changes; a line can be one store's.

Run: cd api && /usr/local/bin/python3 tests/test_brain_icon.py
"""
import asyncio
import contextlib
import datetime as dt
import io
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-brain-icon")
os.environ.setdefault("DISABLE_SEED", "1")
passed = failed = 0
UTC = dt.timezone.utc


def check(label, cond, show=None):
    global passed, failed
    cond = bool(cond)
    if not cond and show is not None:
        print("    →", str(show)[:900])
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        import server
    import auth
    import httpx
    from features import copilot as K
    from features import copilot_memory as CM
    CM.LINES_PER_DAY = 10_000                       # its own tests: test_ai_follows_owner
    from features import insights_page as E
    from features import memory_ideas as MI
    from features import reco_ranking as RR
    from services import llm

    db = server.db

    def http(method, url, headers=None, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    def tok(email, role, tid, **kw):
        return {"Authorization": "Bearer " + auth.create_access_token({"sub": email, "role": role, "tenant_id": tid, **kw})}

    # ------------------------------------------------------------ what a sentence says, by rules
    print("Ce que dit une phrase (règles, tout de suite)")

    def days(text):
        r = CM.rules_of(text)
        return tuple(sorted(r[k]) for k in ("jours_fermes", "jours_pleins", "jours_a_remplir"))
    WEEK = [0, 1, 2, 3, 4]
    for text, want in [
        ("Le samedi est complet", ([], [5], [])),
        ("Samedi on est full", ([], [5], [])),
        ("Saturday is already full", ([], [5], [])),
        ("On est débordés le vendredi et le samedi", ([], [4, 5], [])),
        ("Complet du jeudi au samedi", ([], [3, 4, 5], [])),
        ("Le week-end on n'a plus de place", ([], [5, 6], [])),
        ("Pas de promo le samedi", ([], [5], [])),
        ("Samedi on est full, pas de promo le samedi", ([], [5], [])),
        ("Pas besoin de clients le samedi", ([], [5], [])),
        ("Je veux plus de clients le mardi", ([], [], [1])),
        ("Le mardi est calme", ([], [], [1])),
        ("Jours creux : lundi, mardi et mercredi", ([], [], [0, 1, 2])),
        ("Lundi, mardi et jeudi sont vides", ([], [], [0, 1, 3])),
        ("Le mardi n'est jamais plein", ([], [], [1])),
        ("Il n'y a personne le lundi matin", ([], [], [0])),
        ("Remplir la semaine", ([], [], WEEK)),
        ("Le samedi est déjà complet, propose des offres en semaine", ([], [5], WEEK)),
        ("Le samedi est complet mais le mardi c'est vide", ([], [5], [1])),
        ("Trop de monde le samedi et personne le mardi", ([], [5], [1])),
        ("Complet tous les jours sauf le lundi", ([], [1, 2, 3, 4, 5, 6], [])),
        ("Je ferme le lundi, le samedi est complet", ([0], [5], [])),
        ("saturday full, bring more customers on weekdays", ([], [5], WEEK)),
        ("Fermé le dimanche, lundi. Le samedi est complet", ([0, 6], [5], [])),
        ("Samedi complet, et le mardi je travaille avec Karim", ([], [5], [])),
        ("Je ferme le lundi", ([0], [], [])),
        ("Je ne ferme jamais le lundi", ([], [], [])),
        ("Le lundi je ferme à 18h", ([], [], [])),
        ("Le samedi plein tarif", ([], [], [])),
        ("Mon salarié est à temps plein le mardi", ([], [], [])),
        ("Le samedi je travaille avec Karim", ([], [], [])),
        ("Il y a plus de monde le samedi", ([], [], [])),
        ("On est complet", ([], [], [])),
        ("Deux visites par semaine", ([], [], [])),
        ("Remplir cette semaine", ([], [], [])),
        ("", ([], [], [])),
    ]:
        check(f"« {text} »", days(text) == want, (days(text), want))
    check("« pas de promo le samedi » is about Saturday: other days' offers stay",
          CM.rules_of("Pas de promo le samedi")["eviter"] == [])
    check("« jamais de promo » is about every day", CM.rules_of("Je ne fais jamais de promo")["eviter"] == ["offres"])
    check("a day said full and to fill is full", days("Le samedi est complet. Remplir le samedi") == ([], [5], []), days("Le samedi est complet. Remplir le samedi"))
    check("30 000 characters: read at once", (lambda t0: (CM.rules_of("samedi complet, " * 2000), dt.datetime.now() - t0)[1])(dt.datetime.now()).total_seconds() < 2)

    # ------------------------------------------------------------ a shop: busy Saturdays, quiet Tuesdays
    now = dt.datetime.now(UTC)
    PER = {0: 3, 1: 1, 2: 4, 3: 4, 4: 6, 5: 8}              # Monday … Saturday, closed on Sunday

    def shop(tid, branches=None, branch="main"):
        db.tenants.insert_one({"id": tid, "slug": tid, "name": f"Barbier {tid}", "sector": "salon", "activity_key": "barbier",
                               "plan": "vip", "is_active": True, "subscription_status": "active", "branches": branches or []})
        people, visits = [], []
        for i in range(40):
            people.append({"id": f"{tid}-c{i}", "tenant_id": tid, "name": f"Client {i}", "barcode_id": f"{tid}{i}", "visits": 4,
                           "total_amount_paid": 80, "created_at": now - dt.timedelta(days=90), "deleted_at": None,
                           "last_visit_date": now - dt.timedelta(days=i % 50)})
        n = 0
        for d in range(1, 57):          # the 56 days the average reads: with 55, a Saturday's run missed one Saturday
            at = (now - dt.timedelta(days=d)).replace(hour=10)
            for _ in range(PER.get(at.weekday(), 0)):
                visits.append({"id": f"{tid}-v{n}", "tenant_id": tid, "customer_id": f"{tid}-c{n % 40}", "visit_time": at,
                               "amount_paid": 20, "branch_id": branch})
                n += 1
        db.customers.insert_many(people)
        db.visits.insert_many(visits)
    shop("t")
    shop("x")
    db.users.insert_many([{"email": "o@t.fr", "role": "business_owner", "tenant_id": "t", "active": True},
                          {"email": "m@t.fr", "role": "manager", "tenant_id": "t", "active": True},
                          {"email": "o@x.fr", "role": "business_owner", "tenant_id": "x", "active": True}])
    O, M, X = tok("o@t.fr", "business_owner", "t"), tok("m@t.fr", "manager", "t"), tok("o@x.fr", "business_owner", "x")

    def page(h=O):
        r = http("GET", "/api/owner/copilot/page", h)
        assert r.status_code == 200, r.text
        return r.json()

    def ideas(h=O):
        return page(h)["recommendations"]["all"]

    def say(text, h=O, **kw):
        r = http("POST", "/api/me/ai-memory", h, json={"text": text, **kw})
        assert r.status_code == 200, r.text
        return r.json()["item"]

    def forget(h=O):
        for i in http("GET", "/api/me/ai-memory", h).json()["items"]:
            http("DELETE", f"/api/me/ai-memory/{i['id']}", h)

    def offer(items):
        return next((i for i in items if i["key"] == "offre_jour"), None)

    def fill(items):
        return next((i for i in items if i["key"] == "remplir_jour"), None)

    print("\nSamedi complet → les jours calmes")
    before = ideas()
    check("before: the Saturday offer, and no idea of a quiet day", offer(before) and offer(before)["cta"]["day"] == 5 and not fill(before),
          [(i["key"], i["title"]) for i in before])
    sat = say("Le samedi est déjà complet")
    got = ideas()
    f = fill(got)
    check("the Saturday offer is gone", offer(got) is None, [i["title"] for i in got])
    check("FidClic IA offers the shop's quietest day, Tuesday", f and f["cta"] == {**f["cta"], "kind": "template", "template": "offre_jour", "day": 1}, f)
    check("…first", got and got[0]["key"] == "remplir_jour", [i["key"] for i in got])
    check("…and says whose words it follows", f and f["why_rank"].get("selon") == "Selon ce que vous avez dit : « Le samedi est déjà complet »", f and f["why_rank"])
    check("…with the two days' real visits", f and "1 visite" in f["body"] and "8" in f["body"] and "samedi" in f["body"] and "mardi" in f["body"], f and f["body"])
    check("…the clients aimed at, no promise of visits or euros", f and not any("+" in m["label"] or "€" in m["label"] for m in f["metrics"])
          and any("client" in m["label"] for m in f["metrics"]), f and f["metrics"])
    check("a closed day is never offered (no Sunday)", f and f["cta"]["day"] != 6)
    tpl = http("GET", f"/api/owner/insights/templates/offre_jour?day={f['cta']['day']}" if f else "/api/x", O)
    check("the button opens the Tuesday message", tpl.status_code == 200 and "mardi" in tpl.json()["message"], tpl.text)
    tpl = http("GET", "/api/owner/insights/templates/offre_jour", O).json()
    check("the offer of the day, with no day asked, is never Saturday's", "samedi" not in (tpl.get("message") or ""), tpl)
    opps = page()["opportunities"]["all"]
    check("no « Forte affluence : préparer une offre » on the full day",
          not any(o["key"] == "affluence" and (o.get("cta") or {}).get("day") == 5 for o in opps), opps)
    steps = page()["plan"]["steps"]
    check("the 7-day plan has no Saturday offer either", not any(s["key"] == "offre_jour" for s in steps), steps)
    check("another shop keeps its Saturday offer", offer(ideas(X)), [i["key"] for i in ideas(X)])
    check("the manager sees it too (the owner's words are the shop's)", offer(ideas(M)) is None and fill(ideas(M)))
    insights = http("GET", "/api/owner/insights/page", O).json()
    check("Insights: the quiet-day idea leads the ideas", (insights["ideas"]["all"] or [{}])[0].get("key") == "remplir_jour",
          [i["key"] for i in insights["ideas"]["all"]])
    home = http("GET", "/api/owner/home/overview", O).json()
    check("Tableau de bord: it is the first recommendation", (home["recommendations"] or [{}])[0].get("key") == "remplir_jour",
          [(r["key"], r.get("to")) for r in home["recommendations"]])
    check("…its button opens that day", "day=1" in home["recommendations"][0].get("to", ""), home["recommendations"][0])
    http("DELETE", f"/api/me/ai-memory/{sat['id']}", O)
    back = ideas()
    check("line deleted: the Saturday offer is back, the quiet-day idea gone", offer(back) and not fill(back), [i["key"] for i in back])

    print("\nLe jour demandé")
    say("Je veux plus de monde le lundi")
    got = ideas()
    check("« plus de monde le lundi » → Monday, not the quietest", fill(got) and fill(got)["cta"]["day"] == 0, fill(got))
    check("…the Saturday offer stays (nobody said it is full)", offer(got), [i["key"] for i in got])
    forget()
    say("Remplir la semaine")
    check("« la semaine » → the quietest of its days", (fill(ideas()) or {}).get("cta", {}).get("day") == 1)
    say("Je ferme le mardi")
    check("…closed on Tuesday: the next quietest", (fill(ideas()) or {}).get("cta", {}).get("day") == 0, fill(ideas()))
    forget()
    say("Complet tous les jours")
    check("full every day: no day is offered", not fill(ideas()) and not offer(ideas()))
    forget()
    say("Remplir le dimanche")
    check("a day with no visits yet can be asked for", (fill(ideas()) or {}).get("cta", {}).get("day") == 6, fill(ideas()))
    forget()
    db.tenants.insert_one({"id": "n", "slug": "n", "name": "Neuf", "sector": "salon", "plan": "vip", "is_active": True,
                           "subscription_status": "active"})
    db.users.insert_one({"email": "o@n.fr", "role": "business_owner", "tenant_id": "n", "active": True})
    N = tok("o@n.fr", "business_owner", "n")
    say("Le samedi est complet", N)
    check("a shop with no client, no visit: the page still opens, no idea of a day", http("GET", "/api/owner/copilot/page", N).status_code == 200
          and not fill(ideas(N)))
    check("the manager's own line counts for the manager alone", (say("Le samedi est complet", M), offer(ideas(M)) is None and offer(ideas(O)) is not None)[1])
    forget(M)

    print("\nSans promotion, au fil du plan")
    say("Je ne fais jamais de promo")
    say("Le samedi est complet")
    f = fill(ideas())
    check("a shop that never discounts is offered a message, not an offer", f and f["cta"]["template"] == "visite_jour", f)
    tpl = http("GET", f"/api/owner/insights/templates/visite_jour?day={f['cta']['day']}", O).json()
    check("…with no word of an offer", "mardi" in tpl["message"] and "offre" not in tpl["message"].lower(), tpl)
    forget()
    plan = page()["plan"]["steps"]
    sat = next((x for x in plan if x["key"] == "offre_jour"), None)
    check("the plan of the week has its Saturday offer", sat, plan)
    db.copilot_plans.update_one({"tenant_id": "t"}, {"$set": {"steps.0.campaign_id": "brouillon"}})
    kept = db.copilot_plans.find_one({"tenant_id": "t"})["steps"][0]["key"]
    say("Le samedi est complet")
    keys = [x["key"] for x in page()["plan"]["steps"]]
    check("something already prepared: the plan stays, only what goes against it leaves", kept in keys and (kept == "offre_jour" or "offre_jour" not in keys), (kept, keys))
    forget()
    db.copilot_plans.delete_many({})
    check("the chat: « remplir mes jours calmes » is answered with that idea", (say("Le samedi est complet"), "remplir_jour" in K._ideas_for(
        "comment remplir mes jours calmes ?", {i["key"]: i for i in ideas()}))[1])
    forget()
    db.copilot_memory.insert_one({"id": "old", "tenant_id": "t", "by": "o@t.fr", "text": "Le samedi est complet", "source": "chat", "at": now, "updated_at": now,
                                  "rules": {"jours_fermes": [], "cible": [], "eviter": []}, "rules_by": "ia"})
    check("a line written before this update counts too", offer(ideas()) is None)
    llm._force_complete = lambda system, user: json.dumps({"jours_fermes": [], "jours_pleins": ["vendredi"], "jours_a_remplir": ["jeudi", "vendredi"], "cible": [], "eviter": []}) \
        if CM.RULES_MARK in system else "{}"
    CM.learn_due(now)
    f = db.copilot_memory.find_one({"id": "old"})
    check("…and is read again by the model, once", f["rules_v"] == CM.RULES_V and f["rules"]["jours_pleins"] == [4] and f["rules"]["jours_a_remplir"] == [3], f)
    llm._force_complete = None
    for bad in ({"jours_pleins": "samedi"}, {"jours_pleins": [5, None, {}]}, {"jours_pleins": ["SAMEDI"]}, {"cible": [[]]}, [], "x", None):
        r = CM._clean_rules(bad, "Le samedi est complet")
        check(f"the model's odd answer {str(bad)[:30]} breaks nothing", r is None or r["jours_pleins"] in ([5], []), r)
    forget()

    print("\nL'Autopilot")
    from features import autopilot as AP
    day = dt.datetime(2026, 12, 12, 8, tzinfo=UTC)            # a Saturday
    real = AP._visits_by_client
    hab = [day - dt.timedelta(days=7 * k) for k in (5, 4, 3, 2, 1)]
    AP._visits_by_client = lambda tid, at, days=365: {"c": hab}
    check("Saturday's regulars are invited on Saturday…", AP.daily_groups("t", day)["jour_habituel"] == ["c"], AP.daily_groups("t", day))
    say("Le samedi est complet")
    check("…not when Saturday is full", AP.daily_groups("t", day)["jour_habituel"] == [])
    say("Je ferme le vendredi")
    fri = [t - dt.timedelta(days=1) for t in hab]
    AP._visits_by_client = lambda tid, at, days=365: {"c": fri}
    check("…nor on a day the shop is closed", AP.daily_groups("t", day - dt.timedelta(days=1))["jour_habituel"] == [])
    AP._visits_by_client = real
    forget()

    # ------------------------------------------------------------ the model reads any sentence
    print("\nN'importe quelle phrase : l'IA dit ce qu'elle change")
    calls = []
    answer = {}

    def model(system, user):
        calls.append({"system": system, "user": user})
        if CM.RULES_MARK in system:
            return json.dumps({})
        if MI.MARK in system:
            return answer["v"] if isinstance(answer["v"], str) else json.dumps(answer["v"])
        return "[]"
    llm._force_complete = model
    answer["v"] = {"effets": [], "idees": []}
    CM.learn_due(now)                                   # the other shops' lines
    line = say("Mon nouveau barbier Karim est spécialiste de la barbe, pas des coupes")
    answer["v"] = {"effets": [{"idee": "relance_inactifs", "effet": "cacher", "fait": 1}, {"idee": "seconde_visite", "effet": "plus", "fait": 1},
                              {"idee": "inconnue", "effet": "plus", "fait": 1}, {"idee": "parrainage", "effet": "n'importe", "fait": 1},
                              {"idee": "parrainage", "effet": "plus", "fait": 9}],
                   "idees": [{"titre": "Présentez Karim, expert barbe", "pourquoi": "Un spécialiste est une raison de revenir.",
                              "titre_message": "Karim s'occupe de votre barbe", "message": "Notre nouveau spécialiste vous attend. Passez le voir !",
                              "cible": "all", "jour": None, "fait": 1},
                             {"titre": "Une remise", "pourquoi": "x", "titre_message": "Promo", "message": "-50 % sur tout !", "cible": "all", "fait": 1},
                             {"titre": "Un cadeau", "pourquoi": "x", "titre_message": "Cadeau", "message": "Une coupe offerte demain", "cible": "all", "fait": 1},
                             {"titre": "Un lien", "pourquoi": "x", "titre_message": "Clic", "message": "Voyez https://mauvais.example", "cible": "all", "fait": 1},
                             {"titre": "Mauvaise cible", "pourquoi": "x", "titre_message": "Bonjour", "message": "Bonjour à tous", "cible": "martiens", "fait": 1},
                             {"titre": "Sans source", "pourquoi": "x", "titre_message": "Bonjour", "message": "Bonjour à tous", "cible": "all", "fait": 7}]}
    r = http("POST", "/api/me/ai-memory/read", O)
    check("« lire maintenant » answers with the list", r.status_code == 200 and r.json()["items"][0]["id"] == line["id"], r.text)
    got = ideas()
    keys = [i["key"] for i in got]
    dit = [i for i in got if i["key"].startswith("dit:")]
    check("one idea made from the sentence — the five unsafe ones are refused", [d["title"] for d in dit] == ["Présentez Karim, expert barbe"], [d["title"] for d in dit])
    check("…quoting the sentence", dit and "Karim est spécialiste" in dit[0]["why_rank"].get("selon", ""), dit and dit[0]["why_rank"])
    check("…with no figure", dit and dit[0]["metrics"] == [] and not dit[0]["worth"]["euros"], dit)
    check("the idea it makes useless is hidden", "relance_inactifs" not in keys, keys)
    prefill = http("GET", f"/api/owner/insights/templates/{dit[0]['cta']['template']}", O) if dit else None
    check("its button opens the message", prefill is not None and prefill.status_code == 200
          and prefill.json()["message"] == "Notre nouveau spécialiste vous attend. Passez le voir !", prefill and prefill.text)
    check("another shop cannot open it", http("GET", f"/api/owner/insights/templates/{dit[0]['cta']['template']}", X).status_code == 404)
    check("a made-up key: 404", http("GET", "/api/owner/insights/templates/dit:nope", O).status_code == 404)
    check("nothing was sent", db.campaigns.count_documents({"tenant_id": "t", "status": "sent"}) == 0)
    n = len([c for c in calls if MI.MARK in c["system"]])
    http("POST", "/api/me/ai-memory/read", O)
    CM.learn_due(now)
    check("read once: nothing new, no new question to the model", len([c for c in calls if MI.MARK in c["system"]]) == n)
    check("never a phone or an e-mail in what is asked", (say("Appelez Karim au 06 11 22 33 44 ou k@k.fr"), CM.learn_due(now),
                                                        all("11 22" not in c["user"] and "k@k.fr" not in c["user"] for c in calls))[2])
    check("…a new line is read by the regular pass too", len([c for c in calls if MI.MARK in c["system"]]) == n + 1)
    forget()
    got = [i["key"] for i in ideas()]
    check("every line deleted: its ideas go, the hidden one is back", "relance_inactifs" in got and not any(k.startswith("dit:") for k in got), got)

    print("\nL'IA se trompe, ou ne répond pas")
    for bad in ("[]", '{"effets": "x", "idees": 3}', '{"idees": [1, null, {"titre": 4}]}', '{"effets": [[]], "idees": [{"titre": "a", "fait": true}]}', "", "pas du JSON"):
        forget()
        say(f"Nous avons une terrasse {abs(hash(bad)) % 999}")
        answer["v"] = bad
        ok = http("POST", "/api/me/ai-memory/read", O)
        check(f"« {bad[:34] or '(vide)'} » → the pages open, the usual ideas stay", ok.status_code == 200 and len(ideas()) == len(before), (ok.status_code, [i["key"] for i in ideas()]))
    n = len([c for c in calls if MI.MARK in c["system"]])
    for _ in range(6):
        CM.learn_due(now)
    check("a model that keeps answering wrong is not asked for ever", len([c for c in calls if MI.MARK in c["system"]]) - n <= MI.TRIES, len([c for c in calls if MI.MARK in c["system"]]) - n)
    forget()
    llm._force_complete = None
    say("Le samedi est complet")
    check("no model at all: the rules still apply", http("POST", "/api/me/ai-memory/read", O).status_code == 200 and offer(ideas()) is None)
    forget()
    llm._force_complete = model
    answer["v"] = {"effets": [], "idees": []}
    n = len(calls)
    for i in range(CM.READS_PER_DAY + 15):
        say(f"Phrase numéro {i}")
        http("POST", "/api/me/ai-memory/read", O)
    check(f"« lire maintenant » asks the model at most {CM.READS_PER_DAY} times a day",
          len([c for c in calls[n:] if MI.MARK in c["system"]]) <= CM.READS_PER_DAY, len(calls) - n)
    forget()

    # ------------------------------------------------------------ the brain says what each line changes
    print("\nChaque ligne dit ce qu'elle change")
    llm._force_complete = None

    def effects(text, h=O, **kw):
        forget(h)
        say(text, h, **kw)
        it = http("GET", "/api/me/ai-memory", h).json()["items"][0]
        return [e["text"] for e in it["effects"]], it
    check("full day", effects("Le samedi est complet")[0] == ["Samedi : plus aucune offre ce jour-là", "Idée ajoutée : remplir le mardi"], effects("Le samedi est complet")[0])
    check("to fill", effects("Remplir le lundi")[0] == ["Idée ajoutée : remplir le lundi"], effects("Remplir le lundi")[0])
    check("closed", effects("Je ferme le lundi")[0] == ["Lundi fermé : aucune offre ce jour-là"], effects("Je ferme le lundi")[0])
    check("clients aimed at", effects("Ma cible : les familles")[0] == ["En priorité : familles"], effects("Ma cible : les familles")[0])
    check("not wanted", effects("Pas de parrainage chez moi")[0] == ["Plus proposé : parrainage"], effects("Pas de parrainage chez moi")[0])
    check("nothing firm: said plainly", effects("Je suis ouvert depuis 2019")[0] == ["Pris en compte dans le chat et les messages rédigés par FidClic IA"], effects("Je suis ouvert depuis 2019")[0])
    llm._force_complete = model
    forget()
    db.copilot_memory_state.update_many({}, {"$unset": {"reads": "", "reads_day": ""}})           # another day
    line = say("Karim est spécialiste de la barbe, pas des coupes")
    answer["v"] = {"effets": [{"idee": "relance_inactifs", "effet": "cacher", "fait": 1}, {"idee": "seconde_visite", "effet": "plus", "fait": 1}],
                   "idees": [{"titre": "Présentez Karim", "pourquoi": "x", "titre_message": "Karim", "message": "Venez voir Karim", "cible": "all", "fait": 1}]}
    it = http("POST", "/api/me/ai-memory/read", O).json()["items"][0]
    check("what the model changed", [e["text"] for e in it["effects"]] == ["Idée ajoutée : Présentez Karim", "1 idée mise en avant", "1 idée retirée"], it["effects"])
    check("read: no « lecture en cours »", it.get("reading") is False, it)
    line = say("Une autre phrase")
    check("a new line is « lecture en cours » until read", next(i for i in http("GET", "/api/me/ai-memory", O).json()["items"] if i["id"] == line["id"])["reading"] is True)
    http("PATCH", f"/api/me/ai-memory/{it['id']}", O, json={"text": "Karim est parti"})
    check("a line rewritten loses its ideas at once", not any(i["key"].startswith("dit:") for i in ideas()), [i["key"] for i in ideas()])
    forget()
    llm._force_complete = None

    # ------------------------------------------------------------ several stores
    print("\nPlusieurs établissements")
    shop("f", [{"id": "b1", "name": "Atelier Opéra"}, {"id": "b2", "name": "Atelier Bastille"}], "b1")
    db.customers.update_many({"tenant_id": "f"}, {"$set": {"home_branch_id": "b1", "branch_id": "b1"}})
    extra = []
    for v in list(db.visits.find({"tenant_id": "f"}, {"_id": 0})):
        extra.append({**v, "id": v["id"] + "-b2", "branch_id": "b2"})
    db.visits.insert_many(extra)
    db.users.insert_many([{"email": "o@f.fr", "role": "business_owner", "tenant_id": "f", "active": True},
                          {"email": "m@f.fr", "role": "manager", "tenant_id": "f", "active": True, "branch_ids": ["b2"]}])
    F = tok("o@f.fr", "business_owner", "f")
    MF = tok("m@f.fr", "manager", "f")
    B1, B2 = {**F, "X-FidClic-Store": "b1"}, {**F, "X-FidClic-Store": "b2"}
    check("the list gives the establishments to choose", [s["id"] for s in http("GET", "/api/me/ai-memory", F).json()["stores"]] == ["b1", "b2"])
    check("a shop with one establishment: none to choose", http("GET", "/api/me/ai-memory", O).json()["stores"] == [])
    it = say("Le samedi est complet", F, store="b1")
    check("the line carries its establishment", it.get("store") == "b1" and it.get("store_name") == "Atelier Opéra", it)
    check("Opéra: no Saturday offer", offer(ideas(B1)) is None, [i["key"] for i in ideas(B1)])
    check("Bastille: kept", offer(ideas(B2)) is not None, [i["key"] for i in ideas(B2)])
    forget(F)
    it = say("À l'ATELIER bastille le samedi est complet", F)
    check("an establishment named in full in the sentence is found (accents, capitals)", it.get("store") == "b2", it)
    check("…and only that one changes", offer(ideas(B2)) is None and offer(ideas(B1)) is not None)
    forget(F)
    check("« Atelier », in every name, names none", say("Chez Atelier le samedi est complet", F).get("store") is None)
    check("no establishment: all of them", offer(ideas(B1)) is None and offer(ideas(B2)) is None)
    check("the same line for one, then the other: two lines", (say("Lundi calme", F, store="b1")["id"] != say("Lundi calme", F, store="b2")["id"]))
    check("an unknown establishment is refused", http("POST", "/api/me/ai-memory", F, json={"text": "Samedi complet", "store": "zz"}).status_code == 400)
    check("another shop's too", http("POST", "/api/me/ai-memory", O, json={"text": "Samedi complet", "store": "b1"}).status_code == 400)
    check("an establishment the account does not hold: refused", http("POST", "/api/me/ai-memory", MF, json={"text": "Samedi complet", "store": "b1"}).status_code == 403)
    check("the AIs that write read which establishment it is about", "(Atelier Opéra" in CM.memory_block("f", None), CM.memory_block("f", None))

    # ------------------------------------------------------------ rights
    print("\nLes droits")
    check("without an account: refused", http("POST", "/api/me/ai-memory/read").status_code in (401, 403))
    V = tok("o@t.fr", "business_owner", "t", view_only=True, act_by="sa@f.fr")
    check("a read-only visit writes nothing and asks nothing", http("POST", "/api/me/ai-memory/read", V).status_code == 403)
    check("broken memory of ideas never empties a page", (lambda real: (setattr(MI, "current", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))),
                                                                      len(ideas()), setattr(MI, "current", real))[1])(MI.current) == len(before))

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
