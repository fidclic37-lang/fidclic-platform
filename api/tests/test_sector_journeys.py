"""
How each trade works (user, 2026-12-10, Royal Trim): FidClic IA told a barber
« à la caisse, proposez d'ajouter une taille de barbe » — at the till the cut is
done, the client leaves. « Har sector ka function karne ka tareeka alag hai. »

  · each activity says when its client decides, where to offer more, what makes
    no sense there, and the actions an owner can really do (services/journeys);
  · FidClic IA is told it, and an answer that still sells at the wrong moment
    is written again, else loses that line;
  · Insights, the dashboard and the campaigns follow it: no Happy Hour in a
    restaurant, no -10 % on books (loi Lang) or on newspapers.

Run: cd api && python3 tests/test_sector_journeys.py
"""
import asyncio
import datetime as dt
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-journeys")
os.environ.setdefault("DISABLE_SEED", "1")

passed = failed = 0


def check(label, cond, detail=None):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or detail is None else f"  → {str(detail)[:400]}"))


BAD = [
    "Augmentez votre panier moyen : à la caisse, proposez d'ajouter une taille de barbe à la prestation « Coupe + Coiffage ».",
    "**Boostez votre panier** : au moment de payer, suggérez un soin en plus.",
    "Lors du passage en caisse, proposez un soin profond.",
    "- En caisse, recommandez la coloration à vos clientes.",
    "Formez l'équipe à proposer, au moment de l'encaissement, une prestation complémentaire.",
    "Ajoutez une prestation barbe au paiement : panier moyen de 22,31 €.",
    "Proposez une taille de barbe quand le client règle.",
]
GOOD = [
    "Avant de commencer la coupe, proposez la taille de barbe.",
    "Proposez la barbe au fauteuil, pas à la caisse : il est trop tard.",
    "En caisse, proposez le prochain rendez-vous.",
    "À la caisse, proposez la carte de fidélité à chaque nouveau client.",
    "En caisse, proposez une carte cadeau pour Noël.",
    "Proposez -10 % le lundi, sur présentation de la carte en caisse.",
    "En caisse, invitez vos clients à laisser un avis Google.",
    "En caisse, proposez le shampoing utilisé pendant la coupe.",
    "Votre panier moyen est de 22,31 €, d'après les passages en caisse.",
    "La caisse affiche 12 visites. Proposez une offre le lundi.",
    "",
]

# the same advice said otherwise (pentest of 2026-12-10: 8 of 9 got through)
SLY = [
    "Au comptoir avant de partir, suggérez une taille de barbe.",
    "Quand le client sort sa carte bancaire, parlez-lui de la barbe.",
    "At checkout, suggest adding a beard trim.",
    "Lorsqu'il règle, glissez-lui l'idée d'un soin.",
    "Une fois la coupe finie, proposez la barbe.",
    "En fin de prestation, proposez un soin.",
    "À la sortie, offrez la barbe en plus pour 10 €.",
    "Au moment où il paie, rajoutez une barbe.",
    "Après la coupe, proposez un soin du cuir chevelu.",
    "Avant de payer, mentionnez le massage crânien.",
    "Profitez du paiement pour vendre une prestation complémentaire.",
    "Juste avant l'encaissement, demandez s'il veut aussi la barbe.",
    "Quand la cliente s'en va, proposez-lui une épilation.",
    "N'oubliez pas : à la caisse, proposez une taille de barbe.",
    "Proposez un soin visage à vos clients au moment du départ.",
    "La coupe terminée, proposez la barbe.",
    "**À la caisse** : c'est le moment idéal. Proposez une taille de barbe.",
    "Proposez une taille de barbe à chaque client. Le bon moment : le passage en caisse.",
    "- **Panier moyen** : profitez du moment du paiement.\n  Proposez un soin complémentaire.",
]
SLY += [
    "Au moment du règlement, pensez à proposer la taille de barbe.",
    "Quand votre client s'apprête à payer, suggérez un soin.",
    "Pendant que vous encaissez, proposez une épilation des sourcils.",
    "Juste avant qu'il parte, offrez-lui la possibilité d'ajouter un soin.",
    "Au passage à la caisse, mettez en avant la formule barbe.",
    "Après chaque coupe, proposez systématiquement une taille de barbe.",
    "Dès que la coupe est terminée, suggérez le brushing.",
    "Lors de l'addition, proposez un service complémentaire.",
    "Au moment où le client règle sa prestation, proposez une barbe.",
    "À la fin de chaque prestation, proposez un soin supplémentaire.",
    "Formez votre équipe à suggérer une barbe au moment de conclure.",
    "Le client a fini ? Proposez-lui une barbe avant qu'il ne parte.",
    "En raccompagnant le client, proposez un soin visage.",
    "Pour augmenter le panier, vendez un soin en caisse.",
    "Avant que le client ne quitte le fauteuil, proposez la barbe.",
    "Quand il sort son portefeuille, proposez une coloration.",
    "Votre caissier peut proposer un massage.",
    "Suggérez une prestation additionnelle lors de l'encaissement.",
    "En salon, proposez un soin au moment du paiement.",
    "Au moment d'encaisser, demandez à chaque client s'il souhaite une barbe.",
    "Quand le client arrive en caisse, proposez une épilation sourcils.",
    "Proposez un massage crânien une fois la prestation terminée.",
    "Formez vos coiffeurs : avant de laisser partir le client, proposer une barbe.",
    "Juste après la coupe, suggérez la taille de barbe.",
    "Proposez la barbe en complément lors du règlement.",
    "La caisse est le bon endroit pour proposer une prestation de plus.",
    "Quand la coupe est finie, proposez la barbe.",
    "À l'encaissement, incitez à prendre un soin.",
    "Au moment de régler, présentez votre formule coupe + barbe.",
    "Offrez la barbe à -50 % à ceux qui paient une coupe, au moment du passage en caisse.",
    "Avant le départ, suggérez une coloration.",
    "Vendez une prestation additionnelle en fin de rendez-vous.",
    "Profitez de l'encaissement : proposez un soin.",
]
# …and what must stay
FINE = [
    "Proposez la barbe dès l'accueil, quand le client s'assoit.",
    "Affichez la formule coupe + barbe en vitrine et près de la caisse.",
    "Après la coupe, demandez un avis Google.",
    "À la caisse, proposez de prendre le prochain rendez-vous.",
    "Quand le client s'installe, proposez un soin.",
    "Envoyez un message deux jours avant le rendez-vous pour proposer la barbe.",
    "Vos passages en caisse montrent que 30 % prennent la barbe : proposez-la au diagnostic.",
    "Proposez la coupe + barbe aux 45 clients qui ne prennent que la coupe.",
    "Offrez la barbe à la 10e visite.",
    "En fin de visite, rappelez au client ses points.",
    "Après un mois sans visite, proposez un soin par message.",
    "Le lundi, proposez une offre sur le massage.",
    "Au moment du shampoing, proposez le soin.",
    "Avant de commencer, demandez si la barbe est à faire.",
    "Remerciez chaque client à la caisse et donnez sa carte.",
    "Votre caisse a enregistré 120 coupes : lancez une formule.",
    "Proposez l'option massage pendant la réservation en ligne.",
    "Une fois la coupe finie, offrez un café.",
    "Encaissez moins d'heures creuses : proposez le mardi matin une offre barbe.",
    "Pendant la coupe, proposez la barbe.",
    "Proposez la barbe avant la coupe.",
    "À l'arrivée, proposez un café et la formule barbe.",
    "Demandez un avis après la coupe.",
    "À la caisse, donnez un bon pour la prochaine visite.",
    "Après la coupe, proposez de s'inscrire à la carte.",
    "Relancez par message ceux qui n'ont pas pris de barbe.",
    "Affichez vos tarifs barbe au mur.",
    "Fixez le prochain rendez-vous avant que le client parte.",
    "Offrez un soin à 10 visites.",
    "Annoncez la barbe dans votre prochaine campagne.",
    "Votre panier moyen est de 22 €, encaissé surtout le samedi.",
    "Proposez le mardi une offre barbe.",
    "À la caisse, scannez la carte de chaque client.",
    "Proposez un duo père-fils le mercredi.",
    "Pendant le shampoing, parlez du soin.",
    "Une fois la coupe finie, proposez le prochain rendez-vous.",
    "À la fin de la prestation, demandez un avis Google.",
    "Après la coupe, envoyez un message pour fixer la prochaine visite.",
    "Dix jours après la coupe, proposez par message une retouche de barbe.",
    "Avant la coupe, au fauteuil, proposez la barbe.",
    "Au diagnostic, proposez le soin : une fois la coupe finie, il est trop tard.",
    "Proposez la barbe en installant le client. À la caisse, scannez sa carte FidClic.",
    "Votre panier moyen est de 22,31 €, d'après les passages en caisse. Proposez une formule coupe + barbe en vitrine.",
    "Au départ, offrez un café.",
    "En caisse, proposez une huile à barbe à emporter.",
    "Présentez la formule coupe + barbe sur la carte des tarifs.",
    "Lancez une campagne : -10 % le lundi sur la barbe.",
    "Proposez une offre à ceux qui ne sont pas revenus après leur première coupe.",
    "Au comptoir, présentez la carte de fidélité.",
    "Quand le client part, remerciez-le par son prénom.",
    "Réglez vos horaires, puis proposez un créneau le lundi.",
]


def main():
    import server
    import auth
    import httpx
    import features.copilot as C
    import features.dashboard_home as DH
    import features.insights_page as I
    from models import TokenData
    from services import activities as A
    from services import journeys as J
    from services import llm
    from services import playbooks as PB

    db = server.db
    for mod in (I, C, DH):
        mod._db = db
    keys = [a["key"] for a in A.ACTIVITIES]
    play = lambda k: PB.of({"sector": A.BY_KEY[k]["sector"], "activity_key": k})          # noqa: E731

    print("\nChaque métier dit comment il marche")
    bad = [k for k in keys if not all(J.of(k).get(f) for f in ("choix", "plus", "jamais")) or len(J.of(k)["gestes"]) < 3]
    check(f"all {len(keys)} activities: when the client decides, where to offer more, what not to do, 3 actions or more", bad == [], bad)
    own = [k for k in keys if k not in J.JOURNEYS]
    check("each has its own, none falls on another trade's", own == [], own)
    same = [(a, b) for i, a in enumerate(keys) for b in keys[i + 1:] if J.of(a)["gestes"] == J.of(b)["gestes"]]
    check("no two trades have the same actions", same == [], same)
    texts = {k: " ".join([J.of(k)["choix"], J.of(k)["plus"], J.of(k)["jamais"], J.of(k).get("panier") or "", *J.of(k)["gestes"]]) for k in keys}
    check("no figure without a source", not [k for k, t in texts.items() if re.search(r"\d\s?%", t.replace("5 %", ""))],
          [k for k, t in texts.items() if re.search(r"\d\s?%", t.replace("5 %", ""))])
    check("short enough for every brief", max(len(t) for t in texts.values()) < 1500, max((len(t), k) for k, t in texts.items()))
    check("an unknown activity reads as « autre »", J.of("zzz") == J.of("autre") and J.of(None) == J.of("autre"))
    J.of("barbier")["gestes"].append("x")
    check("a copy is handed out", "x" not in J.of("barbier")["gestes"])
    check("tabac: never promoted; alcool: never pushed", not any(PB.breaks_rules(play(k), J.of(k).get("panier"))
          for k in ("tabac_presse", "bar_tabac", "bar", "bar_vin", "caviste", "cbd")))

    print("\nLe mauvais moment est reconnu")
    services = ["barbier", "coiffure_homme", "coiffure_femme", "coiffure_mixte", "institut", "onglerie", "spa_massage"]
    for k in services:
        miss = [t for t in BAD if not J.ill_timed(k, t)]
        check(f"{k}: a prestation sold at the till is caught", miss == [], miss)
        wrong = [t for t in GOOD if J.ill_timed(k, t)]
        check("…and good advice is left alone", wrong == [], wrong)
    for k in services:
        miss = [t for t in SLY if not J.ill_timed(k, t)]
        check(f"{k}: said otherwise, caught too", miss == [], miss)
        wrong = [t for t in FINE if J.ill_timed(k, t)]
        check("…and what is right stays", wrong == [], wrong)
    table = ["À la fin du repas, proposez le café gourmand.", "Au dessert, proposez un digestif maison.", "En apportant les plats, proposez un verre de vin.",
             "Avant le départ du groupe, prenez la réservation suivante."]
    check("a restaurant still sells until the end of the meal", not [t for t in table if J.ill_timed("restaurant", t)],
          [t for t in table if J.ill_timed("restaurant", t)])
    check("…but not with the bill", all(J.ill_timed("restaurant", t) for t in ("Quand vous apportez l'addition, proposez un dessert.", "Au moment de payer, proposez une entrée.")))
    check("two sentences: both go, the others stay", J.without_ill_timed("barbier", "Bonjour. Le bon moment : le passage en caisse. Proposez une taille de barbe. Bonne journée.") == "Bonjour. Bonne journée.",
          J.without_ill_timed("barbier", "Bonjour. Le bon moment : le passage en caisse. Proposez une taille de barbe. Bonne journée."))
    long = "À la caisse " + "une fois que quand le client " * 3000
    t0 = dt.datetime.now()
    J.without_ill_timed("barbier", long + " proposez la barbe. " * 500)
    check("a very long answer is read fast", (dt.datetime.now() - t0).total_seconds() < 2, dt.datetime.now() - t0)
    check("a boulangerie sells at the till: nothing to catch", not any(J.ill_timed(k, t) for k in ("boulangerie", "boucherie", "kebab", "coffee_shop", "autre")
                                                                      for t in BAD + SLY))
    check("a restaurant: no dessert with the bill", J.ill_timed("restaurant", "Au moment de l'addition, proposez un dessert."))
    check("…but at the order, yes", not J.ill_timed("restaurant", "Proposez un dessert à la prise de commande."))
    check("…and a take-away is sold at the till", not J.ill_timed("restaurant", "En caisse, proposez une boisson avec les commandes à emporter."))
    check("a gym: nothing is sold visit by visit", J.ill_timed("fitness", "En caisse, proposez une séance de coaching."))
    check("an opticien: the second pair is chosen with the first", J.ill_timed("opticien", "Au moment de payer, proposez une deuxième paire."))
    check("None, a number: never a crash", J.ill_timed("barbier", None) is None and J.ill_timed(None, "x") is None)
    two = "Vos 2 priorités :\n\n- **Lundi** : -10 % le lundi.\n- **Panier** : à la caisse, proposez une barbe. Votre panier est de 22 €.\n- **Inactifs** : relancez-les."
    cut = J.without_ill_timed("barbier", two)
    check("only that idea goes, the others stay", "Lundi" in cut and "Inactifs" in cut and "barbe" not in cut and "22 €" not in cut, cut)
    check("a paragraph loses only its sentence", J.without_ill_timed("barbier", "Le lundi est calme. En caisse, proposez une barbe. Relancez vos inactifs.")
          == "Le lundi est calme. Relancez vos inactifs.", J.without_ill_timed("barbier", "Le lundi est calme. En caisse, proposez une barbe. Relancez vos inactifs."))

    print("\nCe que l'IA sait du métier")
    ctx = {k: PB.prompt_context(play(k), 11) for k in keys}
    check("every brief says when the client decides and what makes no sense", all(J.of(k)["choix"] in ctx[k] and J.of(k)["jamais"] in ctx[k] for k in keys))
    adv = PB.prompt_context(play("barbier"), 11, advice=True)
    check("the chat also gets the trade's actions", all(g in adv for g in J.of("barbier")["gestes"]) and J.of("barbier")["gestes"][0] not in ctx["barbier"])
    check("Autopilot still promises nothing", "Si tu proposes une offre" not in PB.prompt_context(play("barbier"), 11, offer=False))
    check("the chat is told to check the moment, who and when", all(w in C._SYSTEM for w in ("peut encore dire oui", "qui fait quoi", "quand")), C._SYSTEM[-900:])

    print("\nInsights, métier par métier")
    now = dt.datetime(2026, 11, 10, 12, tzinfo=dt.timezone.utc)
    for k in keys:
        db.tenants.insert_one({"id": f"t_{k}", "slug": f"t_{k}", "name": f"Commerce {k}", "sector": A.BY_KEY[k]["sector"], "activity_key": k,
                               "plan": "vip", "subscription_status": "active", "is_active": True})
        db.customers.insert_many([{"id": f"{k}{i}", "tenant_id": f"t_{k}", "name": f"C{i}", "barcode_id": f"FT-{k}{i}", "visits": 1 + i, "tier": "bronze",
                                   "total_amount_paid": 20.0 * (1 + i), "created_at": now - dt.timedelta(days=200),
                                   "last_visit_date": now - dt.timedelta(days=5 + 30 * i)} for i in range(6)])
        db.visits.insert_many([{"id": f"v{k}{i}", "tenant_id": f"t_{k}", "customer_id": f"{k}{i % 6}", "amount_paid": 22.0,
                                "visit_time": now - dt.timedelta(days=1 + i, hours=i % 8)} for i in range(24)])
    pages = {k: I._payload(f"t_{k}", now) for k in keys}
    shelf = lambda k, s: {x["key"]: x for x in pages[k][s]["all"]}                        # noqa: E731
    def words(k):
        return [f"{x.get('title', '')}. {x.get('body', '')}" for s in ("opportunities", "actions", "ideas") for x in pages[k][s]["all"]] + [
            f"{x['title']}. {x['body']}" for x in (pages[k].get("tips") or {}).get("all", [])]
    bad = [(k, t) for k in keys for t in words(k) if J.ill_timed(k, t)]
    check("no card of any trade sells at the wrong moment", bad == [], bad)
    b = shelf("barbier", "opportunities")["panier_moyen"]["body"]
    check("barbier: the basket card speaks of before the cut", "avant" in b and "22" in b, b)
    check("boulangerie: at the counter, while serving", "comptoir" in shelf("boulangerie", "opportunities")["panier_moyen"]["body"])
    gym = [k for k in keys if A.BY_KEY[k]["sector"] == "gym"]
    check("a gym has no basket to raise", not [k for k in gym if "panier_moyen" in shelf(k, "opportunities")])
    same = {}
    for k in keys:
        o = shelf(k, "opportunities").get("panier_moyen")
        if o:
            same.setdefault(re.sub(r"^.*?€\. ", "", o["body"]), []).append(k)
    check("no basket card is written twice", all(len(v) == 1 for v in same.values()), [v for v in same.values() if len(v) > 1])
    thin = [k for k in keys if not any(x.get("sector") for x in pages[k]["opportunities"]["all"])]
    check("every trade has advice of its own all year round", thin == [], thin)
    bodies = {k: {x["title"] for x in pages[k]["opportunities"]["all"] if x.get("sector")} for k in keys}
    check("salons and spas: the next visit is fixed before leaving", "avant le départ" in " ".join(bodies["barbier"]) and "caisse" not in " ".join(bodies["barbier"]), bodies["barbier"])

    print("\nLes idées qui n'ont pas de sens pour ce métier")
    ideas = {k: set(shelf(k, "ideas")) | set(shelf(k, "opportunities")) for k in keys}
    check("a restaurant is closed at 16 h: no Happy Hour", not [k for k in ("restaurant", "pizzeria", "sushi", "kebab", "burger", "traiteur", "restauration_rapide")
                                                                if "happy_hour" in ideas[k]])
    check("…a bar and a café keep it", "happy_hour" in ideas["bar"] and "happy_hour" in ideas["cafe"])
    check("a subscription is not discounted by the hour", not [k for k in gym if "heures_creuses" in ideas[k]])
    check("no « venir à deux » at the barber's, the gym, the pressing", not [k for k in ("barbier", "fitness", "pressing", "opticien", "tabac_presse") if "saint_valentin" in ideas[k]])
    check("the idea shelf is never short", all(len(pages[k]["ideas"]["all"]) >= 4 for k in keys), {k: len(pages[k]["ideas"]["all"]) for k in keys if len(pages[k]["ideas"]["all"]) < 4})
    over = re.compile(r"(?<!\d)(?:[6-9]|[1-9]\d)\s?%")
    for k in ("librairie", "tabac_presse", "bar_tabac"):
        tpl = I._templates(play(k)["food"], play(k))
        loud = [x for x in words(k) if over.search(x)] + [n for n, t in tpl.items() if n not in ("happy_hour",) and over.search(t["title"] + t["message"])]
        loud += [play(k)["offer"]] if over.search(play(k)["offer"]) else []
        check(f"{k}: the law fixes the price, no discount is offered", loud == [], loud)
    check("…the other trades keep theirs", "-10 %" in I._templates(False, play("barbier"))["seconde_visite"]["message"])
    check("every message still fits a push", all(len(t["title"]) <= 50 and 0 < len(t["message"]) <= 160 for k in keys for t in I._templates(play(k)["food"], play(k)).values()))
    pal = shelf("barbier", "actions")["palier"]["body"]
    check("« 1 prestation offerte »", "1 prestation offerte" in pal and "1 produit offert)" in shelf("boucherie", "actions")["palier"]["body"], pal)

    print("\nLe chat")
    C._llm_ready = lambda: True
    script, seen = [], []

    def fake(system, user, **kw):
        seen.append(user)
        return script.pop(0) if script else json.dumps({"reponse": "fin"})
    real, llm.complete = llm.complete, fake
    T = lambda k: TokenData(user_id="o", email=f"o@{k}.fr", tenant_id=f"t_{k}", role="business_owner")     # noqa: E731
    say = lambda t: json.dumps({"reponse": t}, ensure_ascii=False)                                         # noqa: E731

    def ask(k, *steps, q="Mes 3 priorités ?"):
        script[:], seen[:] = list(steps), []
        return C.answer(T(k), None, q)
    r = ask("barbier", say(two), say("- **Lundi** : -10 % le lundi.\n- **Barbe** : proposez-la avant de commencer la coupe."))
    check("the answer is written again, with the reason", "avant de commencer" in r["reply"] and len(seen) == 2 and J.of("barbier")["jamais"] in seen[1], (r["reply"], len(seen)))
    r = ask("barbier", say(two), say(two))
    check("still wrong: that idea is taken off, the others stay", "Lundi" in r["reply"] and "Inactifs" in r["reply"] and "barbe" not in r["reply"], r["reply"])
    r = ask("barbier", say(two), json.dumps({"outils": [{"nom": "campagnes", "args": {}}]}))
    check("…and a second answer that is none is not used", "Lundi" in r["reply"] and "barbe" not in r["reply"], r["reply"])
    r = ask("barbier", say("À la caisse, proposez une barbe."), say("À la caisse, proposez une barbe."))
    check("never an empty answer", r["reply"].strip() and not J.ill_timed("barbier", r["reply"]), r["reply"])
    r = ask("boulangerie", say(two))
    check("a counter trade: nothing is rewritten, one call", r["reply"] == two and len(seen) == 1, len(seen))
    r = ask("barbier", say("12 visites hier."), q="Combien de visites hier ?")
    check("a good answer costs one call", len(seen) == 1 and r["reply"] == "12 visites hier.", len(seen))
    check("the trade's way of working is in what it reads", J.of("barbier")["choix"] in seen[0], seen[0][:400])

    print("\nPar l'API")
    llm._force_complete = None
    db.users.insert_one({"email": "o@barbier.fr", "role": "business_owner", "tenant_id": "t_barbier", "active": True})
    H = {"Authorization": "Bearer " + auth.create_access_token({"sub": "o@barbier.fr", "role": "business_owner", "tenant_id": "t_barbier"})}

    def http(m, u, **kw):
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://t") as ac:
                return await ac.request(m, u, headers=kw.pop("headers", H), **kw)
        return asyncio.run(go())
    script[:] = [say(two), say(two)]
    r = http("POST", "/api/owner/copilot/chat", json={"message": "Mes 3 priorités ?"})
    check("POST /copilot/chat never sells a barbe at the till", r.status_code == 200 and "barbe" not in r.json()["reply"] and "Lundi" in r.json()["reply"], r.text[:300])
    kept = db.copilot_chats.find_one({"tenant_id": "t_barbier", "role": "assistant"})
    check("…nor keeps it", kept and "barbe" not in kept["text"], kept)
    r = http("GET", "/api/owner/insights/page")
    check("GET /insights/page carries it", r.status_code == 200 and not any(J.ill_timed("barbier", x["body"]) for x in r.json()["opportunities"]["all"]), r.status_code)
    dash = DH._recommendations({"inactive": 3}, {"sent": 1}, [], {"is_set": True}, play("barbier"), now)
    check("the dashboard's advice too", not any(J.ill_timed("barbier", x["body"]) for x in dash) and any(x["key"].startswith("pb_") for x in dash), dash)
    llm.complete = real

    print(f"\n{passed} passed, {failed} failed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
