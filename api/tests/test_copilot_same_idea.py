"""
One idea, one truth (user, 2026-12-10, Royal Trim): the card said « plus de 35
jours », the chat « plus de 30 jours », the plan « aujourd'hui », the chat
« samedi ou dimanche », the button another message than the chat's « -10 % le
lundi ». « Business lose trust on FidClic. »

  · the number of days of « inactif » is the shop's rule, everywhere;
  · asked for an idea of the page, the chat gives that idea: the card's
    clients and gain, the plan's day, the message its button opens;
  · a request that asks for something else (a discount, a day) goes to the IA,
    which is given the same sheet.

Run: cd api && python3 tests/test_copilot_same_idea.py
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
os.environ.setdefault("JWT_SECRET", "test-secret-same-idea")
os.environ.setdefault("DISABLE_SEED", "1")

passed = failed = 0


def check(label, cond, detail=None):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or detail is None else f"  → {str(detail)[:500]}"))


def main():
    import server
    import auth
    import httpx
    from features import copilot as C
    from features import copilot_tools as CT
    from features import customer_rules as R
    from features import insights_page as I
    from features import store_scope as S
    from models import TokenData
    from services import llm

    db = server.db
    now = dt.datetime.now(dt.timezone.utc)
    for t in ("t", "u"):
        db.tenants.insert_one({"id": t, "slug": t, "name": "Barbier", "sector": "salon", "activity_key": "barbier", "plan": "vip",
                               "subscription_status": "active", "is_active": True})
        db.users.insert_one({"email": f"o@{t}.fr", "role": "business_owner", "tenant_id": t, "active": True})
        db.customers.insert_many([{"id": f"{t}i{i}", "tenant_id": t, "name": f"Inactif {i}", "barcode_id": f"FT-{t}I{i}", "visits": 3, "tier": "bronze",
                                   "total_amount_paid": 66.0, "created_at": now - dt.timedelta(days=200),
                                   "last_visit_date": now - dt.timedelta(days=32 if i < 4 else 50)} for i in range(14)])
        db.customers.insert_many([{"id": f"{t}a{i}", "tenant_id": t, "name": f"Actif {i}", "barcode_id": f"FT-{t}A{i}", "visits": 5, "tier": "bronze",
                                   "total_amount_paid": 110.0, "created_at": now - dt.timedelta(days=200), "last_visit_date": now - dt.timedelta(days=3)} for i in range(20)])
        db.customers.insert_many([{"id": f"{t}n{i}", "tenant_id": t, "name": f"Nouveau {i}", "barcode_id": f"FT-{t}N{i}", "visits": 1, "tier": "bronze",
                                   "total_amount_paid": 22.0, "created_at": now - dt.timedelta(days=33), "last_visit_date": now - dt.timedelta(days=33)} for i in range(5)])
        db.visits.insert_many([{"id": f"{t}v{i}", "tenant_id": t, "customer_id": f"{t}a{i % 20}", "amount_paid": 22.0,
                                "visit_time": now - dt.timedelta(days=1 + i % 50, hours=2)} for i in range(120)])
    real_days, real_load, days = R.active_days, R.load, {"t": 35, "u": 30}

    class Rules(list):
        tid = None

    def load(tid, *a, **k):
        out = Rules(real_load(tid, *a, **k))
        out.tid = tid
        return out
    R.load, R.active_days = load, lambda r: days.get(getattr(r, "tid", None), real_days(r))
    T = lambda t="t": TokenData(user_id="o", email=f"o@{t}.fr", tenant_id=t, role="business_owner")       # noqa: E731
    C._llm_ready = lambda: True
    script, seen = [], []

    def fake(system, user, **kw):
        seen.append(user)
        out = script.pop(0) if script else json.dumps({"reponse": "fin"})
        if kw.get("check"):                              # as services/llm does: refused by its checks, None
            txt = kw["read"](out) if kw.get("read") else out
            return None if txt and kw["check"](txt) else out
        return out
    real, llm.complete = llm.complete, fake
    say = lambda t: json.dumps({"reponse": t}, ensure_ascii=False)                                         # noqa: E731

    def ask(q, *steps, t="t", **kw):
        script[:], seen[:] = list(steps), []
        return C.answer(T(t), None, q, **kw)
    pg = C.page(request=None, token_data=T())
    card = next(r for r in pg["recommendations"]["all"] if r["key"] == "relance_inactifs")
    step = next((s for s in pg["plan"]["steps"] if s["key"] == "relance_inactifs"), None)
    tpl = I.template_body("relance_inactifs", None, None, None, T(), scope=S.resolve(T(), None))

    print("\nLa règle du commerce, partout")
    check("the card says the shop's own number of days", "35 jours" in card["body"], card["body"])
    shop = I.Shop("t", C._now(), S.resolve(T(), None))
    f = C._facts(shop, [], C.forecast_week(shop))
    check("the model is told the same, and never « 30 j »", f["clients_inactifs"]["nombre"] == card["audience"] and "35 jours" in f["clients_inactifs"]["regle"]
          and "clients_inactifs_30j" not in f, f.get("clients_inactifs"))
    d = CT.run(T(), None, S.resolve(T(), None), "segment", {"segment": "inactifs"}, now) if "segment" in CT.TOOLS else None
    names = [n for n, x in CT.TOOLS.items() if "inactifs" in x.doc]
    d = [CT.run(T(), None, S.resolve(T(), None), n, {"segment": "inactifs", "nom": "inactifs", "liste": "inactifs"}, now) for n in names]
    check("the tool that lists them too", any("35 jours" in json.dumps(x.get("data"), ensure_ascii=False) for x in d), (names, d))

    print("\nDemandée, l'idée de la page est l'idée du chat")
    r = ask("Relancer mes clients inactifs", say("Offre de -10 % le lundi, envoi samedi, 30 jours."))
    txt = r["reply"]
    check("the same clients", f"{card['audience']} clients" in txt, txt)
    check("the same rule", "35 jours" in txt and "30 jours" not in txt, txt)
    check("the same estimate", all(m["label"] in txt for m in card["metrics"]), (card["metrics"], txt))
    check("the plan's day", step and (step["when"].lower() in txt.lower()), (step, txt))
    check("the message its button opens", tpl["title"] in txt and tpl["message"] in txt, (tpl, txt))
    check("…nothing invented: no discount, no day", "%" not in txt and "lundi" not in txt, txt)
    check("…and its button", r["actions"] and r["actions"][0].get("template") == "relance_inactifs", r["actions"])
    check("written from the page: no call to the IA", not seen and r["source"] == "facts", (len(seen), r["source"]))
    check("read as an owner reads: one sentence, then lines", txt.count("\n- ") >= 4 and txt.split("\n")[0].endswith((".", ":")), txt)
    for q in ("Relancer 285 clients inactifs", "relance mes inactifs", "Réactiver les clients inactifs", "Re-engage 285 inactive customers", "Relancez vos clients inactifs !"):
        r = ask(q, say("x"))
        check(f"« {q} »: the same answer", "35 jours" in r["reply"] and f"{card['audience']} clients" in r["reply"] and not seen, r["reply"])
    r = ask("Relancer mes clients inactifs", t="u")
    check("another shop: its own rule", "30 jours" in r["reply"] and "35" not in r["reply"], r["reply"])
    once = next((x for x in pg["recommendations"]["all"] if x["key"] == "seconde_visite"), None)
    if once:
        r = ask("Faire revenir les nouveaux clients", say("x"))
        check("« nouveaux clients » too", f"{once['audience']} " in r["reply"] and all(m["label"] in r["reply"] for m in once["metrics"]) and not seen, r["reply"])
    before = db.copilot_plans.count_documents({})
    db.copilot_plans.delete_many({"tenant_id": "u"})
    r = ask("Relancer mes clients inactifs", t="u", record=False)
    check("no plan yet: still a day, and nothing is written", "Quand" in r["reply"] and not db.copilot_plans.find_one({"tenant_id": "u"}), r["reply"])
    old = (now - dt.timedelta(days=2)).date().isoformat()
    db.copilot_plans.update_one({"tenant_id": "t"}, {"$set": {"start": old}})
    r = ask("Relancer mes clients inactifs")
    check("a day gone by is today, not a past date", "aujourd'hui" in r["reply"].lower(), r["reply"])

    print("\nLe même message que le bouton, toujours")
    from features import copilot_memory as CM
    CM.add("u", "o@u.fr", "Je ne fais jamais de promo", "chat")
    r = ask("Relancer mes clients inactifs", t="u")
    want = I.template_body("relance_inactifs", None, None, None, T("u"), scope=S.resolve(T("u"), None))
    check("« jamais de promo »: the chat shows the button's words", want["message"] in r["reply"] and want["title"] in r["reply"], (want, r["reply"]))
    sh = I.Shop("u", C._now(), S.resolve(T("u"), None))
    sh.viewer = "o@u.fr"
    diff = [k for k in I._templates(sh.food, sh.play) if (w := I.words_of(sh, {"template": k})) and (b := I.template_body(k, None, None, None, T("u"), scope=sh.scope))
            and (w["title"], w["message"]) != (b["title"], b["message"])]
    check("…for every message of the page", diff == [], diff)
    said = [k for k in I._templates(sh.food, sh.play) if (I.words_of(sh, {"template": k}) or {}).get("title") == "👋 On vous attend"]
    check("…and some were really rewritten", said, said)
    for coll in db.list_collection_names():
        if "memor" in coll:
            db[coll].delete_many({"tenant_id": "u"})
    db.campaigns.insert_one({"id": "used", "tenant_id": "u", "template": "relance_inactifs", "status": "sent", "sent_at": now - dt.timedelta(days=3)})
    r = ask("Relancer mes clients inactifs", t="u")
    sent = (now - dt.timedelta(days=3)).astimezone(C.PARIS).strftime("%d/%m")
    check("sent three days ago: said, not « aujourd'hui »", f"déjà envoyée le {sent}" in r["reply"] and "aujourd'hui" not in r["reply"], r["reply"])
    db.campaigns.update_one({"id": "used"}, {"$set": {"status": "scheduled", "sent_at": None, "scheduled_for": now + dt.timedelta(days=2)}})
    r = ask("Relancer mes clients inactifs", t="u")
    check("scheduled: said too", "déjà programmée le" in r["reply"], r["reply"])
    db.campaigns.delete_many({"tenant_id": "u"})

    print("\nUne demande à elle : l'IA, avec la même fiche")
    for q in ("Relance mes inactifs avec -20 % mardi", "Pourquoi relancer mes inactifs ?", "Relance mes inactifs et propose une idée pour samedi",
              "Comment relancer mes clients inactifs sans faire de remise ?"):
        r = ask(q, say("Voici mon idée."))
        check(f"« {q} » goes to the IA", len(seen) == 1 and r["reply"] == "Voici mon idée.", (len(seen), r["reply"]))
        check("…with the card's sheet", '"quand"' in seen[0] and tpl["message"] in seen[0] and "35 jours" in seen[0], seen[0][-800:])
    r = ask("Mes 3 priorités ?", say(f"Vous avez {card['audience']} clients inactifs, sans visite depuis plus de 30 jours."))
    check("a wrong number of days for that same group is put right", "plus de 35 jours" in r["reply"] and "30" not in r["reply"], r["reply"])
    r = ask("Les clients sans visite depuis 60 jours ?", say(f"{card['audience']} clients inactifs depuis plus de 60 jours."))
    check("…not when the owner asked for that number", "60 jours" in r["reply"], r["reply"])
    check("the model is told to keep the sheet", "même idée" in C._SYSTEM and "quand" in C._SYSTEM)

    print("\nRéécrite, la réponse garde les règles")
    ask("Que faire cette semaine ?", say("À la caisse, proposez une barbe."), say("Écrivez « Samedi, -50 % sur tout ! » à vos clients."))
    r = ask("Une idée pour écrire à mes clients ?", say("À la caisse, proposez une barbe."), say("Écrivez « Samedi seulement, venez profiter de -50 % sur toutes nos coupes ! » à vos clients."))
    check("the second answer cannot invent an offer either", "-50" not in r["reply"], r["reply"])

    print("\nQui peut la lire")
    real_pages = C._open_pages
    C._open_pages = lambda *a, **k: real_pages(*a, **k) - {"insights"}
    r = ask("Relancer mes clients inactifs", say("ok"))
    check("without the Insights page: no sheet, no idea", "Impact" not in r["reply"] and tpl["message"] not in (seen[0] if seen else ""), r["reply"])
    C._open_pages = real_pages

    db.users.insert_one({"email": "m@t.fr", "role": "manager", "tenant_id": "t", "active": True,
                         "branch_ids": [x["id"] for x in __import__("features.team_access", fromlist=["x"]).stores("t")]})
    mgr = TokenData(user_id="m", email="m@t.fr", tenant_id="t", role="manager")
    C._open_pages = lambda *a, **k: {"insights", "customers", "analytics", "campaigns", "segmentation"}
    script[:], seen[:] = [say("x")], []
    r = C.answer(mgr, None, "Relancer mes clients inactifs")
    check("a manager gets the idea, never the owner's plan", "35 jours" in r["reply"] and "plan d'action" not in r["reply"], r["reply"])
    C._open_pages = real_pages
    calls, real_build = [], C._build_plan
    C._build_plan = lambda *a, **k: calls.append(1) or real_build(*a, **k)
    ask("Quel est mon chiffre d'affaires ?", say("ok"))
    C._build_plan = real_build
    check("a question on something else never builds the plan", not calls, calls)

    print("\nPar l'API")
    H = lambda t: {"Authorization": "Bearer " + auth.create_access_token({"sub": f"o@{t}.fr", "role": "business_owner", "tenant_id": t})}   # noqa: E731

    def http(m, u, t="t", **kw):
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://t") as ac:
                return await ac.request(m, u, headers=H(t), **kw)
        return asyncio.run(go())
    page = http("GET", "/api/owner/copilot/page").json()
    chat = http("POST", "/api/owner/copilot/chat", json={"message": "Relancer mes clients inactifs"}).json()
    c = next(x for x in page["recommendations"]["all"] if x["key"] == "relance_inactifs")
    days_of = lambda s: re.findall(r"plus de (\d+) jours", s)                                              # noqa: E731
    check("page and chat say the same days", days_of(c["body"]) == days_of(chat["reply"])[:1] == ["35"], (c["body"], chat["reply"]))
    tb = http("GET", "/api/owner/insights/template/relance_inactifs")
    check("…and the composer opens on the message shown", tb.status_code != 200 or tb.json()["message"] in chat["reply"], tb.text[:200])

    llm.complete, R.active_days, R.load = real, real_days, real_load
    print(f"\n{passed} passed, {failed} failed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
