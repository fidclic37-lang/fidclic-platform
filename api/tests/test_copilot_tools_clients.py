"""
Le Copilote sait d'où viennent les clients, qui sont les meilleurs, et où est
leur carte (real-data AI lab, 2026-12-07: F3 « D'où viennent mes
nouveaux clients ? » → « la source n'est pas enregistrée » although every
client has one; F5 « Mes 5 meilleurs clients » → an unordered 15-name segment,
and no Apple / Google split at all).

Three read-only tools, each counting the way the page the owner reads counts:
  • sources        — services/sources, the Clients page's « Sources »
  • clients_top    — the Clients page's sorts (all time) or its « Ventes du …
                     au … » figures read from the visits (a period)
  • cartes_wallet  — features/wallet_passes.link_state, the till's own answer

Run: cd api && /usr/local/bin/python3 tests/test_copilot_tools_clients.py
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
os.environ.setdefault("JWT_SECRET", "test-secret-copilot-tools-clients")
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
    from features import copilot_tools as CT
    from features import store_scope as S
    from features import wallet_passes as WP
    from services import llm

    db = server.db

    def http(method, url, headers=None, **kw):
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(go())

    now = dt.datetime(2026, 12, 7, 10, tzinfo=UTC)
    clock = {"t": now}

    def tick():
        clock["t"] += dt.timedelta(seconds=30)
        return clock["t"]
    K._now = tick
    CT.NOW = lambda: now

    def tok(email, role, tid):
        return {"Authorization": "Bearer " + auth.create_access_token({"sub": email, "role": role, "tenant_id": tid})}

    def T(email, role, tid):
        return type("TD", (), {"email": email, "role": role, "tenant_id": tid, "view_by": None, "view_only": False})()

    db.tenants.insert_many([
        {"id": "t", "slug": "t", "name": "Salon Test", "sector": "salon", "activity_key": "barbier", "plan": "vip",
         "is_active": True, "subscription_status": "active",
         "branches": [{"id": "b1", "name": "Centre"}, {"id": "b2", "name": "Gare"}]},
        {"id": "x", "slug": "x", "name": "Autre", "sector": "salon", "activity_key": "barbier", "plan": "vip", "is_active": True},
    ])
    db.users.insert_many([
        {"email": "o@t.fr", "role": "business_owner", "tenant_id": "t", "active": True},
        {"email": "m@t.fr", "role": "manager", "tenant_id": "t", "active": True},
    ])
    O = tok("o@t.fr", "business_owner", "t")
    d = lambda days: now - dt.timedelta(days=days)   # noqa: E731

    # visits / spend / points chosen so each ranking has a different order
    people = [
        {"id": "c1", "name": "Karim Benali", "phone": "0612345678", "email": "karim@mail.fr", "branch_id": "b1",
         "visits": 9, "total_amount_paid": 90.0, "points": 10, "created_at": d(200), "last_visit_date": d(3),
         "acquisition_source": "qr", "barcode_id": "FT-C1"},
        {"id": "c2", "name": "Sophie Martin", "phone": "0698765432", "branch_id": "b2",
         "visits": 4, "total_amount_paid": 300.0, "points": 5, "created_at": d(10), "last_visit_date": d(2),
         "barcode_id": "FT-C2", "google_added_at": d(9)},
        {"id": "c3", "name": "Paul Durand", "branch_id": "b1",
         "visits": 6, "total_amount_paid": 60.0, "points": 80, "created_at": d(20), "last_visit_date": d(1),
         "acquisition_source": "instagram", "barcode_id": "FT-C3", "samsung_added_at": d(19)},
        {"id": "c4", "name": "Léa Petit", "branch_id": "b1",
         "visits": 1, "total_amount_paid": 15.0, "points": 1, "created_at": d(5), "last_visit_date": d(5),
         "acquisition_source": "agent:abc123def", "barcode_id": "FT-C4", "apple_downloaded_at": d(5)},
        {"id": "c5", "name": "Nora Filleule", "branch_id": "b1",
         "visits": 2, "total_amount_paid": 30.0, "points": 2, "created_at": d(60), "last_visit_date": d(40),
         "acquisition_source": "referral", "barcode_id": "FT-C5", "apple_downloaded_at": d(59), "wallet_removed_at": d(50)},
        {"id": "c6", "name": "Supprimé Instagram", "branch_id": "b1", "deleted_at": d(1),
         "visits": 50, "total_amount_paid": 999.0, "points": 999, "created_at": d(4),
         "acquisition_source": "instagram", "barcode_id": "FT-C6"},
    ]
    for p in people:
        db.customers.insert_one({"tenant_id": "t", "deleted_at": None, **p})
    db.customers.insert_one({"id": "x1", "tenant_id": "x", "deleted_at": None, "name": "Karim Autre", "visits": 99,
                             "total_amount_paid": 9999.0, "created_at": d(3), "acquisition_source": "instagram",
                             "barcode_id": "FT-X1"})
    db.pass_registrations.insert_one({"serial": "FT-C1", "device_id": "dev1", "push_token": "tok", "tenant_id": "t"})
    db.pass_registrations.insert_one({"serial": "FT-X1", "device_id": "devx", "push_token": "tok", "tenant_id": "x"})
    # the last 30 days, from the visits: c3 2× 40 €, c2 1× 120 €, c1 1× 25 €
    vis = [("c3", "b1", 1, 40.0), ("c3", "b1", 8, 40.0), ("c2", "b2", 2, 120.0), ("c1", "b1", 3, 25.0),
           ("c1", "b1", 45, 25.0), ("c6", "b1", 2, 500.0)]
    for i, (cid, b, ago, amt) in enumerate(vis):
        db.visits.insert_one({"id": f"v{i}", "tenant_id": "t", "customer_id": cid, "branch_id": b,
                              "amount_paid": amt, "visit_time": d(ago)})
    db.visits.insert_one({"id": "vx", "tenant_id": "x", "customer_id": "x1", "amount_paid": 9999.0, "visit_time": d(2)})

    OT = T("o@t.fr", "business_owner", "t")
    whole = S.resolve(OT, None)
    gare = S.resolve(OT, None, requested="b2")
    run = lambda name, args, tk=OT, sc=None: CT.run(tk, None, sc or whole, name, args, now)   # noqa: E731
    before = {c: db[c].count_documents({}) for c in db.list_collection_names()}

    # ---------------------------------------------------------------- sources (F3)
    print("sources — d'où viennent les clients")
    r = run("sources", {})
    data = r.get("data") or {}
    by = {s["source"]: s["clients"] for s in data.get("sources", [])}
    check("all clients by source, named the platform's way", r["ok"] and by == {
        "QR code en magasin": 1, "Instagram": 1, "Parrainage": 1, "Employé": 1, "Non renseigné": 1}, r)
    check("…the total is the clients of the list (a deleted one is not counted)", data.get("total") == 5, data)
    check("…never another shop's clients", "Karim Autre" not in json.dumps(r, ensure_ascii=False) and by.get("Instagram") == 1)
    check("…each source has its share in %", {s["source"]: s.get("part_pct") for s in data.get("sources", [])}
          .get("QR code en magasin") == 20, data)
    check("…its link opens the Clients page", r.get("source", {}).get("to", "").startswith("/dashboard/customers"), r.get("source"))

    ov = http("GET", "/api/owner/clients/overview", O).json()
    page = {s["label"]: s["count"] for s in ov.get("sources", [])}
    check("the same counts as the Clients page's « Sources » (one count per thing)", page == by, (page, by))

    r = run("sources", {"periode": "30 derniers jours"})
    by30 = {s["source"]: s["clients"] for s in (r.get("data") or {}).get("sources", [])}
    check("with a period: only the clients who signed up in it", r["ok"] and by30 == {
        "Instagram": 1, "Employé": 1, "Non renseigné": 1}, r)
    check("…and the period is named in the result", "30" in (r.get("data") or {}).get("periode", ""), r.get("data"))
    r = run("sources", {}, sc=gare)
    check("the establishment chosen in the menu: Gare's clients only",
          r["ok"] and {s["source"]: s["clients"] for s in r["data"]["sources"]} == {"Non renseigné": 1}, r)
    check("bad dates → an error the model reads", not run("sources", {"du": "pas une date"})["ok"])

    # ---------------------------------------------------------------- clients_top (F5)
    print("\nclients_top — les meilleurs clients, classés")
    r = run("clients_top", {})
    rows = (r.get("data") or {}).get("clients", [])
    check("by visits by default, the 5 best, in order", r["ok"] and [c["nom"] for c in rows] ==
          ["Karim Benali", "Paul Durand", "Sophie Martin", "Nora Filleule", "Léa Petit"], rows)
    check("…each with rank, visits, spend, last visit", rows and rows[0].get("rang") == 1 and rows[0].get("visites") == 9
          and rows[0].get("depense_totale_eur") == 90.0 and rows[0].get("derniere_visite", "").startswith("2026-12-04"), rows[:1])
    check("…the same order as Clients › « Visites (plus nombreuses) »",
          [c["nom"] for c in rows] == [p["name"] for p in http("GET", "/api/owner/clients/list?sort=visits&per_page=5", O).json()["rows"]])
    r = run("clients_top", {"critere": "depense", "nombre": 2})
    check("by spend, as many as asked", r["ok"] and [c["nom"] for c in r["data"]["clients"]] == ["Sophie Martin", "Karim Benali"], r)
    r = run("clients_top", {"critere": "points", "nombre": 1})
    check("by points on the card", r["ok"] and [c["nom"] for c in r["data"]["clients"]] == ["Paul Durand"], r)
    r = run("clients_top", {"nombre": 500})
    check("never more than 15 names", r["ok"] and len(r["data"]["clients"]) <= CT.LIST_MAX, r)
    check("an unknown criterion is an error, with the list", not run("clients_top", {"critere": "beauté"})["ok"])
    check("a deleted client is never ranked", "Supprimé" not in json.dumps(run("clients_top", {"nombre": 15}), ensure_ascii=False))
    txt = json.dumps(run("clients_top", {"nombre": 15}), ensure_ascii=False)
    check("…nor another shop's, and never a phone or an e-mail",
          "Karim Autre" not in txt and "0612345678" not in txt and "@" not in txt, txt)

    r = run("clients_top", {"periode": "30 derniers jours"})
    rows = (r.get("data") or {}).get("clients", [])
    check("with a period: ranked on that period's visits (read from the visits)",
          r["ok"] and [c["nom"] for c in rows] == ["Paul Durand", "Sophie Martin", "Karim Benali"], rows)
    check("…and the figures are the period's, not the whole history",
          rows and rows[0].get("visites") == 2 and rows[0].get("depense_eur") == 80.0, rows[:1])
    r = run("clients_top", {"periode": "30 derniers jours", "critere": "depense"})
    check("…by the period's spend", r["ok"] and [c["nom"] for c in r["data"]["clients"]][:2] == ["Sophie Martin", "Paul Durand"], r)
    r = run("clients_top", {"periode": "30 derniers jours", "nombre": 2})
    check("a tie at the last place is said, never hidden (Karim has Sophie's 1 visit)",
          r["ok"] and [c["nom"] for c in r["data"]["clients"]] == ["Paul Durand", "Sophie Martin"]
          and r["data"].get("ex_aequo_hors_liste") == 1, r)
    r = run("clients_top", {"nombre": 2})
    check("…and no tie, no such line", r["ok"] and "ex_aequo_hors_liste" not in r["data"], r)
    r = run("clients_top", {"periode": "30 derniers jours", "critere": "points"})
    check("…points over a period means nothing: an error", not r["ok"], r)
    r = run("clients_top", {}, sc=gare)
    check("the establishment chosen in the menu: Gare's clients only",
          r["ok"] and [c["nom"] for c in r["data"]["clients"]] == ["Sophie Martin"], r)

    # ---------------------------------------------------------------- cartes_wallet (F5)
    print("\ncartes_wallet — Apple, Google, Samsung")
    r = run("cartes_wallet", {})
    w = (r.get("data") or {}).get("cartes", {})
    check("each client once, where the card is", r["ok"] and w == {
        "apple_wallet": 1, "google_wallet": 1, "samsung_wallet": 1, "retiree": 1,
        "telechargee_jamais_installee": 1, "jamais_ajoutee": 0}, w)
    expect = {}
    for c in db.customers.find({"tenant_id": "t", "deleted_at": None}, {"_id": 0}):
        s = WP.link_state(c)
        k = s["wallet"] if s["linked"] else s["reason"]
        expect[k] = expect.get(k, 0) + 1
    check("…the till's own answer for each card (wallet_passes.link_state)",
          (w.get("apple_wallet"), w.get("google_wallet"), w.get("samsung_wallet"), w.get("retiree"),
           w.get("telechargee_jamais_installee"), w.get("jamais_ajoutee"))
          == (expect.get("apple", 0), expect.get("google", 0), expect.get("samsung", 0), expect.get("removed", 0),
              expect.get("downloaded_not_registered", 0), expect.get("never_added", 0)), (w, expect))
    check("…out of the shop's clients (deleted and other shops left out)", (r.get("data") or {}).get("total_clients") == 5, r)
    r = run("cartes_wallet", {}, sc=gare)
    check("the establishment chosen in the menu: Gare's clients only",
          r["ok"] and r["data"]["cartes"]["google_wallet"] == 1 and r["data"]["total_clients"] == 1, r)

    after = {c: db[c].count_documents({}) for c in db.list_collection_names()}
    CACHES = {"visit_days", "visit_days_stamps", "brain_shop_days"}
    changed = {c: (before.get(c, 0), after.get(c)) for c in after if before.get(c, 0) != after.get(c)}
    check("no new tool writes anything", set(changed) <= CACHES, changed)

    # ---------------------------------------------------------------- rights
    print("\nLes droits du compte")
    check("the owner has the three new tools", {"sources", "clients_top", "cartes_wallet"} <= set(CT.available(OT, None)))
    MT = T("m@t.fr", "manager", "t")
    check("a manager who reads clients has them too",
          {"sources", "clients_top", "cartes_wallet"} <= set(CT.available(MT, None)), CT.available(MT, None))

    # ---------------------------------------------------------------- in the chat
    print("\nDans le chat")
    seen, script = [], []

    def model(system, user):
        seen.append({"system": system, "user": user})
        if "FAITS_DURABLES" in system or "RESUME_CONVERSATION" in system:
            return "[]"
        return script.pop(0) if script else '{"reponse": "fin"}'
    llm._force_complete = model
    script[:] = ['{"outils": [{"nom": "clients_top", "args": {"nombre": 5}}, {"nom": "sources", "args": {}}]}',
                 '{"reponse": "Votre meilleur client est Karim Benali."}']
    r = http("POST", "/api/owner/copilot/chat", O, json={"message": "Mes 5 meilleurs clients et d'où ils viennent ?"})
    out = r.json()
    check("the chat offers the three tools to the model",
          all(n in seen[0]["system"] for n in ("clients_top", "sources", "cartes_wallet")), seen[0]["system"][-600:])
    check("the ranking and the sources reach the model", "Karim Benali" in seen[1]["user"]
          and "QR code en magasin" in seen[1]["user"], seen[1]["user"][-800:])
    check("« J'ai consulté » lists both", r.status_code == 200 and len(out.get("sources") or []) == 2, out)
    llm._force_complete = None

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
