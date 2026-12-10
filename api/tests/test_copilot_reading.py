"""
FidClic IA: answers an owner can read (user, 2026-12-10, on Royal Trim): « The
remaining customers have their cards in Apple Wallet: Google Wallet: 163 » —
bizarre, and not structured. Locally the model is played here (no real call).

Run: cd api && python3 tests/test_copilot_reading.py
"""
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-copilot-reading")
os.environ.setdefault("DISABLE_SEED", "1")

passed = failed = 0


def check(label, cond, detail=None):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or detail is None else f"  → {str(detail)[:300]}"))


def main():
    import server
    from features import calculs as CX
    from features import copilot as C
    from features import copilot_tools as CT
    from features import store_scope as S
    from models import TokenData
    from services import llm

    db = server.db
    now = dt.datetime.now(dt.timezone.utc)
    db.tenants.insert_one({"id": "t", "slug": "t", "name": "Salon", "plan": "vip", "subscription_status": "active", "is_active": True})
    db.users.insert_one({"email": "o@x.fr", "role": "business_owner", "tenant_id": "t"})
    T = TokenData(user_id="o", email="o@x.fr", tenant_id="t", role="business_owner")
    for i, k in enumerate(({"wallet_removed_at": now}, {}, {"google_added_at": now}, {"apple_downloaded_at": now - dt.timedelta(days=9)})):
        db.customers.insert_one({"id": f"c{i}", "tenant_id": "t", "name": f"Client {i}", "barcode_id": f"FT-{i}", "visits": 1,
                                 "total_amount_paid": 10.0, "created_at": now - dt.timedelta(days=30), "last_visit_date": now, **k})
    db.google_wallet_objects.insert_one({"serial": "FT-2", "created_at": now})
    run = lambda n, a=None: CT.run(T, None, S.resolve(T, None), n, a or {}, now)                # noqa: E731

    print("\nOù sont les cartes")
    d = run("cartes_wallet")["data"]
    names = d.get("a_ecrire") or []
    check("every place has its whole name, once", len(names) == 6 and len({x["ou"] for x in names}) == 6, names)
    check("…« Wallet » is never alone: Apple, Google or Samsung is said", all(
        any(b in x["ou"] for b in ("Apple Wallet", "Google Wallet", "Samsung Wallet")) for x in names if "Wallet" in x["ou"]), names)
    check("…with the same figures", sorted(x["clients"] for x in names) == sorted(d["cartes"].values()), d)
    check("…that add up to every client", sum(x["clients"] for x in names) == d["total_clients"] == 4, d)
    check("…and it is told not to say the others « have it in the Wallet »", "autres clients" in d["lecture"], d["lecture"])

    print("\nCe que le modèle doit suivre")
    check("one figure a line, under a first sentence", "Mise en forme" in C._SYSTEM and "- " in C._SYSTEM, C._SYSTEM[-600:])
    check("the division only when it is asked", "division" in C._SYSTEM)

    print("\n« Site web » expliqué")
    figs = CX.load()
    e = figs.get("source_site_web") or {}
    text = f"{e.get('what')} {e.get('how')}"
    check("an entry says what a « site web » client is", "Site web" in text and "Lien d'inscription" in text and "connu" in text, text)
    names_ = [r["cle"] for r in CX.explain("ça veut dire quoi les clients site web ?", CX.Ctx(T, None, S.resolve(T, None), now))]
    check("…asked in French, it is the one read", names_[:1] == ["source_site_web"], names_)
    names_ = [r["cle"] for r in CX.explain("what does website customers mean", CX.Ctx(T, None, S.resolve(T, None), now))]
    check("…and in English", names_[:1] == ["source_site_web"], names_)
    db.customers.update_one({"id": "c1"}, {"$set": {"acquisition_source": "website"}})
    lines = CX.lines("source_site_web", CX.Ctx(T, None, S.resolve(T, None), now))
    check("…with the shop's own figure", any("1" in x and "4" in x for x in lines), lines)

    print("\nLe bouton sous la réponse")
    C._llm_ready = lambda: True
    script = []
    llm.complete = lambda *a, **k: script.pop(0) if script else json.dumps({"reponse": "fin"})

    def ask(q, *steps):
        script[:] = list(steps)
        return C.answer(T, None, q)
    r = ask("Mes campagnes du mois dernier ?", json.dumps({"outils": [{"nom": "campagnes", "args": {"periode": "le mois dernier"}}]}),
            json.dumps({"reponse": "Aucune campagne le mois dernier."}))
    check("a question about the campaigns opens the campaigns, not the analyses",
          r["actions"] and not any("analytics" in (a.get("to") or "") for a in r["actions"])
          and any("campaigns" in (a.get("to") or "") for a in r["actions"]), (r["actions"], r["sources"]))
    r = ask("Mes chiffres du mois dernier ?", json.dumps({"reponse": "12 visites."}))
    check("a question of figures still opens the analyses", any("analytics" in (a.get("to") or "") for a in r["actions"]), r["actions"])
    r = ask("c'est quoi le panier moyen et la fréquentation ?", json.dumps({"outils": [{"nom": "calcul", "args": {"statistique": "panier moyen"}},
            {"nom": "calcul", "args": {"statistique": "frequentation"}}]}), json.dumps({"reponse": "Le panier moyen est …"}))
    labels = [x["label"] for x in r["sources"]]
    check("« J'ai consulté »: each thing once", len(labels) == len(set(labels)), labels)
    r = ask("Combien ont la carte dans Apple Wallet ?", json.dumps({"outils": [{"nom": "cartes_wallet", "args": {}}]}),
            json.dumps({"reponse": "**1 client** sur 4.\n\n- Google Wallet (Android) : 1\n- Carte jamais ajoutée : 1"}))
    check("the lines of an answer reach the page as lines", r["reply"].count("\n- ") == 2, r["reply"])

    print(f"\n{passed} passed, {failed} failed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
