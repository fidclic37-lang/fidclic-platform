"""
The monthly campaign report, one per store (user, 2026-12-23: « Har store ki
alag report banao »; 2026-12-25: the owner also keeps « Toute l'entreprise »,
gets ONE email with a PDF per store, and past months are made per store too,
the whole-shop ones written before kept as they are).

Real server.py on mongomock, through the real endpoints.

Run: cd api && /usr/local/bin/python3 tests/test_store_campaign_reports.py
"""
import asyncio
import base64
import datetime as dt
import os
import sys
import threading
from zoneinfo import ZoneInfo

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_SEED"] = "1"

passed = failed = 0


def check(label, cond, show=None):
    global passed, failed
    cond = bool(cond)
    if not cond and show is not None:
        print("    →", str(show)[:500])
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


with mongomock.patch(servers=(("localhost", 27017),)):
    import server
    from services import measure_window as W
    W._since = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)
    import auth
    import httpx
    from features import campaign_report as CR, campaign_learning as CL
    from services import mailer

    db = server.db
    PARIS = ZoneInfo("Europe/Paris")
    BASE = "/api/owner/campaign-reports"

    def P(y, m, d, h=12):
        return dt.datetime(y, m, d, h, tzinfo=PARIS).astimezone(dt.timezone.utc)

    def http(method, url, bearer=None, store=None, **kw):
        headers = {"Authorization": "Bearer " + bearer} if bearer else {}
        if store:
            headers["X-FidClic-Store"] = store

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers, **kw)
        return asyncio.new_event_loop().run_until_complete(run())

    def user(email, role, tid, **more):
        db.users.insert_one({"email": email, "role": role, "tenant_id": tid, "active": True, **more})
        return auth.create_access_token({"sub": email, "role": role, "tenant_id": tid})

    STORES = [("main", "Lumière Centre"), ("b2", "Lumière <b>Gare</b>"), ("b3", "Lumière Nord")]
    db.tenants.insert_many([
        {"id": "t1", "name": "Café Lumière", "sector": "cafe", "plan": "vip", "subscription_status": "active",
         "is_active": True, "created_at": P(2025, 1, 1),
         "branches": [{"id": i, "name": n, "status": "active", "is_main": i == "main"} for i, n in STORES]},
        {"id": "solo", "name": "Solo", "sector": "cafe", "plan": "vip", "subscription_status": "active",
         "is_active": True, "created_at": P(2025, 1, 1)},
        {"id": "t2", "name": "Autre", "sector": "cafe", "plan": "vip", "subscription_status": "active",
         "is_active": True, "created_at": P(2025, 1, 1),
         "branches": [{"id": "x1", "name": "X1", "status": "active", "is_main": True},
                      {"id": "x2", "name": "X2", "status": "active"}]},
        {"id": "low", "name": "Pro", "plan": "gold", "subscription_status": "active", "is_active": True,
         "created_at": P(2025, 1, 1),
         "branches": [{"id": "l1", "name": "L1", "status": "active", "is_main": True},
                      {"id": "l2", "name": "L2", "status": "active"}]}])
    OWN = user("o@t1.fr", "business_owner", "t1")
    MGR = user("m@t1.fr", "manager", "t1", branch_ids=["b2"])
    ADM = user("a@t1.fr", "administrateur", "t1", branch_ids=["main", "b2"])
    FULL = user("f@t1.fr", "administrateur", "t1", branch_ids=["main", "b2", "b3"])
    STAFF = user("s@t1.fr", "staff", "t1", branch_ids=["b2"])
    SOLO = user("o@solo.fr", "business_owner", "solo")
    SOLOM = user("m@solo.fr", "manager", "solo")
    OTHER = user("o@t2.fr", "business_owner", "t2")
    LOW = user("o@low.fr", "business_owner", "low")

    # six clients of each store, asleep for a year: « expected anyway » is ~0
    for store, pre in (("main", "a"), ("b2", "b")):
        for i in range(6):
            db.customers.insert_one({"id": f"{pre}{i}", "tenant_id": "t1", "name": f"{pre}{i}", "branch_id": store,
                                     "barcode_id": f"FT-{pre}{i}", "created_at": P(2024, 1, 1), "deleted_at": None,
                                     "last_visit_date": P(2025, 6, 1), "visits": 3})

    def visit(cust, store, amount, when):
        db.visits.insert_one({"id": f"v-{cust}-{store}-{when:%m%d}", "tenant_id": "t1", "customer_id": cust,
                              "branch_id": store, "amount_paid": amount, "visit_time": when})

    def campaign(cid, name, when, people, stores=None):
        db.campaigns.insert_one({"id": cid, "tenant_id": "t1", "name": name, "content": "x", "status": "sent",
                                 "sent_at": when, "recipient_ids": people, **({"store_ids": stores} if stores else {})})
        for p in people:
            db.push_notifications.insert_one({"tenant_id": "t1", "customer_id": p, "type": "campaign",
                                              "campaign_id": cid, "sent_at": when})

    A, B = [f"a{i}" for i in range(6)], [f"b{i}" for i in range(6)]
    campaign("KO", "Ancienne", P(2026, 8, 3), A + B)                     # before stores sent on their own
    visit("a0", "main", 7.0, P(2026, 8, 5)); visit("b0", "b2", 9.0, P(2026, 8, 5))
    campaign("KA", "Centre offert", P(2026, 9, 5), A, ["main"])
    campaign("KB", "Gare offert", P(2026, 9, 6), B, ["b2"])
    for c in ("a1", "a2", "a3"):
        visit(c, "main", 10.0, P(2026, 9, 8))
    visit("a4", "b2", 50.0, P(2026, 9, 8))                               # Centre's client, at Gare's till
    for c in ("b1", "b2"):
        visit(c, "b2", 20.0, P(2026, 9, 9))
    db.autopilot_proposals.insert_one({"id": "p1", "tenant_id": "t1", "kind": "daily", "for_date": "2026-09-10",
                                       "status": "expired"})

    # ------------------------------------------------------------------ unit
    print("\nLes chiffres d'un établissement")
    at = P(2026, 10, 16)
    m, g, n = (CR.build("t1", "2026-09", at, store=s) for s in ("main", "b2", "b3"))
    whole = CR.build("t1", "2026-09", at)
    check("Centre: its campaign only", [c["id"] for c in m["campaigns"]] == ["KA"], m["campaigns"])
    check("Gare: its campaign only", [c["id"] for c in g["campaigns"]] == ["KB"], g["campaigns"])
    check("Centre: 3 back and 30 €, the one who went to Gare is not in it",
          (m["totals"]["came"], m["totals"]["revenue"]) == (3, 30.0), m["totals"])
    check("Gare: 2 back and 40 €, Centre's client is not its campaign's",
          (g["totals"]["came"], g["totals"]["revenue"]) == (2, 40.0), g["totals"])
    check("Nord: nothing sent, all zeros, no crash",
          (n["totals"]["campaigns"], n["totals"]["came"], n["totals"]["revenue"], n["fidclic_ca"]) == (0, 0, 0, 0), n["totals"])
    check("the whole company: both, 6 back and 120 €",
          (whole["totals"]["campaigns"], whole["totals"]["came"], whole["totals"]["revenue"]) == (2, 6, 120.0), whole["totals"])
    check("CA FidClic is the till's: 30 + 90 + 0 = 120",
          (m["fidclic_ca"], g["fidclic_ca"], n["fidclic_ca"], whole["fidclic_ca"]) == (30.0, 90.0, 0, 120.0),
          (m["fidclic_ca"], g["fidclic_ca"], n["fidclic_ca"], whole["fidclic_ca"]))
    # Gare's clients: its six members and the one of Centre who has been there,
    # as the Campagnes page counts them (store_scope.customer_ids)
    check("an old campaign to everyone counts for each store's own clients",
          m["previous"]["campaigns"] == 1 and m["previous"]["touched"] == 6 and m["previous"]["came"] == 1
          and g["previous"]["touched"] == 7 and g["previous"]["came"] == 1, (m["previous"], g["previous"]))
    check("the store is named on its report", m["shop"] == "Café Lumière — Lumière Centre" and whole["shop"] == "Café Lumière",
          (m["shop"], whole["shop"]))
    check("the Autopilot's month (prepared for the whole company) is the company's",
          m["autopilot"]["prepared"] == 0 and whole["autopilot"]["prepared"] == 1
          and not any("Autopilot" in a and "expiré" in a for a in m["advice"]))
    ina = lambda d: next((a for a in d["advice"] if "inactifs" in a), "")
    check("« clients inactifs » is the store's: 6 at Centre, none at Nord",
          ina(m).startswith("6 ") and not ina(n), (ina(m), n["advice"]))
    k = db.campaigns.find_one({"id": "KA"}, {"_id": 0})
    db.visits.insert_many([{"id": f"h{i}", "tenant_id": "t1", "customer_id": "a5", "branch_id": "b3", "amount_paid": 1.0,
                            "visit_time": P(2026, 7, 1 + i)} for i in range(20)])
    only_main = CL.measure("t1", k, at, visits={"branch_id": {"$in": [None, "main"]}})
    anywhere = CL.measure("t1", k, at)
    check("… 20 visits at Nord raise the company's « attendus », not Centre's",
          anywhere["expected"] > only_main["expected"] + 0.5, (anywhere["expected"], only_main["expected"]))
    db.visits.delete_many({"id": {"$regex": "^h"}})

    # ------------------------------------------------------------ endpoints
    print("\nQui lit quoi")
    frozen = {"month": "2026-08", "label": "août 2026", "shop": "Café Lumière", "totals": {"campaigns": 99}, "old": True}
    db.campaign_reports.insert_one({"id": "r-old", "tenant_id": "t1", "month": "2026-08", "data": frozen,
                                    "generated_at": P(2026, 9, 16), "seen": True})
    CR.generate("t1", "2026-09", at)
    l = http("GET", BASE, OWN, "b2").json()
    check("the list says which store it is about", l.get("store") == {"id": "b2", "name": STORES[1][1]} and l.get("multi") is True, l.get("store"))
    check("… and offers the owner « Toute l'entreprise »", l.get("company_view") is True)
    check("past months are listed for the store", [r["month"] for r in l["reports"]] == ["2026-09", "2026-08"], l["reports"])
    r = http("GET", f"{BASE}/2026-09", OWN, "b2")
    check("the owner on Gare reads Gare's", r.status_code == 200 and [c["id"] for c in r.json()["data"]["campaigns"]] == ["KB"], r.text)
    r = http("GET", f"{BASE}/2026-09", OWN, "main")
    check("the owner on Centre reads Centre's", [c["id"] for c in r.json()["data"]["campaigns"]] == ["KA"])
    r = http("GET", f"{BASE}/2026-09?view=company", OWN, "b2")
    check("« Toute l'entreprise »: the whole", r.json()["data"]["totals"]["came"] == 6, r.text)
    r = http("GET", f"{BASE}/2026-08", OWN, "b2")
    check("a past month opened for a store: made then", r.status_code == 200 and r.json()["data"]["totals"]["came"] == 1, r.text)
    check("… and the whole-shop one written before has not moved",
          db.campaign_reports.find_one({"tenant_id": "t1", "month": "2026-08"})["data"] == frozen
          and http("GET", f"{BASE}/2026-08?view=company", OWN, "b2").json()["data"] == frozen)
    check("a month nobody wrote: 404, nothing made", http("GET", f"{BASE}/2026-05", OWN, "b2").status_code == 404
          and db.campaign_store_reports.count_documents({"month": "2026-05"}) == 0)
    r = http("GET", f"{BASE}/2026-09", MGR, "b2")
    check("the manager reads its store's", r.status_code == 200 and r.json()["data"]["totals"]["revenue"] == 40.0, r.text)
    for asked in ("main", "b3", "all", None):
        r = http("GET", f"{BASE}/2026-09", MGR, asked)
        check(f"… asking for {asked or 'nothing'}: still its own", r.status_code == 200 and [c["id"] for c in r.json()["data"]["campaigns"]] == ["KB"]
              and "Centre" not in r.text, r.text)
    r = http("GET", f"{BASE}/2026-09?store=main", MGR)
    check("… or by the address", "Centre" not in r.text)
    for who, tok in (("manager", MGR), ("two-store administrateur", ADM), ("all-stores administrateur", FULL)):
        codes = [http("GET", u, tok, "b2").status_code for u in (f"{BASE}?view=company", f"{BASE}/2026-09?view=company", f"{BASE}/2026-09/pdf?view=company")]
        check(f"the {who} never reads « Toute l'entreprise »", codes == [403] * 3, codes)
        check(f"… and is not offered it", http("GET", BASE, tok, "b2").json().get("company_view") is False)
    check("the two-store administrateur reads each of its two",
          [http("GET", f"{BASE}/2026-09", ADM, s).json()["data"]["campaigns"][0]["id"] for s in ("main", "b2")] == ["KA", "KB"])
    r = http("GET", f"{BASE}/2026-09", ADM, "b3")
    check("… not the third: asked to choose", r.status_code == 400 and "établissement" in r.text, r.text)
    check("an administrateur with no store chosen is asked to choose", http("GET", BASE, FULL).status_code == 400)
    check("the owner with no store chosen reads the company", http("GET", f"{BASE}/2026-09", OWN).json()["data"]["totals"]["came"] == 6)
    check("staff: refused", http("GET", BASE, STAFF, "b2").status_code == 403)
    check("nobody signed in: 401", http("GET", BASE).status_code == 401)
    check("another shop: no report of ours", http("GET", f"{BASE}/2026-09", OTHER, "b2").status_code == 404
          and http("GET", BASE, OTHER, "b2").json()["reports"] == [])
    check("a shop without Pro AI: locked, store or company",
          [http("GET", f"{BASE}/2026-09{q}", LOW, "l1").status_code for q in ("", "?view=company")] == [403, 403])
    check("only the owner may change the day or write one", [http("PUT", f"{BASE}/settings", MGR, "b2", json={"day": 3}).status_code,
          http("POST", f"{BASE}/generate", MGR, "b2", json={}).status_code] == [403, 403]
          and http("GET", BASE, MGR, "b2").json()["can_edit"] is False)

    print("\nPDF")
    r = http("GET", f"{BASE}/2026-09/pdf", MGR, "b2")
    name = r.headers.get("content-disposition", "")
    check("a store's PDF, its name in the file name, nothing odd in it",
          r.status_code == 200 and r.content[:4] == b"%PDF" and "rapport-campagnes-2026-09-lumiere-b-gare-b.pdf" in name, name)
    check("the company's keeps its name", 'rapport-campagnes-2026-09.pdf' in
          http("GET", f"{BASE}/2026-09/pdf?view=company", OWN, "b2").headers["content-disposition"])

    print("\nLu ou pas")
    db.campaign_reports.update_one({"tenant_id": "t1", "month": "2026-09"}, {"$set": {"seen": False, "generated_at": dt.datetime.now(dt.timezone.utc)}})
    db.campaign_store_reports.update_many({"tenant_id": "t1", "month": "2026-09"}, {"$set": {"seen": False}})
    bell = lambda tok, s: [a for a in http("GET", "/api/owner/insights/alerts/multi-store", tok, s).json()["alerts"] if "rapport" in a["title"].lower()]
    a = bell(OWN, "b2")
    check("the bell tells the owner on a store, with that store's figures", len(a) == 1 and "2 clients revenus" in a[0]["body"]
          and "Gare" in a[0]["title"], a)
    check("the manager's bell says nothing of it", bell(MGR, "b2") == [])
    http("GET", f"{BASE}/2026-09", MGR, "b2")
    check("a manager reading it does not mark it read for the owner", len(bell(OWN, "b2")) == 1)
    http("GET", f"{BASE}/2026-09", OWN, "b2")
    check("opened by the owner: quiet for this store", bell(OWN, "b2") == [])
    check("… still there for Centre", len(bell(OWN, "main")) == 1)
    db.campaign_store_reports.delete_many({"store": "main", "month": "2026-08"})
    http("GET", f"{BASE}/2026-08", ADM, "main")
    check("a past month made by a team member's opening rings no bell",
          db.campaign_store_reports.count_documents({"store": "main", "month": "2026-08"}) == 1 and len(bell(OWN, "main")) == 1)

    # ------------------------------------------------------------------ cron
    print("\nLe jour du rapport")
    db.campaign_reports.delete_many({"month": "2026-09"}); db.campaign_store_reports.delete_many({})
    sent = []
    mailer._post = lambda payload, key: sent.append(payload) or {"messageId": "m"}
    os.environ["BREVO_API_KEY"] = "k"
    real, boom = CR.build, {"on": True}

    def flaky(tid, month, at=None, store=None, **kw):
        if boom["on"] and store == "b3":
            raise RuntimeError("base coupée")
        return real(tid, month, at, store=store, **kw)
    CR.build = flaky
    CR.run(P(2026, 10, 16, 9))
    check("one store fails: no email, not taken for done", not [s for s in sent if "o@t1.fr" in str(s["to"])]
          and CR.due("t1", P(2026, 10, 17, 9)) == "2026-09")
    boom["on"] = False
    CR.run(P(2026, 10, 17, 9))
    CR.build = real
    docs = list(db.campaign_store_reports.find({"tenant_id": "t1", "month": "2026-09"}))
    check("the next day: one report per store, and the company's", sorted(d["store"] for d in docs) == ["b2", "b3", "main"]
          and db.campaign_reports.count_documents({"tenant_id": "t1", "month": "2026-09"}) == 1)
    mine = [s for s in sent if "o@t1.fr" in str(s["to"])]
    check("ONE email, to the owner only", len(mine) == 1 and mine[0]["to"] == [{"email": "o@t1.fr"}], len(mine))
    names = [x["name"] for x in mine[0]["attachment"]] if mine else []
    check("a PDF per store, then the company's", names == ["rapport-campagnes-2026-09-lumiere-centre.pdf",
          "rapport-campagnes-2026-09-lumiere-b-gare-b.pdf", "rapport-campagnes-2026-09-lumiere-nord.pdf",
          "rapport-campagnes-2026-09.pdf"], names)
    check("each a real PDF", all(base64.b64decode(x["content"])[:4] == b"%PDF" for x in mine[0]["attachment"]))
    body = mine[0]["htmlContent"]
    check("a line per store, names escaped", "Lumière Centre" in body and "Lumière &lt;b&gt;Gare&lt;/b&gt;" in body and "<b>Gare" not in body, body)
    CR.run(P(2026, 10, 18, 9))
    check("the day after: nothing again", len([s for s in sent if "o@t1.fr" in str(s["to"])]) == 1)

    print("\nRédiger maintenant, et deux à la fois")
    r = http("POST", f"{BASE}/generate", OWN, "b2", json={"month": "2026-09"})
    check("written again for every store; the answer is the store's", r.status_code == 200 and r.json()["data"]["totals"]["came"] == 2
          and db.campaign_store_reports.count_documents({"tenant_id": "t1", "month": "2026-09"}) == 3, r.text)
    db.campaign_store_reports.delete_many({})
    errs = []

    def go():
        try:
            CR.generate("t1", "2026-09", at, store="b2")
        except Exception as e:                                 # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=go) for _ in range(12)]
    [t.start() for t in ts]; [t.join() for t in ts]
    check("12 openings at once: one report, no error", not errs and db.campaign_store_reports.count_documents({}) == 1, errs)
    from pymongo.errors import DuplicateKeyError
    try:
        db.campaign_store_reports.insert_one({"tenant_id": "t1", "month": "2026-09", "store": "b2"})
        dup = False
    except DuplicateKeyError:
        dup = True
    check("the database refuses a second one", dup)

    print("\nUn commerce à un seul établissement : rien ne change")
    db.campaigns.insert_one({"id": "S", "tenant_id": "solo", "name": "Solo", "content": "x", "status": "sent",
                             "sent_at": P(2026, 9, 5), "recipient_ids": ["z"]})
    CR.generate("solo", "2026-09", at)
    l = http("GET", BASE, SOLO).json()
    check("no store, no choice to make", l["multi"] is False and l["store"] is None and l["company_view"] is False, l)
    check("the owner and the manager read it", [http("GET", f"{BASE}/2026-09", t).status_code for t in (SOLO, SOLOM)] == [200, 200])
    check("no per-store copy made", db.campaign_store_reports.count_documents({"tenant_id": "solo"}) == 0)
    sent.clear()
    CR.email("solo", db.campaign_reports.find_one({"tenant_id": "solo", "month": "2026-09"}, {"_id": 0}))
    check("its email: one PDF, as before", len(sent) == 1 and [x["name"] for x in sent[0]["attachment"]] == ["rapport-campagnes-2026-09.pdf"])

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
