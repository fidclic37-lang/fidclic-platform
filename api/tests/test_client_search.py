"""
Clients › la recherche (user, 2026-12-10): « apple wallet, google wallet, samsung
wallet, basically koi bhi term jo customer ki details mein hai » — whatever a
client's row or profile says can be typed in the search bar.

Run: cd api && python3 tests/test_client_search.py
"""
import asyncio
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-client-search")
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
    import auth
    import httpx
    from features import client_search as CS
    from features import clients_page as CP
    from services import customer_fields as CF
    from features import copilot_tools as CT
    from features import store_scope as S
    from types import SimpleNamespace

    db = server.db
    UTC = dt.timezone.utc
    now = dt.datetime.now(UTC)
    ago = lambda n: now - dt.timedelta(days=n)
    for t, plan in (("t", "vip"), ("t2", "vip"), ("t3", "starter")):
        db.tenants.insert_one({"id": t, "slug": t, "name": f"Salon {t}", "plan": plan, "subscription_status": "active",
                               "is_active": True,
                               "branches": ([{"id": "b1", "name": "Salon Liberté", "status": "active"},
                                             {"id": "b2", "name": "Salon Gare", "status": "active"}] if t == "t" else [])})
    H = {}
    for uid, t, role, extra in (("o1", "t", "business_owner", {}), ("o2", "t2", "business_owner", {}),
                                ("o3", "t3", "business_owner", {}), ("s1", "t", "staff", {}),
                                ("m1", "t", "manager", {"branch_ids": ["b1"], "branch_id": "b1"})):
        db.users.insert_one({"id": uid, "tenant_id": t, "email": f"{uid}@x.fr", "name": uid, "role": role, **extra})
        H[uid] = {"Authorization": "Bearer " + auth.create_access_token({"sub": f"{uid}@x.fr", "role": role, "tenant_id": t})}

    bd = (now - dt.timedelta(days=100)).date()
    bd = bd.replace(year=1998, day=min(bd.day, 28))

    def cust(cid, name, t="t", **k):
        db.customers.insert_one({"id": cid, "tenant_id": t, "name": name, "email": f"{cid}@mail.fr", "phone": "",
                                 "barcode_id": f"FT-{cid.upper()}", "tier": "bronze", "visits": 1, "points": 0,
                                 "total_amount_paid": 10.0, "created_at": ago(200), "last_visit_date": ago(5),
                                 "branch_id": "b1", **k})
    cust("ap1", "Zoé Aubry", visits=12, total_amount_paid=245.5, postal_code="37000", city="Tours", acquisition_source="qr_store",
         birthday=bd.strftime("%m-%d"), birth_date=bd.isoformat(), phone="+33612345678")
    cust("ap2", "Marc Leroy", acquisition_source="website", tier="gold", points=120)
    cust("go1", "Marie Dupont", google_added_at=ago(10), acquisition_source="google", postal_code="75011", city="Paris")
    cust("go2", "Nadia Kaci", google_added_at=ago(10), acquisition_source="instagram", paused_at=ago(1))
    cust("sa1", "Rose Gold", samsung_added_at=ago(10), acquisition_source="referral")
    cust("rem", "Paul Petit", wallet_removed_at=ago(3), acquisition_source="import")
    cust("dl1", "Léa Roux", apple_downloaded_at=ago(30), acquisition_source="agent:abc123", visits=0, last_visit_date=None)
    cust("nev", "Hugo Vidal", visits=0, total_amount_paid=0, last_visit_date=None)
    cust("old", "Inès Morel", visits=8, last_visit_date=ago(150), branch_id="b2",
         brain={"visits_n": 8, "n_gaps": 7, "gap_days": 20, "last": ago(150), "top_items": [{"name": "Coupe + Barbe", "visits": 5, "share": .6}], "items_all": ["Coupe + Barbe", "Soin visage"],
                "weekday": {"key": 5, "label": "samedi", "share": .9}})
    cust("new", "Tom Bernard", created_at=ago(2), last_visit_date=ago(1), visits=1)
    cust("fid", "Karim Sy", created_at=ago(40), last_visit_date=ago(2), visits=10)
    cust("gone", "Apple Supprimé", deleted_at=ago(1))
    cust("x2", "Autre Commerce", t="t2")
    cust("x3", "Petit Plan", t="t3", tier="vip")
    for s in ("FT-AP1", "FT-AP2", "FT-X2", "FT-GONE"):
        db.pass_registrations.insert_one({"serial": s, "device_id": "d" + s, "push_token": "p"})
    for s in ("FT-GO1", "FT-GO2"):
        db.google_wallet_objects.insert_one({"serial": s, "created_at": ago(10)})
    try:
        db.signup_agents.insert_one({"id": "abc123", "tenant_id": "t", "name": "Sabrina", "active": True, "store_id": "b1"})
    except Exception:
        pass

    transport = httpx.ASGITransport(app=server.app)

    def get(path, who="o1", **params):
        async def go():
            async with httpx.AsyncClient(transport=transport, base_url="http://x") as c:
                return await c.get(path, params=params, headers=H.get(who, {}))
        return asyncio.run(go())

    def found(q, who="o1", **more):
        r = get("/api/owner/clients/list", who, search=q, per_page=100, **more)
        return sorted(c["id"] for c in r.json()["rows"]) if r.status_code == 200 else r.status_code

    def is_(q, *ids, who="o1", **more):
        got = found(q, who, **more)
        check(f"« {q} » → {', '.join(ids) or 'personne'}", got == sorted(ids), got)

    print("\nLe Wallet")
    for q in ("Apple Wallet", "apple wallet", "APPLE  WALLET ", "iPhone", "wallet apple"):
        is_(q, "ap1", "ap2")
    is_("Google Wallet", "go1", "go2")
    is_("Android", "go1", "go2")
    is_("Samsung Wallet", "sa1")
    is_("samsung", "sa1")
    is_("Wallet", "ap1", "ap2", "go1", "go2", "sa1")
    is_("sans wallet", "rem", "dl1", "nev", "old", "new", "fid")
    is_("jamais ajoutée", "nev", "old", "new", "fid")
    is_("never added", "nev", "old", "new", "fid")
    is_("jamais installée", "dl1")
    is_("Retirée d'Apple Wallet", "rem")
    is_("retirée du wallet", "rem")
    check("the same figures as FidClic IA's Wallet answer", (lambda w: (w["apple_wallet"], w["google_wallet"], w["samsung_wallet"], w["jamais_ajoutee"]))(
        CT.run(SimpleNamespace(tenant_id="t", role="business_owner", email="o1@x.fr", user_id="o1"), None,
               S.resolve(SimpleNamespace(tenant_id="t", role="business_owner", email="o1@x.fr", user_id="o1"), None),
               "cartes_wallet", {}, now)["data"]["cartes"])
        == (len(found("apple wallet")), len(found("google wallet")), len(found("samsung wallet")), len(found("jamais ajoutée"))))

    print("\nLa source")
    is_("Site web", "ap2")
    is_("website", "ap2")
    is_("via Instagram", "go2")
    is_("QR code en magasin", "ap1")
    is_("Parrainage", "sa1")
    is_("referral", "sa1")
    is_("import", "rem")
    is_("Google", "go1", "go2")                    # the Wallet and the source: both say Google
    is_("Non renseigné", "nev", "new", "old", "fid")

    print("\nLa personne, comme avant")
    is_("marie", "go1")
    is_("zoe", "ap1")
    is_("ZOÉ", "ap1")
    is_("dupont marie", "go1")
    is_("go2@mail.fr", "go2")
    is_("FT-AP1", "ap1")
    is_("06 12 34 56 78", "ap1")
    is_("0612345678", "ap1")
    is_("+33 6 12 34", "ap1")
    is_("Tours", "ap1")
    is_("37000", "ap1")
    is_("rose gold", "sa1")                         # a name made of two known words
    is_("zzzz")
    is_("Apple Supprimé")                           # deleted: in no list

    print("\nCe que dit la ligne ou le profil")
    is_("gold", "ap2", "sa1")                       # the level, and a person named Gold
    is_("en pause", "go2")
    is_("Nouveaux clients", "new")
    nv = next((x for x in get("/api/owner/clients/overview").json()["statuses"] if x["label"] == "Nouveau client"), None)
    check("« Nouveau client » = the statut of that name", nv and found("Nouveau client") == found("", status=nv["key"]), found("Nouveau client"))
    check("« inactif » = the segment « Clients inactifs »", set(found("", segment="inactive")) <= set(found("inactif")) and "old" in found("inactif"), (found("inactif"), found("", segment="inactive")))
    check("« fidèles » = the segment « Clients fidèles »", set(found("", segment="loyal")) <= set(found("fidèles")) and found("", segment="loyal"), (found("fidèles"), found("", segment="loyal")))
    check("« loyal customers » too", set(found("", segment="loyal")) <= set(found("loyal customers")))
    st = get("/api/owner/clients/overview").json()["statuses"]
    for s in st:
        ids = found("", status=s["key"])
        if ids:
            check(f"statut « {s['label']} »", set(ids) <= set(found(s["label"])), (ids, found(s["label"])))
    is_("12 visites", "ap1")
    is_("0 visite", "dl1", "nev")
    is_("245 €", "ap1")
    is_("245,50 €", "ap1")
    is_("120 points", "ap2")
    today = now.astimezone(CF.PARIS).date()
    is_(f"{today.year - 1998 - ((today.month, today.day) < (bd.month, bd.day))} ans", "ap1")
    month = CS._FR_SHOWN[bd.month - 1]
    is_(f"{bd.day} {month}", "ap1")
    is_(f"{bd.day:02d}/{bd.month:02d}", "ap1")
    is_(f"{bd.day:02d}/{bd.month:02d}/1998", "ap1")
    is_(month, "ap1")
    is_(f"anniversaire {month}" if bd.month == today.month else month.upper(), "ap1")
    last = ago(150).astimezone(CF.PARIS)
    is_(last.strftime("%d/%m/%Y"), "old")           # the last visit, as the column says it
    is_("Coupe + Barbe", "old")
    is_("barbe", "old")                             # a word of a product, when nobody has that name
    is_("samedi", "old")
    is_("Salon Gare", "old")

    print("\nPlusieurs mots à la fois")
    is_("apple wallet tours", "ap1")
    is_("google wallet marie", "go1")
    is_("apple wallet site web", "ap2")
    is_("apple wallet zzzz")
    is_("clients avec apple wallet", "ap1", "ap2")
    is_("apple wal", "ap1", "ap2")                  # while it is being typed
    is_("samsu", "sa1")

    print("\nAvec les autres filtres, et partout pareil")
    is_("apple wallet", "ap2", source="website")
    for q in ("apple wallet", "site web", "barbe", "marie"):
        a, b = found(q), sorted(get("/api/owner/clients/ids", search=q).json()["ids"])
        csv = get("/api/owner/clients/export", search=q).text
        names = [db.customers.find_one({"id": i})["name"] for i in a]
        check(f"« {q} »: « Contacter (N) » and Excel take the same clients", a == b and all(n in csv for n in names) and csv.strip().count("\n") == len(a), (a, b, csv[:200]))
    people = list(db.customers.find({"tenant_id": "t", "deleted_at": None}, {"_id": 0}))
    check("a saved segment « apple wallet » keeps the same clients",
          sorted(c["id"] for c in CP.filter_people("t", {"search": "apple wallet"}, people, now)) == ["ap1", "ap2"])
    r = get("/api/owner/clients/list", search="apple wallet").json()
    check("the page says how the words were read", any("Apple Wallet" in x for x in r.get("search_read") or []), r.get("search_read"))
    check("…nothing to say for a name", not get("/api/owner/clients/list", search="marie").json().get("search_read"))
    check("…nor without a search", not get("/api/owner/clients/list").json().get("search_read"))

    print("\nLes droits et les mots bizarres")
    check("another shop: its own clients only", found("apple wallet", "o2") == ["x2"], found("apple wallet", "o2"))
    check("staff and no login refused", get("/api/owner/clients/list", "s1", search="apple").status_code == 403
          and get("/api/owner/clients/list", "nobody", search="apple").status_code in (401, 403))
    check("a manager of Liberté never sees Gare's clients", "old" not in found("jamais ajoutée", "m1"), found("jamais ajoutée", "m1"))
    check("the simple plan: the Wallet is open", found("jamais ajoutée", "o3") == ["x3"], found("jamais ajoutée", "o3"))
    check("…« CRM avancé » words are not a way round the plan", found("palier vip", "o3") == [] and found("gros paniers", "o3") == [], (found("palier vip", "o3"), found("gros paniers", "o3")))
    for q in (".*", "(", "[", "\\", "$where", "{'$ne':1}", "<script>", "%", "€", "@", "-", "a" * 5000, "99999999999 visites", "32/13", "00/00/0000", "29/02", "nan €", "٣ visites", "💈"):
        r = get("/api/owner/clients/list", search=q)
        check(f"« {q[:14]} » never crashes", r.status_code == 200, (r.status_code, r.text[:100]))
    check("an empty search: everybody", len(found("")) == 11 and len(found("   ")) == 11, (len(found("")), len(found("   "))))

    print(f"\n{passed} passed, {failed} failed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
