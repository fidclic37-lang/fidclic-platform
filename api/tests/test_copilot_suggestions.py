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
    j, f = ask("Relancer mes clients inactifs")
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


main()
print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
