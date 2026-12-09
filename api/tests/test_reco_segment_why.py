"""
« Voir le segment » and « Pourquoi cette idée ? » of a recommendation (user,
2026-12-09): the first opened the whole Segmentation page, the second said
« idée encore peu essayée chez vous : FidClic IA lui laisse sa chance ».

    a recommendation about clients carries the segment of exactly those clients
    opening it gives them: same count, same ids, this store's only
    the reason is in plain lines: its place, how the figure was reached, what
    it brought here — and the place is true

    cd api && python3 tests/test_reco_segment_why.py
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import io
import os
import sys

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_SEED"] = "1"
os.environ.setdefault("JWT_SECRET", "test-secret-reco-segment")

UTC = dt.timezone.utc
passed = failed = 0


def check(label, cond, info=None):
    global passed, failed
    passed += bool(cond)
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or info is None else f"  → {str(info)[:600]}"))


with mongomock.patch(servers=(("localhost", 27017),)):
    with contextlib.redirect_stdout(io.StringIO()):
        import server                      # noqa: F401
    import auth
    import httpx
    from features import copilot as K, insights_page as E, reco_ranking as RR, store_scope as S

    db = server.db
    now = dt.datetime.now(UTC)
    ago = lambda d: now - dt.timedelta(days=d)   # noqa: E731

    def http(method, url, headers=None, **kw):
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(go())

    def H(email, role, tid, store=None):
        h = {"Authorization": "Bearer " + auth.create_access_token({"sub": email, "role": role, "tenant_id": tid})}
        return {**h, "X-FidClic-Store": store} if store else h

    for t in ("rt", "other"):
        db.tenants.insert_one({"id": t, "slug": t, "name": t, "sector": "salon", "activity_key": "barbier", "plan": "vip",
                               "is_active": True, "subscription_status": "active",
                               "branches": [{"id": f"{t}-lib", "name": "Liberté"}, {"id": f"{t}-pal", "name": "Palissy"}]})
        db.users.insert_one({"email": f"o@{t}", "role": "business_owner", "tenant_id": t, "active": True})
    db.users.insert_one({"email": "s@rt", "role": "staff", "tenant_id": "rt", "active": True, "branch_ids": ["rt-lib"]})
    from features import customer_rules as R
    rules = R.defaults()
    next(r for r in rules if r["key"] == "actif")["conditions"][0]["value"] = 35     # « Client actif »: 35 days, as at Royal Trim
    db.customer_status_config.insert_one({"tenant_id": "rt", "rules": rules})
    for t in ("rt", "other"):
        for store in ("lib", "pal"):
            for i in range(30):
                last = 80 if i < 14 else (33 if i < 18 else 8)     # 14 inactive, 4 between 30 and 35 days, 12 active
                cid, visits = f"{t}-{store}-{i}", 4 if i % 3 else 1
                db.customers.insert_one({"id": cid, "tenant_id": t, "name": f"Client {cid}", "branch_id": f"{t}-{store}",
                                         "deleted_at": None, "visits": visits, "total_amount_paid": 22.0 * visits,
                                         "created_at": ago(300 if i < 18 else 12), "last_visit_date": ago(last),
                                         "birthday": (now + dt.timedelta(days=3)).strftime("%m-%d") if i == 1 else None})
                for v in range(visits):
                    db.visits.insert_one({"id": f"v-{cid}-{v}", "tenant_id": t, "customer_id": cid, "branch_id": f"{t}-{store}",
                                          "amount_paid": 22.0, "visit_time": ago(last + 21 * v)})

    OL, OP = H("o@rt", "business_owner", "rt", "rt-lib"), H("o@rt", "business_owner", "rt", "rt-pal")
    recs = http("GET", "/api/owner/copilot/page", OL).json()["recommendations"]["all"]
    by = {r["key"]: r for r in recs}

    print("Le segment d'une recommandation")
    people = [r for r in recs if r["kind"] == "campaign"]
    check("there are ideas about clients", "relance_inactifs" in by and len(people) >= 2, list(by))
    check("each carries its segment", all(r.get("segment") == f"reco:{r['key']}" for r in people), [(r["key"], r.get("segment")) for r in people])
    check("an idea that targets nobody (advice, set-up) carries none",
          all(not r.get("segment") for r in recs if r["key"].startswith("pb_") or r["key"] in ("avis_google", "anniversaire_auto")))
    check("the list of clients is still never on the card itself", all("ids" not in r for r in recs))
    for r in people:
        seg = http("GET", f"/api/owner/segmentation/segments/{r['segment']}/clients", OL)
        j = seg.json() if seg.status_code == 200 else {}
        check(f"« {r['title']} »: opens with the same {r['audience']} clients",
              seg.status_code == 200 and j["count"] == r["audience"] == len(j["ids"]), seg.text[:200])
        check("…this store's only", j.get("ids") and all(i.startswith("rt-lib-") for i in j["ids"]), j.get("ids"))
    j = http("GET", "/api/owner/segmentation/segments/reco:relance_inactifs/clients", OL).json()
    check("the inactive ones: the 14 not seen for 80 days, not the 33 days (the shop says 35)",
          sorted(j["ids"]) == sorted(f"rt-lib-{i}" for i in range(14)), j["ids"])
    check("it says which idea it is and what rule picks them", j.get("name") and j.get("reco", {}).get("title") == by["relance_inactifs"]["title"]
          and any("jours" in x["text"] for x in j.get("summary") or []), j)
    check("…and how to write to them (the idea's own campaign)", (j.get("reco") or {}).get("cta", {}).get("template") == "relance_inactifs", j.get("reco"))
    jp = http("GET", "/api/owner/segmentation/segments/reco:relance_inactifs/clients", OP).json()
    check("Palissy selected: Palissy's clients", jp["ids"] and all(i.startswith("rt-pal-") for i in jp["ids"]))
    jo = http("GET", "/api/owner/segmentation/segments/reco:relance_inactifs/clients", H("o@other", "business_owner", "other", "other-lib")).json()
    check("another shop: its own only", jo["ids"] and all(i.startswith("other-lib-") for i in jo["ids"]))
    for bad in ("reco:nope", "reco:avis_google", "reco:", "reco:pb_x", "reco:$where"):
        check(f"« {bad} » → not found", http("GET", f"/api/owner/segmentation/segments/{bad}/clients", OL).status_code == 404)
    check("staff: refused", http("GET", "/api/owner/segmentation/segments/reco:relance_inactifs/clients", H("s@rt", "staff", "rt", "rt-lib")).status_code == 403)
    check("the ready-made segments still open", http("GET", "/api/owner/segmentation/segments/model:inactifs/clients", OL).status_code == 200)

    print("\nUne idée sans délai inventé")
    days = E._active_days(E.Shop("rt", now, S.resolve(type("T", (), {"tenant_id": "rt", "role": "business_owner", "email": None})(), None, "rt-lib")))
    check("the shop's own window is 35 days", days == 35, days)
    check(f"« depuis {days} jours » is the shop's own rule, as in Segmentation", f"depuis plus de {days} jours" in by["relance_inactifs"]["body"], by["relance_inactifs"]["body"])

    print("\n« Pourquoi cette idée ? »")
    def lines(r):
        return {x["label"]: x["text"] for x in ((r.get("why_rank") or {}).get("lines") or [])}
    check("every idea says its place", all("Classement" in lines(r) for r in recs), [lines(r) for r in recs])
    n = len(recs)
    check("…« N° k sur n », in the order shown", all(lines(r)["Classement"].startswith(f"N° {i + 1} sur {n}") for i, r in enumerate(recs)),
          [lines(r).get("Classement") for r in recs])
    top = recs[0]
    best = max(r["worth"]["euros"] for r in recs)
    said = "rapporter le plus" in lines(top)["Classement"]
    check("« celle qui peut rapporter le plus » is said only when it is", said == (top["worth"]["euros"] >= best and best > 0), (said, top["worth"], best))
    for i, r in enumerate(recs[1:], 1):
        t = lines(r)["Classement"]
        if ", après «" in t:
            check(f"n° {i + 1}: « après » names the idea really above, worth more", recs[i - 1]["title"] in t
                  and recs[i - 1]["worth"]["euros"] >= r["worth"]["euros"], t)
    r = by["relance_inactifs"]
    calc = lines(r).get("Le calcul", "")
    v = round(r["worth"]["visits"])
    check("the figure's calculation: the clients, how many should come back, the basket",
          str(r["audience"]) in calc and (v < 1 or str(v) in calc) and "€" in calc, calc)
    check("…no calculation where there is none", all("Le calcul" not in lines(x) for x in recs if not x.get("segment")), [lines(x) for x in recs])
    check("never sent here: said simply, an estimate", "pas encore" in lines(r).get("Chez vous", "").lower() and "estimation" in lines(r).get("Chez vous", ""), lines(r))
    adv = [x for x in recs if not x["worth"]["euros"]]
    check("advice without a figure: said so, and no « gain affiché »",
          all("sans gain chiffré" in lines(x)["Classement"] and "gain affiché" not in str(lines(x)) for x in adv), [lines(x) for x in adv])
    check("« FidClic IA lui laisse sa chance » is gone", all("chance" not in str(x.get("why_rank")) for x in recs))
    check("what the owner's sends brought is said", "+900 €" in RR.why({"eur": 900.0, "sends": 3, "shown": 5}, "barbiers")
          and "3 envois" in RR.why({"eur": 900.0, "sends": 3, "shown": 5}, "barbiers"))
    w = RR.why({"dismissed": 2, "shown": 5, "opened": 0}, "barbiers")
    check("what the owner set aside too", "écartée 2 fois" in w, w)
    one = RR.place([{"key": "x", "title": "X", "worth": {"visits": 0, "euros": 0}, "why_rank": {"text": "t.", "m": 1.0}}])
    check("a single idea: no « n° 1 sur 1 »", one[0]["why_rank"]["lines"][0]["text"] == "C'est la seule idée du moment.", one)
    check("no idea, or one without a reason: nothing breaks", RR.place([]) == [] and RR.place([{"key": "x"}]) == [{"key": "x"}])
    small = RR.place([{"key": "a", "title": "A", "ids": ["1"], "audience": 1, "worth": {"visits": 0.2, "euros": 3.0}, "why_rank": {"text": "t.", "m": 1.0}}])
    calc = {x["label"]: x["text"] for x in small[0]["why_rank"]["lines"]}.get("Le calcul", "")
    check("one client: « 1 client visé », less than a visit said so", "1 client visé" in calc and "moins d'une visite" in calc, calc)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
