"""
The Copilote answers the question, and only it (user, 2026-12-09: « the last 7
days » got « relancez vos 284 clients inactifs, +47 visites » — the idea
already on the page, unrelated to what was asked). A question about figures
gets figures; a request for ideas gets one built for that question, never the
ideas the page already shows.

Run: cd api && /usr/local/bin/python3 tests/test_copilot_suggestions.py
"""
import asyncio
import contextlib
import io
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-suggestions")
os.environ.setdefault("DISABLE_SEED", "1")
for _k in ("ANTHROPIC_API_KEY", "LLM_PROVIDER", "LLM_MODEL", "GROQ_API_KEY", "NVIDIA_API_KEY"):
    os.environ.pop(_k, None)
passed = failed = 0


def check(label, cond, show=None):
    global passed, failed
    cond = bool(cond)
    if not cond and show is not None:
        print("    →", str(show)[:700])
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        import server
    import httpx
    from features import copilot as K, copilot_tools as CT, golden_set as GS
    from services import llm

    db = server.db
    GS.seed(db)
    K._now = lambda: GS.DEMO_NOW
    CT.NOW = lambda: GS.DEMO_NOW
    db.platform_settings.update_one({"key": "ai_meter"}, {"$set": {"user_per_min": 100000, "shop_day_share": 1.0}}, upsert=True)
    OWNER = GS.headers("owner")
    seen = {}

    def ask(message, reply="Voici.", headers=OWNER, up=True):
        def model(system, user):
            seen["system"], seen["user"] = system, user
            return json.dumps({"reponse": reply})
        db.copilot_chats.delete_many({})
        llm._force_complete = model if up else None

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test", timeout=60) as ac:
                return await ac.post("/api/owner/copilot/chat", headers=headers, json={"message": message})
        r = asyncio.new_event_loop().run_until_complete(run())
        llm._force_complete = None
        assert r.status_code == 200, r.text
        j = r.json()
        m = re.search(r"Données du commerce \(JSON\) :\n(\{.*\})(?: Pour ce qui[^\n]*)?\n\nQuestion", seen.get("user", ""), re.S)
        return j, (json.loads(m.group(1)) if m and up else {})

    print("Une question, ou une demande d'idée ?")
    for q in ("Les 7 derniers jours", "The last 7 days", "And this month?", "Combien de visites samedi ?", "Mes ventes d'hier ?",
              "how did u count 28 visits as average of weekends", "Analyse mes derniers résultats", "À propos de mes chiffres de mardi",
              "Comment a marché ma dernière campagne ?", "Quel est mon panier moyen ?", "impact fidclic ce mois", "Qui est mon meilleur client ?",
              "Combien d'anniversaires cette semaine ?", "", "?", "10 360"):
        check(f"figures: « {q} »", not K.wants_idea(q))
    for q in ("Augmenter mes ventes ce week-end", "Increase my sales this weekend", "Relancer mes clients inactifs", "Re-engage my inactive clients",
              "Que faire pour remplir mes mardis ?", "Donne-moi une idée pour Noël", "Que me conseilles-tu ?", "Comment fidéliser mes nouveaux clients ?",
              "Faire revenir mes nouveaux clients", "Bringing back new customers", "Proposer une offre anniversaire", "Offer a birthday deal",
              "suggest something for tuesdays", "what should i do this week", "How can I sell more colour services?", "Prépare une campagne pour Noël"):
        check(f"an idea: « {q} »", K.wants_idea(q))

    print("\nUne question de chiffres : les chiffres, rien d'autre")
    j, f = ask("The last 7 days")
    titles = [r["title"] for r in K._library(K._engine().Shop(GS.SALON, GS.DEMO_NOW, None))]
    check("the demo shop has ideas (else this file proves nothing)", len(titles) >= 3, titles)
    check("the page's ideas are not in what the model reads", "recommandations" not in f and not [t for t in titles if t in seen["user"]],
          [t for t in titles if t in seen["user"]])
    check("the figures of the period are", (f.get("periode_demandee") or {}).get("visites") is not None)
    check("the model is told: answer the question and only it", "à elle seule" in seen["system"])
    j, f = ask("Combien de visites samedi dernier ?")
    check("« samedi » in a question: no « Créer l'offre » button", not [a for a in j["actions"] if a.get("kind") == "template"], j["actions"])
    said = ("Les 7 derniers jours : 171 visites. Pour les fêtes, relancez vos 284 clients inactifs. "
            "Gain estimé : environ +47 visites, sans garantie. Bonne soirée !")
    j, _ = ask("Les 7 derniers jours", reply=said)
    check("an estimated gain nobody asked for is taken off", "+47" not in j["reply"] and "171 visites" in j["reply"] and "Bonne soirée" in j["reply"], j["reply"])
    j, _ = ask("Les 7 derniers jours", reply="Gain estimé : +47 visites.")
    check("…never down to an empty answer", j["reply"].strip())
    j, _ = ask("Pourquoi le gain estimé de la relance est de 47 visites ?", reply="Le gain estimé est de +47 visites parce que…")
    check("…kept when the question is about it", "+47" in j["reply"], j["reply"])

    print("\nUne demande d'idée : pour cette question")
    j, f = ask("Que faire pour remplir mes mardis ?")
    check("no idea of the page is given as the answer", "recommandations" not in f, f.get("recommandations"))
    shown = f.get("idees_deja_affichees") or []
    check("the model knows which ones are already on the page", shown and set(shown) <= set(titles), shown)
    check("…and is told not to repeat them, to build one for the question", "idees_deja_affichees" in seen["system"] and "SA question" in seen["system"])
    j, f = ask("Comment relancer mes clients inactifs ?")
    check("asked by its name, the idea of the page is there", [r["cle"] for r in f.get("recommandations") or []] == ["relance_inactifs"], f.get("recommandations"))
    check("…with its button", [a.get("key") for a in j["actions"]] == ["relance_inactifs"], j["actions"])
    check("…and is not among the ones to avoid", not [t for t in f.get("idees_deja_affichees") or [] if "inactif" in t], f.get("idees_deja_affichees"))
    j, f = ask("Comment faire revenir mes inactifs et que proposer pour les anniversaires ?")
    check("two topics: both", {r["cle"] for r in f.get("recommandations") or []} == {"relance_inactifs", "anniversaires"}, f.get("recommandations"))

    print("\nSans le modèle")
    j, _ = ask("Quels sont mes horaires de pointe ?", up=False)
    check("a question it cannot answer: no unrelated idea", "priorité" not in j["reply"] and "relancer" not in j["reply"].lower(), j["reply"])
    check("…said plainly", "Réessayez" in j["reply"] or "reposez" in j["reply"].lower(), j["reply"])
    j, _ = ask("Que me conseilles-tu ?", up=False)
    check("an idea asked: the first one of the page", "priorité" in j["reply"], j["reply"])
    j, _ = ask("Les 7 derniers jours", up=False)
    check("a period: its figures", "visite" in j["reply"] and "relancer" not in j["reply"].lower(), j["reply"])

    print("\nLes droits")
    j, f = ask("Que me conseilles-tu ?", headers=GS.headers("sans_ca"))
    check("an account without Insights: no idea, not even its title", "recommandations" not in f and "idees_deja_affichees" not in f, f)

    # ------------------------------------------------------------------ (user, 2026-12-09)
    print("\n« Compare mes 3 établissements »")
    UTC = K.timezone.utc
    at = lambda y, m, d, h=11: K.datetime(y, m, d, h, tzinfo=K.PARIS).astimezone(UTC)          # noqa: E731
    now = at(2026, 12, 9, 16)
    K._now = CT.NOW = lambda: now
    db.tenants.insert_one({"id": "rt", "slug": "rt", "name": "Royal", "sector": "salon", "plan": "vip", "is_active": True,
                           "subscription_status": "active", "created_at": K.datetime(2026, 10, 11, 21, 37),      # 23 h 37 in Paris, naive UTC
                           "branches": [{"id": "main", "name": "Liberté"}, {"id": "pal", "name": "Palissy"}, {"id": "plm", "name": "Monstre"},
                                        {"id": "old", "name": "Fermé", "status": "closed"}]})
    db.tenants.insert_one({"id": "zz", "name": "Autre", "plan": "vip", "branches": [{"id": "z1", "name": "Zed"}], "is_active": True})
    from features import role_perms as RP
    view = lambda **k: {p: k.get(p, "view") for p in RP.PAGE_KEYS}                              # noqa: E731
    db.users.insert_many([
        {"email": "o@rt", "role": "business_owner", "tenant_id": "rt", "active": True},
        {"email": "m@rt", "role": "manager", "tenant_id": "rt", "active": True, "branch_ids": ["main", "pal"],
         "perms": {"main": view(ai="edit"), "pal": view(ai="edit", analytics="none")}}])
    n = 0
    for sid, k, amt in (("main", 4, 20.0), ("pal", 2, 10.0), ("plm", 3, 30.0)):
        for i in range(k):
            n += 1
            db.visits.insert_one({"id": f"v{n}", "tenant_id": "rt", "customer_id": f"c{n}", "branch_id": sid, "amount_paid": amt,
                                  "visit_time": at(2026, 12, 1 + i)})
    db.visits.insert_one({"id": "vz", "tenant_id": "zz", "customer_id": "z", "branch_id": "z1", "amount_paid": 999.0, "visit_time": at(2026, 12, 2)})

    class Req:
        def __init__(self, store):
            self.headers, self.query_params = {"x-fidclic-store": store, S.HEADER: store}, {}
    from features import store_scope as S

    def tool(name, args, email="o@rt", role="business_owner", store="main"):
        token = type("TD", (), {"email": email, "role": role, "tenant_id": "rt", "view_by": None, "view_only": False})()
        req = Req(store)
        r = CT.run(token, req, S.resolve(token, req), name, args, now)
        return r.get("data") or r
    r = tool("etablissements", {"periode": "30 derniers jours"})
    check("the menu on Liberté: the three are compared", [(e["nom"], e["visites"], e["chiffre_affaires_eur"]) for e in r["etablissements"]]
          == [("Liberté", 4, 80.0), ("Palissy", 2, 20.0), ("Monstre", 3, 90.0)], r)
    check("…a closed one and another shop's are not", len(r["etablissements"]) == 3 and "Zed" not in str(r) and "Fermé" not in str(r), r)
    r = tool("etablissements", {"periode": "30 derniers jours"}, "m@rt", "manager")
    check("a manager of two, « Analyses » closed in one: the one he may read", [e["nom"] for e in r["etablissements"]] == ["Liberté"], r)
    check("…the closed one is said, the third never named", r.get("acces_ferme") == ["Palissy"] and "Monstre" not in str(r), r)
    check("the figures stay those of the menu's establishment", tool("chiffres", {"periode": "30 derniers jours"})["visites"] == 4)

    import auth
    OW = {"Authorization": "Bearer " + auth.create_access_token({"sub": "o@rt", "role": "business_owner", "tenant_id": "rt"}), S.HEADER: "main"}
    j, f = ask("Compare mes 3 établissements", headers=OW)
    check("the model knows the menu's one, and all three", f.get("etablissements") == {"choisi_dans_le_menu": "Liberté",
          "du_commerce": ["Liberté", "Palissy", "Monstre"]}, f.get("etablissements"))
    MG = {"Authorization": "Bearer " + auth.create_access_token({"sub": "m@rt", "role": "manager", "tenant_id": "rt"}), S.HEADER: "main"}
    j, f = ask("Compare mes 3 établissements", headers=MG)
    check("a manager of two reads two names", "Monstre" not in json.dumps(f, ensure_ascii=False), f.get("etablissements"))

    print("\n« Mes chiffres des 5 dernières années », deux mois après l'arrivée")
    check("the day the shop came, in Paris", K.joined_on("rt").isoformat() == "2026-10-11", K.joined_on("rt"))
    for q in ("Mes chiffres des 5 dernières années", "les 2 dernières années", "Mes chiffres des 12 derniers mois", "my figures for the last 5 years",
              "Mes chiffres depuis le début", "all time revenue", "mes chiffres sur 90 jours"):
        j, f = ask(q, headers=OW)
        p = f["periode_demandee"]
        check(f"« {q} »: since 11 octobre 2026, said so", (p.get("arrivee_fidclic") or {}).get("le") == "11 octobre 2026"
              and p["visites"] == 4 and p["du"].startswith("11/10/2026"), p)
        check("…no « 2 ans au plus », no comparison with before", "2 ans" not in p["libelle"] and "periode_precedente" not in p
              and p["evolution_visites_pct"] is None, p)
    check("the prompt says how to answer", "Vous êtes sur FidClic depuis le" in seen["system"])
    j, f = ask("Mes chiffres des 30 derniers jours", headers=OW)
    check("30 days fit: nothing changes", "arrivee_fidclic" not in f["periode_demandee"] and "periode_precedente" in f["periode_demandee"], f["periode_demandee"])
    j, f = ask("Quels sont mes meilleurs clients ?", headers=OW)
    check("no period asked: never said", "arrivee_fidclic" not in str(f))
    j, _ = ask("Mes chiffres des 5 dernières années", headers=OW, up=False)
    check("without the model too", j["reply"].startswith("Vous êtes sur FidClic depuis le 11 octobre 2026.") and "4 visites" in j["reply"], j["reply"])
    r = tool("chiffres", {"du": "2021-12-09", "au": "2026-12-09"})
    check("the tool, five years of dates: no refusal, its dates", (r.get("du"), r.get("au"), r.get("visites")) == ("2026-10-11", "2026-12-09", 4), r)
    check("…no period before", "periode_precedente" not in r and r["arrivee_fidclic"]["le"] == "11 octobre 2026", r)
    r = tool("chiffres", {"du": "2024-01-01", "au": "2024-12-31"})
    check("a year before it came: since that day until now", (r.get("du"), r.get("au"), r.get("visites")) == ("2026-10-11", "2026-12-09", 4), r)
    r = tool("chiffres", {"du": "2026-10-01", "au": "2026-10-31"})
    check("its first month: from the 11th to the 31st", (r.get("du"), r.get("au")) == ("2026-10-11", "2026-10-31") and "arrivee_fidclic" in r, r)
    r = tool("chiffres", {"periode": "ce mois", "comparer_annee": True})
    check("« l'an dernier » at that date: not on FidClic yet, said", "note" in r["annee_precedente"] and "11 octobre 2026" in r["annee_precedente"]["note"], r)
    for name in ("impact_fidclic", "affluence", "produits", "etablissements", "campagnes", "parrainage", "recompenses", "sources", "clients_top"):
        r = tool(name, {"periode": "5 dernières années"})
        check(f"« {name} » over 5 years: says since when", (r.get("arrivee_fidclic") or {}).get("le") == "11 octobre 2026", r)
    r = tool("chiffres", {"du": "2026-12-05", "au": "2026-12-01"})
    check("dates the wrong way round: still said", "avant" in str(r), r)
    db.visits.insert_one({"id": "vi", "tenant_id": "rt", "customer_id": "ci", "branch_id": "pal", "amount_paid": 1.0, "visit_time": at(2025, 3, 2)})
    check("a visit brought over from before: that day counts", K.joined_on("rt").isoformat() == "2025-03-02", K.joined_on("rt"))
    check("a shop with neither: nothing is said", K.joined_on("nobody") is None)


main()
print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
