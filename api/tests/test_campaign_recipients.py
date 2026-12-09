"""
Une campagne part aux bons clients, une seule fois (user, 2026-12-09):

    a filter saved on the Clients page (« VIP ») used as a campaign's segment
    reached EVERY client — it reaches exactly the clients that page lists
    a segment that cannot be read is refused, never « everybody »
    a deleted client is in no segment, no count and no send
    « Valider » (7-day plan) fired twice at once sends once, and « Préparer »
    twice prepares each step once

    cd api && python3 tests/test_campaign_recipients.py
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
os.environ.setdefault("JWT_SECRET", "test-secret-recipients")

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
    from features import automations as AU, campaigns_page as C, copilot as K, segmentation as SEG

    db = server.db
    now = dt.datetime.now(UTC)
    ago = lambda d: now - dt.timedelta(days=d)   # noqa: E731
    loop = asyncio.new_event_loop()

    def http(method, url, headers=None, **kw):
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return loop.run_until_complete(go())

    def H(email, role, tid, store=None):
        h = {"Authorization": "Bearer " + auth.create_access_token({"sub": email, "role": role, "tenant_id": tid})}
        if store:
            h["X-FidClic-Store"] = store
        return h

    db.tenants.insert_many([
        {"id": "t", "slug": "t", "name": "Salon", "sector": "salon", "activity_key": "barbier", "plan": "vip", "is_active": True,
         "subscription_status": "active"},
        {"id": "x", "slug": "x", "name": "Autre", "plan": "vip", "is_active": True, "subscription_status": "active"},
        {"id": "rt", "slug": "rt", "name": "Royal", "sector": "salon", "plan": "vip", "is_active": True, "subscription_status": "active",
         "branches": [{"id": "lib", "name": "Liberté"}, {"id": "pal", "name": "Palissy"}]},
    ])
    db.users.insert_many([{"email": f"o@{t}", "role": "business_owner", "tenant_id": t, "active": True} for t in ("t", "x", "rt")]
                         + [{"email": "m@rt", "role": "manager", "tenant_id": "rt", "active": True, "branch_ids": ["lib"]},
                            {"email": "s@t", "role": "staff", "tenant_id": "t", "active": True}])
    O, X, OL, ML = (H("o@t", "business_owner", "t"), H("o@x", "business_owner", "x"), H("o@rt", "business_owner", "rt", "lib"),
                    H("m@rt", "manager", "rt", "lib"))

    def client(cid, tid="t", **k):
        db.customers.insert_one({"id": cid, "tenant_id": tid, "name": cid, "visits": 1, "tier": "bronze", "total_amount_paid": 20.0,
                                 "created_at": ago(200), "last_visit_date": ago(5), "postal_code": "37000", **k})
        db.push_subscriptions.insert_one({"tenant_id": tid, "customer_id": cid, "endpoint": f"https://push/{cid}",
                                          "subscription": {"endpoint": f"https://push/{cid}", "keys": {}}})
    for i in range(6):
        client(f"c{i}")
    client("vip", tier="vip", visits=12, total_amount_paid=900.0, postal_code="75001")
    client("new", created_at=ago(3), visits=0, total_amount_paid=0.0, last_visit_date=None)
    client("old", last_visit_date=ago(120), visits=3)
    client("gone", tier="vip", last_visit_date=ago(120), visits=9, deleted_at=ago(1))
    client("z1", tid="x")
    for i, (cid, d) in enumerate((("c0", 2), ("c1", 2), ("vip", 40))):
        db.visits.insert_one({"id": f"v{i}", "tenant_id": "t", "customer_id": cid, "amount_paid": 20.0, "visit_time": ago(d)})

    EMPTY = {"segment": "all", "status": "", "spend": "", "joined": "", "search": "", "sort": "recent", "source": "", "tier": "",
             "visits_min": "", "visits_max": "", "spent_min": "", "spent_max": "", "basket_min": "", "postal": "", "notif": "",
             "age_band": "", "age_min": "", "age_max": "", "joined_from": "", "joined_to": "", "last_from": "", "last_to": "",
             "sales_from": "", "sales_to": ""}

    def saved(filters, headers=O):
        r = http("POST", "/api/owner/segments", headers, json={"name": "Filtre", "filters": filters})
        return r.json()["id"]

    def reach(sid, headers=O, **k):
        r = http("POST", "/api/owner/campaigns/audience-preview", headers, json={"audience": {"mode": "segment", "segment": f"seg:{sid}", **k}})
        return (sorted(r.json().get("ids") or []) if r.status_code == 200 else r.status_code), r.text

    def page_ids(filters, headers=O):
        q = {k: v for k, v in filters.items() if v not in ("", None) and k != "sort"}
        return sorted(http("GET", "/api/owner/clients/ids", headers, params=q).json().get("ids") or [])

    # ------------------------------------------------------------------ the Clients page's own filter
    print("Un filtre enregistré dans Clients : exactement ces clients")
    from_day = (now - dt.timedelta(days=4)).date().isoformat()
    for label, f in (("VIP", {"tier": "vip"}), ("jamais venus", {"visits_max": "0"}), ("9 visites et plus", {"visits_min": "9"}),
                     ("inactifs", {"segment": "inactive"}), ("nouveaux ou VIP", {"segment": "new,vip"}), ("code postal", {"postal": "75"}),
                     ("dépense > 500", {"spend": "gt500"}), ("inscrits 30 j", {"joined": "30d"}), ("recherche", {"search": "vip"}),
                     ("ventes du … au …", {"sales_from": from_day, "sales_to": now.date().isoformat()}), ("avec notifications", {"notif": "oui"}),
                     ("statut", {"status": "dormant"}), ("rien de choisi", {}), ("personne", {"visits_min": "500"})):
        f = {**EMPTY, **f}
        want = page_ids(f)
        got, text = reach(saved(f))
        check(f"« {label} »: {len(want)} client(s), the same as the page", got == want, (got, want, text[:200]))
    sid = saved({**EMPTY, "tier": "vip"})
    check("VIP is one client, not nine", reach(sid)[0] == ["vip"], reach(sid))
    body = {"title": "Bonjour", "message": "Coucou", "push": True, "wallet": True, "audience": {"mode": "segment", "segment": f"seg:{sid}"}}
    path = next(p.path for p in server.app.routes if getattr(p, "endpoint", None) is C.compose)
    r = http("POST", path, O, json=body)
    got = {p["customer_id"] for p in db.push_notifications.find({"tenant_id": "t", "campaign_id": r.json().get("id")})}
    check("sent: only the VIP gets it", r.status_code == 200 and got == {"vip"}, (r.text[:300], got))
    opts = {o["key"]: o.get("count") for o in C.segment_options("t", now, None)}
    check("the campaign's list says 1 too", opts.get(f"seg:{sid}") == 1, opts)
    check("an automation on that segment: the VIP only", AU._segment_ids("t", f"seg:{sid}", now) == {"vip"})
    seg = next(s for s in http("GET", "/api/owner/segmentation/page", O).json()["segments"] if s["id"] == sid)
    check("Segmentation counts 1, and no longer says « Tous vos clients »", seg["count"] == 1 and "Tous vos clients" not in seg["description"], seg)
    m = http("GET", f"/api/owner/segmentation/segments/{sid}/clients", O).json()
    check("« Voir » lists the VIP", m.get("count") == 1, m)
    r = http("PUT", f"/api/owner/segmentation/segments/{sid}", O, json={"name": "Mes VIP", "rules": []})
    check("renamed in Segmentation: still the VIP", r.json().get("count") == 1 and reach(sid)[0] == ["vip"], (r.text[:200], reach(sid)))
    g, t = reach(sid, filters={"inactive": True})
    check("with another filter on top: both apply", g == [], (g, t))

    print("\nUn segment illisible : refusé, jamais « tout le monde »")
    for label, doc in (("no filter, no rule", {"filters": {}}), ("an old rule object", {"filters": {}, "segment": {"type": "x"}}),
                       ("an unknown filter", {"filters": {"couleur": "rouge"}}), ("an unknown segment", {"filters": {"segment": "zzz"}}),
                       ("an unreadable number", {"filters": {"visits_min": "beaucoup"}}), ("an unreadable day", {"filters": {"sales_from": "hier"}}),
                       ("not a number", {"filters": {"visits_min": "nan"}}), ("no end", {"filters": {"spent_max": "inf"}}),
                       ("a day past the calendar", {"filters": {"sales_from": "9999-12-31"}}),
                       ("an unknown band", {"filters": {"spend": "riche"}}), ("an unknown source", {"filters": {"source": "martien"}}),
                       ("an unknown age", {"filters": {"age_band": "vieux"}}), ("filters that are not filters", {"filters": ["vip"]}),
                       ("a value that is a list", {"filters": {"tier": ["vip"]}}),
                       ("a rule the builder no longer knows", {"rules": [{"field": "couleur", "op": "eq", "value": 1}]}),
                       ("one known rule, one not", {"rules": [{"field": "visits", "op": "gt", "value": 0}, {"field": "couleur", "op": "eq", "value": 1}]})):
        db.saved_segments.insert_one({"id": f"bad-{label}", "tenant_id": "t", "name": label, **doc})
        got, text = reach(f"bad-{label}")
        check(f"{label} → 400", got == 400, (got, text[:200]))
        check("…and an automation reaches nobody", AU._segment_ids("t", f"seg:bad-{label}", now) == set())
    r = http("GET", "/api/owner/segmentation/page", O)
    check("the Segmentation page still opens, those at 0", r.status_code == 200
          and all(s["count"] == 0 for s in r.json()["segments"] if str(s["id"]).startswith("bad-")), r.text[:200])
    check("…« Voir » too", http("GET", "/api/owner/segmentation/segments/bad-no filter, no rule/clients", O).status_code in (200, 409))
    check("the campaign page too", http("GET", "/api/owner/campaigns/page", O).status_code == 200)
    db.saved_segments.delete_many({"id": {"$regex": "^bad-"}})
    r = http("POST", "/api/owner/segmentation/segments", O, json={"name": "Plus de 2 visites", "rules": [{"field": "visits", "op": "gt", "value": 2}]})
    check("a segment made in Segmentation: unchanged", reach(r.json()["id"])[0] == ["old", "vip"], (r.text[:200], reach(r.json().get("id"))))
    check("another shop's segment is refused", reach(sid, X)[0] == 400, reach(sid, X))

    # ------------------------------------------------------------------ deleted clients
    print("\nUn client supprimé : nulle part")
    for key in ("all", "inactive", "loyal", "birthday"):
        check(f"« {key} »", "gone" not in {c["id"] for c in C.audience("t", key, now)})
    check("« inactive » still finds the live one", {c["id"] for c in C.audience("t", "inactive", now)} == {"old"},
          [c["id"] for c in C.audience("t", "inactive", now)])
    r = http("POST", path, O, json={"title": "Bonjour", "message": "Coucou", "push": True, "wallet": True, "customer_ids": ["gone", "c3"]})
    got = {p["customer_id"] for p in db.push_notifications.find({"campaign_id": r.json().get("id")})}
    check("chosen by name with a live one: the live one only", got == {"c3"}, (r.text[:200], got))
    r = http("POST", path, O, json={"title": "Bonjour", "message": "Coucou", "push": True, "wallet": True, "segment": "inactive"})
    got = {p["customer_id"] for p in db.push_notifications.find({"campaign_id": r.json().get("id")})}
    check("sent to the inactive: never to the deleted", got == {"old"}, (r.text[:200], got))
    db.campaigns.insert_one({"id": "planned", "tenant_id": "t", "name": "A", "content": "B", "status": "sent", "sent_at": now,
                             "channels": {"push": True, "wallet": True}, "recipient_ids": ["c4", "gone"]})
    doc = db.campaigns.find_one({"id": "planned"}, {"_id": 0})
    C._deliver("t", doc, list(db.customers.find({"id": {"$in": ["c4", "gone"]}}, {"_id": 0})))
    check("deleted after the campaign was planned: skipped",
          {p["customer_id"] for p in db.push_notifications.find({"campaign_id": "planned"})} == {"c4"})

    # ------------------------------------------------------------------ the plan, twice at once
    print("\n« Préparer » et « Valider » deux fois en même temps")
    for store in ("lib", "pal"):
        for k in range(14):
            inactive = k < 8
            client(f"{store}{k}", tid="rt", branch_id=store, visits=4 if inactive else 1, last_visit_date=ago(70 if inactive else 9),
                   created_at=ago(400 if inactive else 10), birthday=(now + dt.timedelta(days=2)).strftime("%m-%d") if k == 0 else None)
            for v in range(4 if inactive else 1):
                db.visits.insert_one({"id": f"rv-{store}{k}-{v}", "tenant_id": "rt", "customer_id": f"{store}{k}", "branch_id": store,
                                      "amount_paid": 25.0, "visit_time": ago((70 if inactive else 9) + 21 * v)})
    plan = lambda: db.copilot_plans.find_one({"tenant_id": "rt", "store": "lib"}, {"_id": 0})          # noqa: E731
    P = "/api/owner/copilot/plan"
    http("GET", "/api/owner/copilot/page", OL)

    real_prepare, nested = K._prepare_step, []

    def during(fn):
        """_prepare_step, with the other request landing in the middle."""
        def both(shop, step):
            if not nested:
                nested.append(1)
                fn()
            return real_prepare(shop, step)
        return both
    from features import store_scope as S
    scope = lambda: S.sending_scope(type("T", (), {"tenant_id": "rt", "email": "o@rt", "role": "business_owner", "view_by": None, "view_only": False})(), S.Pinned("lib"))  # noqa: E731
    K._prepare_step = during(lambda: K.autopilot_prepare("rt", force=True, scope=scope()))
    r = http("POST", f"{P}/prepare", OL)
    K._prepare_step = real_prepare
    steps = [s for s in plan()["steps"] if s.get("campaign_id")]
    drafts = {c["id"] for c in db.campaigns.find({"tenant_id": "rt", "status": "draft"})}
    check("prepared twice at once: one draft per step", r.status_code == 200 and steps and drafts == {s["campaign_id"] for s in steps}
          and len(drafts) == len(steps), (len(drafts), len(steps), r.text[:200]))
    check("…the second one says it made none", r.json().get("prepared") == 0, r.text)
    check("prepared again later: nothing new", http("POST", f"{P}/prepare", OL).json().get("prepared") == 0)

    def sends(cid):
        return list(db.push_notifications.find({"campaign_id": cid}))
    delivered = []
    real_deliver, real_date = C._deliver, K._step_date
    C._deliver = lambda tid, d, people, *a, **k: (delivered.append(d["id"]), real_deliver(tid, d, people, *a, **k))[1]
    step = steps[0]
    today = [dt.date.today()]
    state = {"in": False, "second": None}

    def step_date(doc, s):
        # the moment between reading « draft » and sending: the other click lands here
        if s["id"] == step["id"]:
            if not state["in"]:
                state["in"] = True
                try:
                    state["second"] = K.approve(step["id"], S.Pinned("lib"), auth.TokenData(email="o@rt", role="business_owner", tenant_id="rt"))
                except Exception as exc:
                    state["second"] = exc
            return dt.datetime.now(UTC).date()
        return real_date(doc, s)
    K._step_date = step_date
    r = http("POST", f"{P}/steps/{step['id']}/approve", OL)
    K._step_date = real_date
    check("« Valider » twice at once: sent once", delivered == [step["campaign_id"]], delivered)
    check("…the late one is told it is already done", r.status_code == 409, (r.status_code, r.text[:200], state["second"]))
    rows = sends(step["campaign_id"])
    check("…each client once", rows and len(rows) == len({x["customer_id"] for x in rows}), len(rows))

    # no draft yet: both clicks would each make one, and send both
    http("POST", f"{P}/rebuild", OL)
    db.campaigns.delete_many({"tenant_id": "rt", "status": "draft"})
    step = next(s for s in plan()["steps"] if s["kind"] == "campaign")
    delivered.clear()
    nested.clear()
    second = []

    def click():
        try:
            second.append(K.approve(step["id"], S.Pinned("lib"), auth.TokenData(email="o@rt", role="business_owner", tenant_id="rt")))
        except Exception as exc:
            second.append(exc)
    K._step_date = lambda doc, s: dt.datetime.now(UTC).date() if s["id"] == step["id"] else real_date(doc, s)
    K._prepare_step = during(click)
    r = http("POST", f"{P}/steps/{step['id']}/approve", OL)
    K._prepare_step, K._step_date, C._deliver = real_prepare, real_date, real_deliver
    check("« Valider » twice on a step not prepared yet: one send", len(delivered) == 1, (delivered, r.text[:200], second))
    check("…and no draft left behind", db.campaigns.count_documents({"tenant_id": "rt", "status": "draft"}) == 0)
    check("…the late one: 409", r.status_code == 409, (r.status_code, r.text[:200]))
    check("a step that is not this shop's: 404", http("POST", f"{P}/steps/{step['id']}/approve", O).status_code == 404)

    # a client deleted between « Préparer » and « Valider » (Palissy's plan)
    OP = H("o@rt", "business_owner", "rt", "pal")
    http("GET", "/api/owner/copilot/page", OP)
    http("POST", f"{P}/prepare", OP)
    pal = [s for s in db.copilot_plans.find_one({"tenant_id": "rt", "store": "pal"})["steps"] if s.get("campaign_id")]
    step = pal[0]
    victim = db.campaigns.find_one({"id": step["campaign_id"]})["recipient_ids"][0]
    db.customers.update_one({"id": victim}, {"$set": {"deleted_at": now}})
    K._step_date = lambda doc, s: dt.datetime.now(UTC).date() + dt.timedelta(days=0 if s["id"] == step["id"] else 2)
    r = http("POST", f"{P}/steps/{step['id']}/approve", OP)
    check("deleted between « Préparer » and « Valider »: not messaged", r.status_code == 200 and sends(step["campaign_id"])
          and victim not in {x["customer_id"] for x in sends(step["campaign_id"])}, r.text[:200])
    r1 = http("POST", f"{P}/steps/{pal[1]['id']}/approve", OP)
    r2 = http("POST", f"{P}/steps/{pal[1]['id']}/approve", OP)
    check("a later step: planned once, then 409", r1.json().get("status") == "scheduled" and r2.status_code == 409, (r1.text, r2.text))
    K._step_date = real_date

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
