"""
L'IA suit ce que le commerçant a dit (user, 2026-12-10: « AI galat offer likh
hi kyun raha hai… jo bhi owner ne brain mein likha hai, woh properly kyun nahi
follow ho sakta »).

- no text of the IA announces an offer, a gift, a price, a link or a phone
  number the owner did not write; asked again once with the reason, else
  refused plainly;
- « jamais de promo », a full or closed day: never in what the IA writes, nor
  in a ready message, nor among the ideas;
- an answer cut short is no answer, and the IA has room to finish;
- which establishment a line is about is asked, never guessed;
- 30 lines a day an account; the same line never twice.

Run: cd api && /usr/local/bin/python3 tests/test_ai_follows_owner.py
"""
import asyncio
import contextlib
import datetime as dt
import io
import json
import os
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-follows-owner")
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
    from features import ai_meter as AM
    from features import autopilot as AP
    from features import copilot_memory as CM
    from features import memory_ideas as MI
    from services import llm
    from services import said_guard as G

    db = server.db

    def http(method, url, headers=None, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.new_event_loop().run_until_complete(run())

    def tok(email, role, tid, **kw):
        return {"Authorization": "Bearer " + auth.create_access_token({"sub": email, "role": role, "tenant_id": tid, **kw})}

    # ------------------------------------------------------------ the guard, alone
    print("Ce que l'IA n'a pas le droit d'inventer")
    for t in ["Une taille de barbe vous est offerte", "Un café offert", "Offert !", "Une c0upe 0fferte", "ＯＦＦＥＲＴ", "of​fert pour vous",
              "moitié prix ce mardi", "à moitié prix", "-20 % lundi", "20% de remise", "moins cinquante pour cent", "-5 €", "5 euros de moins",
              "2 achetés = 1 en plus", "2 achetés, le 3e gratuit", "1 acheté 1 offert", "Une surprise vous attend", "Un cadeau vous attend",
              "Vos points sont doublés", "points doubles", "tampons bonus", "Une offre spéciale vous attend", "Une promo rien que pour vous",
              "nous vous offrons le café", "on vous offre un soin", "Nous aurons le plaisir de vous offrir quelque chose", "bon plan du jour",
              "prix cassés", "demi-tarif", "tarif réduit", "une ristourne", "Un soin gratuit", "free coffee", "deux pour le prix d'un"]:
        check(f"invented: « {t} »", G.invented(t, "Remplir le lundi") == "offre", G.invented(t, "Remplir le lundi"))
    for t in ["bit.ly/abcd", "fidclic[.]fr cliquez", "Voyez https://mauvais.example", "www.exemple", "rdv sur salon.com", "t.me/salon", "<b>x</b>", "salon (.) fr"]:
        check(f"invented link: « {t} »", G.invented(t, "Remplir le lundi") == "lien", G.invented(t, "Remplir le lundi"))
    for t in ["Appelez le 06 12 34 56 78", "au 0612345678", "+33 6 12 34 56 78", "écrivez à a@b.fr"]:
        check(f"invented contact: « {t} »", G.invented(t, "Remplir le lundi") == "contact", G.invented(t, "Remplir le lundi"))
    for t in ["Venez nous voir lundi", "Offrez-vous une pause", "Offrez-vous un moment de calme lundi", "Le salon fête ses 10 ans !", "À 19 h, on vous attend",
              "Merci pour votre fidélité", "Votre remise en beauté", "Une attention particulière", "Ouvert de 9h à 19h30.Venez", "Le 24 décembre", "La saison des fêtes",
              "Notre carte évolue", "Réservez votre créneau", "{first_name}, on vous attend chez {business_name}", "", None]:
        check(f"fine: « {t} »", G.invented(t, "Remplir le lundi") is None, G.invented(t, "Remplir le lundi"))
    check("the owner wrote it: allowed", G.invented("Profitez de -10 % le mardi", "Je fais -10% aux familles le mardi") is None)
    check("…but not another figure", G.invented("Profitez de -20 % le mardi", "Je fais -10% aux familles le mardi") == "offre")
    check("…nor 10 € for 10 %", G.invented("10 € de moins", "Je fais -10% aux familles") == "offre")
    check("« un café offert » written by the owner: allowed", G.invented("Un café offert lundi", "Lundi, un café offert") is None)
    check("an offer asked without saying which: « une offre » only", G.invented("Une offre vous attend", "Promouvoir une offre spéciale") is None
          and G.invented("Un café offert vous attend", "Promouvoir une offre spéciale") == "offre")
    check("« sans promo » is not asking for one", G.invented("Une offre vous attend", "Faire revenir sans promo") == "offre"
          and G.invented("Une promo !", "Je ne fais jamais de promo") == "offre")
    check("his own link and number are allowed", G.invented("Réservez sur salon.fr", "Mon site est salon.fr") is None
          and G.invented("Appelez le 06 12 34 56 78", "Appelez le 0612345678") is None)
    check("strict (the IA's own ideas): no new figure either", G.invented("Plus que 3 places", "Le lundi est calme", strict=True) == "chiffre"
          and G.invented("Plus que 3 places", "Le lundi est calme") is None and G.invented("10 ans ensemble", "10 ans en mars", strict=True) is None)
    check("10 000 characters: at once", (lambda t0: (G.invented("offre pour le prix " * 600, "x"), dt.datetime.now() - t0)[1])(dt.datetime.now()).total_seconds() < 1)
    cons = {"closed": {0}, "full": {5}, "avoid": {"parrainage"}}
    check("a full day, a closed day, a thing he refuses", G.contrary("Passez samedi !", "Fêtes", cons) == "jour" and G.contrary("À lundi !", "Fêtes", cons) == "jour"
          and G.contrary("Parrainez un ami", "Fêtes", cons) == "refus")
    check("…unless he asks for it now", G.contrary("Passez samedi !", "Remplir le samedi", cons) is None and G.contrary("Parrainez un ami", "Un message de parrainage", cons) is None)
    check("another day is fine", G.contrary("À mardi !", "Fêtes", cons) is None)

    # ------------------------------------------------------------ the model's answer is whole
    print("\nUne réponse coupée n'est pas une réponse")
    real_call, sent = AM.call, []

    def answered(*stops):
        stops = list(stops)

        def call(name, model, url, headers, body, **kw):
            sent.append({"model": model, "max": body["max_tokens"], "user": body["messages"][0]["content"]})
            stop, text = stops.pop(0)
            return {"content": [{"type": "text", "text": text}], "stop_reason": stop}, None
        AM.call = call
    os.environ["ANTHROPIC_API_KEY"] = "test"
    answered(("end_turn", "TITRE: A"))
    llm.complete("s", "u", max_tokens=180, feature="campaign_ai")
    check("room to think on top of the answer's length", sent[-1]["max"] >= 180 + 1000, sent[-1])
    answered(("max_tokens", "Votre fauteuil vous att"), ("end_turn", "Entier"))
    check("cut short: the next model is asked", llm.complete("s", "u", max_tokens=180, feature="campaign_ai") == "Entier", sent[-2:])
    answered(("max_tokens", "Votre faut"), ("max_tokens", "Votre fau"))
    check("cut twice: nothing, never half a message", llm.complete("s", "u", max_tokens=180, feature="campaign_ai") is None)
    AM.call = real_call
    os.environ.pop("ANTHROPIC_API_KEY")
    check("the ideas' answer may be long", AM.out_cap("copilot_memory") >= 3000)
    real_send = AM._send
    os.environ["ANTHROPIC_API_KEY"] = "test"
    AM._send = lambda *a, **k: (200, {"content": [{"type": "text", "text": "coup"}], "stop_reason": "max_tokens", "usage": {"input_tokens": 1, "output_tokens": 1}})
    llm.complete("cache", "cache", max_tokens=100, temperature=0.1, feature="copilot_memory", tenant_id="zz")
    check("a cut answer is not kept to be replayed", db.ai_cache.count_documents({}) == 0, db.ai_cache.count_documents({}))
    AM._send = real_send
    os.environ.pop("ANTHROPIC_API_KEY")

    # ------------------------------------------------------------ « Rédiger »
    print("\n« Rédiger » : le message que l'IA écrit")
    db.tenants.insert_many([{"id": t, "slug": t, "name": f"Barbier {t}", "sector": "salon", "activity_key": "barbier", "plan": "vip",
                             "is_active": True, "subscription_status": "active"} for t in ("t", "x")])
    db.users.insert_many([{"email": f"o@{t}.fr", "role": "business_owner", "tenant_id": t, "active": True} for t in ("t", "x")])
    O, X = tok("o@t.fr", "business_owner", "t"), tok("o@x.fr", "business_owner", "x")
    asked = []

    def replies(*texts):
        texts = list(texts)

        def model(system, user):
            asked.append({"system": system, "user": user, "model": llm.asked_model()})
            return texts.pop(0) if texts else texts_last[0]
        texts_last = [texts[-1]]
        llm._force_complete = model
        asked.clear()
    GOOD, GIFT = "TITRE: On vous attend\nMESSAGE: Votre fauteuil vous attend, passez nous voir.", "TITRE: Merci\nMESSAGE: Une taille de barbe vous est offerte."

    def draft(objective="Faire revenir les clients inactifs", h=O, **kw):
        return http("POST", "/api/owner/campaigns/ai-draft", h, json={"objective": objective, **kw})
    replies(GOOD)
    r = draft()
    check("a message with nothing invented goes through", r.status_code == 200 and r.json()["message"].startswith("Votre fauteuil"), r.text)
    check("…asked once", len(asked) == 1)
    check("the IA is no longer shown an example of a gift", "taille de barbe offerte" not in asked[0]["user"] and "Si tu proposes une offre" not in asked[0]["user"], asked[0]["user"])
    check("…and is told to invent none", "offre" in asked[0]["user"] and "pas écrit" in asked[0]["user"], asked[0]["user"])
    replies(GIFT, GOOD)
    r = draft()
    check("an invented gift: asked again, the good one is shown", r.status_code == 200 and "offerte" not in r.json()["message"], r.text)
    check("…by the stronger model, told why", len(asked) == 2 and asked[1]["model"] != asked[0]["model"] and "refusée" in asked[1]["user"], [a["user"][-200:] for a in asked])
    replies(GIFT, GIFT)
    r = draft()
    check("twice: refused plainly, never shown", r.status_code == 503 and "offre" in r.json()["detail"], r.text)
    replies("TITRE: Lundi\nMESSAGE: Une offre vous attend lundi.")
    check("the owner asks for an offer: « une offre » is fine", draft("Promouvoir une offre spéciale").status_code == 200)
    replies("TITRE: Lundi\nMESSAGE: -10 % sur votre coupe.")
    check("the offer set in the campaign is the one written", draft("Promouvoir une offre", offer={"discount_type": "percent", "discount_value": 10}).status_code == 200
          and "-10 %" in asked[0]["user"], asked[0]["user"])
    replies("TITRE: Lundi\nMESSAGE: -30 % sur votre coupe.")
    check("…another figure is refused", draft("Promouvoir une offre", offer={"discount_type": "percent", "discount_value": 10}).status_code == 503)
    for bad in ({"discount_type": "x", "discount_value": "abc"}, {"discount_type": "percent", "discount_value": "1e999"}, {"discount_type": ["percent"], "discount_value": 5}, {}, None):
        replies(GOOD)
        check(f"a broken offer never breaks the draft: {bad}", draft(offer=bad).status_code == 200)
    say = lambda t, h=O, **kw: http("POST", "/api/me/ai-memory", h, json={"text": t, **kw})   # noqa: E731
    llm._force_complete = None
    for t in ("Je ne fais jamais de promo", "Le samedi est complet", "Je ferme le lundi", "Pas de parrainage"):
        assert say(t).status_code == 200
    replies("TITRE: Samedi\nMESSAGE: Passez nous voir samedi !", GOOD)
    r = draft()
    check("a full day is not offered", r.status_code == 200 and "samedi" not in r.json()["message"].lower() and len(asked) == 2, r.text)
    check("his lines are in what the IA reads, with the firm rules", "jamais de promo" in asked[0]["user"] and "samedi" in asked[0]["user"].lower())
    check("…and what is internal stays internal", "ne le raconte pas" in asked[0]["user"], asked[0]["user"])
    replies("TITRE: Ami\nMESSAGE: Parrainez un ami !", GOOD)
    check("what he refuses is not written", draft().status_code == 200 and len(asked) == 2)
    replies("TITRE: Samedi\nMESSAGE: Passez nous voir samedi !")
    check("…but what he asks for now is", draft("Un message pour samedi").status_code == 200 and len(asked) == 1)
    replies("TITRE: Samedi\nMESSAGE: Passez nous voir samedi !")
    check("another shop is not concerned", draft(h=X).status_code == 200 and len(asked) == 1)

    print("\nLe chat Copilote")
    TEXT = "Bonjour, les fêtes approchent : réservez votre prochain rendez-vous, {} avec votre coupe."
    quoted = lambda t: json.dumps({"reponse": f"Voici un message : « {t} » À envoyer depuis Campagnes."}, ensure_ascii=False)   # noqa: E731
    BAD, FINE = TEXT.format("une taille de barbe vous est offerte"), TEXT.format("on vous attend")
    chat = lambda m, h=X: http("POST", "/api/owner/copilot/chat", h, json={"message": m})   # noqa: E731
    db.copilot_chats.delete_many({})
    replies(quoted(FINE))
    r = chat("Écris un message pour mes clients inactifs")
    check("a message with nothing invented is shown", r.status_code == 200 and FINE in r.json()["reply"], r.text[:300])
    check("…the IA is not handed a gift to promise", "Si tu proposes une offre" not in asked[0]["user"], asked[0]["user"][:400])
    replies(quoted(BAD), quoted(FINE))
    r = chat("Écris un message pour mes clients inactifs")
    check("an invented gift in it: written again", "offerte" not in r.json()["reply"] and len(asked) == 2 and "refusée" in asked[1]["user"], r.text[:300])
    replies(quoted(BAD))
    r = chat("Écris un message pour mes clients absents")
    check("twice: said plainly, never shown", r.status_code == 200 and "offerte" not in r.json()["reply"] and "offre" in r.json()["reply"], r.text[:300])
    replies(quoted(BAD))
    r = chat("Propose une offre pour mes clients inactifs")
    check("he asks for an offer: the IA may propose one", BAD in r.json()["reply"] and "Si tu proposes une offre" in asked[0]["user"], r.text[:300])
    replies(quoted(BAD))
    check("…and write the one just talked about", BAD in chat("Ok, écris le message").json()["reply"])
    db.copilot_chats.delete_many({})
    replies(quoted("Une taille de barbe offerte"))
    check("a few words quoted are no message", "offerte" in chat("Qu'est-ce qui plaît chez les barbiers ?").json()["reply"])
    replies(quoted("Samedi, on vous attend nombreux pour votre coupe des fêtes, réservez vite votre place chez nous !"), quoted(FINE))
    check("what he said holds in the chat's messages too", "Samedi" not in chat("Écris un message pour mes clients", O).json()["reply"] and len(asked) == 2)

    print("\nLes automatisations et l'Autopilote")
    replies(GIFT, "TITRE: Bonjour\nMESSAGE: On pense à vous, {prénom}.")
    r = http("POST", "/api/owner/automations/ai-draft", O, json={"objective": "souhaiter un bon anniversaire"})
    check("automation: the invented gift is written again", r.status_code == 200 and "offerte" not in r.json()["body"] and len(asked) == 2, r.text)
    replies(GIFT, GIFT)
    r = http("POST", "/api/owner/automations/ai-draft", O, json={"objective": "souhaiter un bon anniversaire"})
    check("…twice: refused plainly", r.status_code in (502, 503) and "offre" in r.json()["detail"], r.text)
    key = next(iter(AP.TEMPLATES))
    replies(GIFT, GIFT)
    check("Autopilote: its own safe message instead", AP.write("t", key)[2] == "modele")
    replies(GIFT, GOOD)
    check("…or the second answer", AP.write("t", key)[2] == "ia")
    replies("TITRE: Samedi\nMESSAGE: Passez samedi !", "TITRE: Samedi\nMESSAGE: Passez samedi !")
    check("…never a full day", AP.write("t", key)[2] == "modele")
    llm._force_complete = lambda *a: (_ for _ in ()).throw(RuntimeError("x"))
    check("a model that fails: the safe message", AP.write("t", key)[2] == "modele")
    real, G.problems = G.problems, lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))
    replies(GOOD)
    check("a broken check never loses « Rédiger »", draft().status_code == 200)
    G.problems = real
    llm._force_complete = None

    # ------------------------------------------------------------ ready messages
    print("\nLes messages tout prêts")

    def ready(key, h=O, q=""):
        return http("GET", f"/api/owner/insights/templates/{key}{q}", h)
    for key in ("offre_jour?day=3", "offre_moment", "client:c1", "seg:all"):
        db.customers.update_one({"id": "c1"}, {"$set": {"id": "c1", "tenant_id": "t", "name": "Ana", "visits": 2, "barcode_id": "F1", "deleted_at": None,
                                                        "created_at": dt.datetime.now(UTC)}}, upsert=True)
        r = ready(key)
        if r.status_code == 404:
            continue
        t = r.json()
        check(f"« jamais de promo »: the ready message « {key} » holds no offer", r.status_code == 200 and not G.offers(f"{t['title']} {t['message']}"), t)
    check("…it still goes to the same clients", ready("client:c1").json()["audience"]["ids"] == ["c1"])
    check("a shop that said nothing keeps its offers", G.offers(ready("offre_moment", X).json()["message"]), ready("offre_moment", X).text)

    # ------------------------------------------------------------ the ideas of the model
    print("\nLes idées tirées d'une phrase")
    from services import playbooks as PB
    line = {"id": "f", "text": "Je ne fais jamais de promo"}

    def idea(msg="Bonjour, passez nous voir.", why="x", f=line):
        return MI._idea({"titre": "Idée", "pourquoi": why, "titre_message": "Bonjour", "message": msg, "cible": "all", "fait": 1}, [f], PB.of(None))
    check("« sans promo » in the reason shown to the owner is no promise", idea(why="Une idée sans promo ni remise") is not None)
    for m in ("moitié prix ce mardi", "bit.ly/abcd", "fidclic[.]fr", "2 achetés = 1 en plus", "Appelez le 06 12 34 56 78", "cinquante pour cent", "Une c0upe 0fferte",
              "Plus que 3 places", "Une offre vous attend"):
        check(f"refused: « {m} »", idea(m) is None)
    check("the firm refusals hold on the ideas too", MI._idea({"titre": "Samedi", "pourquoi": "x", "titre_message": "Samedi", "message": "Venez samedi", "cible": "all", "fait": 1},
                                                              [line], PB.of(None), {"full": {5}, "closed": set(), "avoid": set()}) is None)
    check("what is internal must not be told", "interne" in MI._SYSTEM)
    two = '{"effets": [], "idees": []}'
    check("two answers sent at once: the last whole one counts",
          MI._read('{"effets": [], "idees": [}\n\nCorrection :\n{"effets": [], "idees": [1]}') == {"effets": [], "idees": [1]})
    check("…text around it too", MI._read(f"Voici :\n```json\n{two}\n```") == {"effets": [], "idees": []})
    check("…nothing to read → None", MI._read("rien") is None and MI._read("") is None and MI._read(None) is None and MI._read("[1]") is None)
    check("…an endless answer is read quickly", MI._read("{" * 50_000) is None)

    def kept_effect(text, effect="cacher"):
        f = {"id": "kf" + str(abs(hash(text))), "text": text}
        MI._keep("x", [f], {"effets": [{"idee": "avis_google", "effet": effect, "fait": 1}]}, PB.of(None))
        return db.copilot_memory_ideas.find_one({"tenant_id": "x", "fid": f["id"]})["effects"]["avis_google"]
    check("an advice is hidden only by a line that refuses something", kept_effect("Karim, notre barbier, est parti") == "moins"
          and kept_effect("Le lundi est très calme") == "moins")
    check("…a refusal hides it", kept_effect("Je ne veux pas d'avis Google") == "cacher" and kept_effect("Arrêtez les avis") == "cacher")
    q = None
    llm._force_complete = lambda *a: "[]"
    say("Karim est parti", X)
    q = MI.question("x")
    check("room for a whole answer", q[1][2] >= 2000, q and q[1][2])
    llm._force_complete = None

    # ------------------------------------------------------------ « jamais » means never
    print("\n« Jamais » veut dire jamais")
    cons = CM.constraints("t", "o@t.fr")
    eff = lambda item, keys: CM.item_effect(item, keys, cons)   # noqa: E731
    check("« jamais de promo »: an offer is not shown any more", eff({"title": "Créer une offre spéciale jeudi"}, "offre_jour") == (None, None), eff({"title": "x"}, "offre_jour"))
    check("…nor one named only by its title", eff({"title": "Lancez une promo"}, "autre")[0] is None)
    check("…an idea that merely mentions one stays, lower", eff({"title": "Relancer 12 clients", "description": "avec une offre"}, "autre")[0] == 0.5)
    check("the other ideas stay", eff({"title": "Demander des avis"}, "avis_google")[0] == 1.0)
    cons2 = {**cons, "fill": {1}, "said": {**cons["said"], ("fill", 1): "plus de monde le mardi"}}
    check("a day to fill does not bring a refused offer back", CM.item_effect({"title": "Offre du mardi", "cta": {"day": 1}}, "offre_jour", cons2)[0] is None)
    it = next(i for i in http("GET", "/api/me/ai-memory", O).json()["items"] if "promo" in i["text"])
    check("the brain says it", any(e["text"] == "Plus proposé : offres et promotions" for e in it["effects"]), it["effects"])

    # ------------------------------------------------------------ which establishment
    print("\nDe quel établissement parle la phrase ?")
    db.tenants.insert_one({"id": "f", "slug": "f", "name": "Café", "sector": "cafe", "plan": "vip", "is_active": True, "subscription_status": "active",
                           "branches": [{"id": "b1", "name": "Café Nord"}, {"id": "b2", "name": "Café Sud"}]})
    db.users.insert_many([{"email": "o@f.fr", "role": "business_owner", "tenant_id": "f", "active": True},
                          {"email": "m@f.fr", "role": "manager", "tenant_id": "f", "active": True, "branch_ids": ["b2"]}])
    F, MF = tok("o@f.fr", "business_owner", "f"), tok("m@f.fr", "manager", "f")

    def line(fid, h=F):
        return next(i for i in http("GET", "/api/me/ai-memory", h).json()["items"] if i["id"] == fid)

    def choose(fid, store, h=F):
        return http("POST", f"/api/me/ai-memory/{fid}/store", h, json={"store": store})
    a = say("Mes clients viennent du nord de la ville, le samedi est complet", F).json()["item"]
    check("a word of a name is not enough: nothing is guessed", a["store"] is None, a)
    check("…it is asked", line(a["id"])["ask_store"] is True, line(a["id"]))
    check("…and until then no establishment loses its Saturday", not any(5 in CM.constraints("f", "o@f.fr", [s])["full"] for s in ("b1", "b2")) )
    r = choose(a["id"], "b1")
    check("answered: Café Nord only", r.status_code == 200 and line(a["id"])["store_name"] == "Café Nord" and line(a["id"])["ask_store"] is False, r.text)
    check("…its Saturday, not the other's", 5 in CM.constraints("f", "o@f.fr", ["b1"])["full"] and 5 not in CM.constraints("f", "o@f.fr", ["b2"])["full"])
    b = say("Le mardi est complet", F).json()["item"]
    check("no establishment chosen: asked too", line(b["id"])["ask_store"] is True)
    check("…« tous » until answered, nothing names one", all(1 in CM.constraints("f", "o@f.fr", [s])["full"] for s in ("b1", "b2")))
    check("« tous les établissements » is an answer", choose(b["id"], None).status_code == 200 and line(b["id"])["ask_store"] is False and line(b["id"])["store"] is None)
    c = say("Le jeudi est complet", F, store="").json()["item"]
    check("« tous » chosen while adding: not asked", line(c["id"])["ask_store"] is False, line(c["id"]))
    d = say("Au Café Sud, le vendredi est complet", F).json()["item"]
    check("the whole name written: that one, not asked", d["store"] == "b2" and line(d["id"])["ask_store"] is False, d)
    e = say("Café Nord et Café Sud ferment le dimanche", F).json()["item"]
    check("both named: all of them… asked", e["store"] is None and line(e["id"])["ask_store"] is True)
    say("Les gens du sud viennent le soir", F)
    check("the IA is told it is not known yet", "établissement à préciser" in CM.memory_block("f", None), CM.memory_block("f", None))
    check("in the chat too, each line's establishment", "Café Nord uniquement" in CM.context("f", "o@f.fr", True), CM.context("f", "o@f.fr", True))
    CM.add("f", "o@f.fr", "Retenu du chat", "chat")
    check("a line kept from the chat is asked too", next(i for i in http("GET", "/api/me/ai-memory", F).json()["items"] if i["text"] == "Retenu du chat")["ask_store"] is True)
    check("one establishment: never asked", not any(i["ask_store"] for i in http("GET", "/api/me/ai-memory", O).json()["items"]))
    m = say("Lundi calme", MF).json()["item"]
    check("an account that holds one establishment: never asked", line(m["id"], MF)["ask_store"] is False)
    check("someone else's line cannot be moved", choose(a["id"], "b2", MF).status_code == 404 and choose(a["id"], "b2", O).status_code == 404)
    check("an unknown establishment, one not held: refused", choose(a["id"], "zz").status_code == 400 and choose(m["id"], "b1", MF).status_code == 403)
    check("without an account: refused", http("POST", f"/api/me/ai-memory/{a['id']}/store", json={"store": "b1"}).status_code in (401, 403))
    check("a read-only visit: refused", choose(a["id"], "b2", tok("o@f.fr", "business_owner", "f", view_only=True, act_by="sa@f.fr")).status_code == 403)
    g = say("Le mercredi est complet", F, store="b1").json()["item"]
    h2 = say("Le mercredi est complet", F, store="b2").json()["item"]
    choose(h2["id"], "b1")
    check("answered like a line already there: one line", [i["id"] for i in http("GET", "/api/me/ai-memory", F).json()["items"] if "mercredi" in i["text"]] == [g["id"]])
    n = http("PATCH", f"/api/me/ai-memory/{a['id']}", F, json={"text": "Le samedi est plein"}).json()["item"]
    check("rewritten: it keeps its establishment", n["store"] == "b1" and line(n["id"])["ask_store"] is False)

    # ------------------------------------------------------------ 30 lines a day, never twice
    print("\n30 lignes par jour, jamais deux fois la même")
    db.copilot_memory.delete_many({"tenant_id": "x"})
    db.copilot_memory_state.delete_many({})
    got = [say(f"Phrase {i} du jour", X) for i in range(CM.LINES_PER_DAY + 2)]
    check("30 lines, then « demain »", CM.LINES_PER_DAY == 30 and [g.status_code for g in got] == [200] * 30 + [429] * 2, [g.status_code for g in got])
    check("…said plainly", "demain" in got[-1].json()["detail"], got[-1].text)
    fid = got[0].json()["item"]["id"]
    check("rewriting counts too", http("PATCH", f"/api/me/ai-memory/{fid}", X, json={"text": "Autre chose"}).status_code == 429)
    check("…a line already there is still answered", say("Phrase 3 du jour", X).status_code == 200 and say("Phrase 3 du jour", X).json().get("already") is True)
    check("deleting is always possible", http("DELETE", f"/api/me/ai-memory/{fid}", X).status_code == 200)
    check("the chat still remembers", CM.add("x", "o@x.fr", "Dit dans le chat", "chat") is not None)
    check("another account is not concerned", say("Une phrase", O).status_code == 200)
    real_now = CM.NOW
    CM.NOW = lambda: real_now() + dt.timedelta(days=1)
    check("the next day: again", say("Le lendemain", X).status_code == 200)
    CM.NOW = real_now
    db.copilot_memory.delete_many({"tenant_id": "x"})
    db.copilot_memory_state.delete_many({})
    res = []
    ts = [threading.Thread(target=lambda: res.append(say("La même phrase", X).status_code)) for _ in range(20)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    check("the same line 20 times at once: one line", db.copilot_memory.count_documents({"tenant_id": "x"}) == 1 and set(res) == {200}, (db.copilot_memory.count_documents({"tenant_id": "x"}), res))
    f = db.copilot_memory.find_one({"tenant_id": "x"})
    http("PATCH", f"/api/me/ai-memory/{f['id']}", X, json={"text": "Changée"})
    check("rewritten, its first words can be written again", say("La même phrase", X).json().get("already") is None and db.copilot_memory.count_documents({"tenant_id": "x"}) == 2)
    http("DELETE", f"/api/me/ai-memory/{f['id']}", X)
    check("deleted, a line can be written again", say("Changée", X).status_code == 200 and db.copilot_memory.count_documents({"tenant_id": "x"}) == 2)
    db.copilot_memory_state.delete_many({})
    res, calls = [], []
    llm._force_complete = lambda *a: (calls.append(1), "{}")[1]

    def many(i):
        res.append(say(f"Encore {i}", X).status_code)
        http("POST", "/api/me/ai-memory/read", X)
    ts = [threading.Thread(target=many, args=(i,)) for i in range(45)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    st = db.copilot_memory_state.find_one({"tenant_id": "x", "by": "o@x.fr"})
    check("45 at once: 30 kept, 15 refused", res.count(200) == 30 and res.count(429) == 15, (res.count(200), res.count(429)))
    check("« lire maintenant » at most 20 times, counted once each", st["reads"] <= CM.READS_PER_DAY, st)
    llm._force_complete = None

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
