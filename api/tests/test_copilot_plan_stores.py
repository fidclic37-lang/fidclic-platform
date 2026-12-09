"""
Le plan d'action sur 7 jours, par établissement (user, 2026-12-09): a shop with
several stores (Royal Trim: 3) never saw its plan — the page said « choisissez
Toutes les branches », an option that no longer exists. The plan is now the
SELECTED store's plan:

    each store has its own plan, built from its own recommendations
    its drafts and sends go to that store's clients only
    a step of one store's plan cannot be approved from another store
    the bell names the store of each prepared step
    « all » on a multi-store shop asks to choose a store, never « Toutes »
    a single-store shop keeps its plan as before (old documents read as is)
    the owner only — a manager is told the owner runs it

    cd api && python3 tests/test_copilot_plan_stores.py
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
os.environ.setdefault("JWT_SECRET", "test-secret-plan-stores")

UTC = dt.timezone.utc
passed = failed = 0


def check(label, cond, info=None):
    global passed, failed
    passed += bool(cond)
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or info is None else f"  → {str(info)[:700]}"))


with mongomock.patch(servers=(("localhost", 27017),)):
    with contextlib.redirect_stdout(io.StringIO()):
        import server                      # noqa: F401
    import auth
    import httpx
    from features import copilot as K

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
        if store:
            h["X-FidClic-Store"] = store
        return h

    # ------------------------------------------------------------------ a shop with 3 stores, one with 1
    db.tenants.insert_many([
        {"id": "rt", "slug": "rt", "name": "Royal Test", "sector": "salon", "activity_key": "barbier", "plan": "vip",
         "is_active": True, "subscription_status": "active",
         "branches": [{"id": "lib", "name": "Liberté"}, {"id": "pal", "name": "Palissy"}, {"id": "mon", "name": "Monster"}]},
        {"id": "solo", "slug": "solo", "name": "Solo", "sector": "salon", "activity_key": "barbier", "plan": "vip",
         "is_active": True, "subscription_status": "active"},
    ])
    db.users.insert_many([
        {"email": "o@rt.fr", "role": "business_owner", "tenant_id": "rt", "active": True},
        {"email": "m@rt.fr", "role": "manager", "tenant_id": "rt", "active": True, "branch_ids": ["lib"]},
        {"email": "o@solo.fr", "role": "business_owner", "tenant_id": "solo", "active": True},
    ])
    n = 0
    for tid, store in (("rt", "lib"), ("rt", "pal"), ("rt", "mon"), ("solo", None)):
        for k in range(14):
            n += 1
            cid = f"{tid}-{store}-{k}"
            last = 70 if k < 8 else 9          # 8 inactive regulars, 6 one-timers
            visits = 4 if k < 8 else 1
            db.customers.insert_one({"id": cid, "tenant_id": tid, "name": f"Client {n}", "branch_id": store,
                                     "deleted_at": None, "visits": visits, "total_amount_paid": 25.0 * visits,
                                     "created_at": ago(400 if k < 8 else 10), "last_visit_date": ago(last),
                                     "birthday": (now + dt.timedelta(days=2)).strftime("%m-%d") if k == 0 else None})
            for v in range(visits):
                db.visits.insert_one({"id": f"v-{cid}-{v}", "tenant_id": tid, "customer_id": cid, "branch_id": store,
                                      "amount_paid": 25.0, "visit_time": ago(last + 21 * v)})
            db.push_subscriptions.insert_one({"tenant_id": tid, "customer_id": cid, "endpoint": f"https://push/{cid}",
                                              "subscription": {"endpoint": f"https://push/{cid}", "keys": {}}})
    home = {s: {c["id"] for c in db.customers.find({"tenant_id": "rt", "branch_id": s})} for s in ("lib", "pal", "mon")}

    # ------------------------------------------------------------------ indexes
    print("Index: one plan per store")
    db.copilot_plans.drop_indexes()
    db.copilot_plans.create_index("tenant_id", unique=True)          # what production has today
    K.init(db)
    idx = db.copilot_plans.index_information()
    check("the old « one plan per shop » unique index is gone", not any(
        v.get("unique") and [k for k, _ in v["key"]] == ["tenant_id"] for v in idx.values()), idx)
    check("one plan per shop AND store, unique", any(
        v.get("unique") and [k for k, _ in v["key"]] == ["tenant_id", "store"] for v in idx.values()), idx)

    # ------------------------------------------------------------------ the page, per store
    print("\nLa page montre le plan de l'établissement choisi")
    OL, OP = H("o@rt.fr", "business_owner", "rt", "lib"), H("o@rt.fr", "business_owner", "rt", "pal")
    pl = http("GET", "/api/owner/copilot/page", OL).json()["plan"]
    pp = http("GET", "/api/owner/copilot/page", OP).json()["plan"]
    check("Liberté: the plan is shown, with steps", pl.get("available") and len(pl.get("steps") or []) >= 2, pl)
    check("Palissy: its own plan too", pp.get("available") and len(pp.get("steps") or []) >= 2, pp)
    check("…two different plans (their own step ids)",
          not {s["id"] for s in pl["steps"]} & {s["id"] for s in pp["steps"]})
    docs = list(db.copilot_plans.find({"tenant_id": "rt"}, {"_id": 0, "store": 1}))
    check("one plan document per store opened", sorted(d.get("store") for d in docs) == ["lib", "pal"], docs)
    pa = http("GET", "/api/owner/copilot/page", H("o@rt.fr", "business_owner", "rt", "all")).json()["plan"]
    check("« all » on a multi-store shop: no plan, asks to choose a store",
          not pa.get("available") and "établissement" in (pa.get("note") or ""), pa)
    check("…and never sends to « Toutes les branches »", "Toutes les branches" not in (pa.get("note") or ""), pa)
    pm = http("GET", "/api/owner/copilot/page", H("m@rt.fr", "manager", "rt", "lib")).json()["plan"]
    check("a manager: no plan, told the owner runs it", not pm.get("available") and "propriétaire" in (pm.get("note") or ""), pm)

    # ------------------------------------------------------------------ prepare: drafts for that store only
    print("\n« Préparer les étapes » : brouillons pour ce store seulement")
    sent_before = db.push_notifications.count_documents({})
    r = http("POST", "/api/owner/copilot/plan/prepare", OL)
    check("prepares Liberté's steps", r.status_code == 200 and r.json().get("prepared", 0) >= 1, r.text)
    lib = db.copilot_plans.find_one({"tenant_id": "rt", "store": "lib"})
    drafts = [db.campaigns.find_one({"id": s["campaign_id"]}) for s in lib["steps"] if s.get("campaign_id")]
    check("each draft is Liberté's", drafts and all(d.get("store_ids") == ["lib"] for d in drafts),
          [d.get("store_ids") for d in drafts])
    check("…written to Liberté's clients only",
          all(set(d.get("recipient_ids") or []) <= home["lib"] for d in drafts),
          [len(set(d.get("recipient_ids") or []) - home["lib"]) for d in drafts])
    check("…and nothing is sent", db.push_notifications.count_documents({}) == sent_before)
    pal = db.copilot_plans.find_one({"tenant_id": "rt", "store": "pal"})
    check("Palissy's plan is untouched", not any(s.get("campaign_id") for s in pal["steps"]))

    # ------------------------------------------------------------------ approve: only from its store
    print("\nValider : seulement depuis son établissement")
    today = [s for s in lib["steps"] if s.get("campaign_id") and s["offset"] == 0]
    step = (today or [s for s in lib["steps"] if s.get("campaign_id")])[0]
    r = http("POST", f"/api/owner/copilot/plan/steps/{step['id']}/approve", OP)
    check("a Liberté step approved with Palissy selected → not found", r.status_code == 404, r.text)
    check("…its draft is still a draft", db.campaigns.find_one({"id": step["campaign_id"]})["status"] == "draft")
    r = http("POST", f"/api/owner/copilot/plan/steps/{step['id']}/approve", H("m@rt.fr", "manager", "rt", "lib"))
    check("a manager cannot approve", r.status_code in (401, 403), r.text)
    r = http("POST", f"/api/owner/copilot/plan/steps/{step['id']}/approve", OL)
    check("approved from Liberté", r.status_code == 200 and r.json()["status"] in ("sent", "scheduled"), r.text)
    if r.json().get("status") == "sent":
        got = {p["customer_id"] for p in db.push_notifications.find({"tenant_id": "rt"}, {"customer_id": 1})}
        check("…sent to Liberté's clients only", got and got <= home["lib"], got - home["lib"])
    r = http("POST", f"/api/owner/copilot/plan/steps/{step['id']}/approve", OL)
    check("…never twice", r.status_code == 409, r.text)

    # ------------------------------------------------------------------ edit / rebuild: that store's plan
    print("\nModifier / reconstruire : le plan de ce store")
    before = db.copilot_plans.find_one({"tenant_id": "rt", "store": "pal"})["steps"]
    r = http("POST", "/api/owner/copilot/plan/rebuild", OL)
    check("rebuild Liberté", r.status_code == 200, r.text)
    check("…Palissy's plan stays as it was", db.copilot_plans.find_one({"tenant_id": "rt", "store": "pal"})["steps"] == before)
    r = http("PUT", "/api/owner/copilot/plan", OP, json={"steps": [{"key": "analyse", "offset": 5}]})
    check("edit Palissy", r.status_code == 200, r.text)
    check("…only Palissy changed", [s["key"] for s in db.copilot_plans.find_one({"tenant_id": "rt", "store": "pal"})["steps"]]
          == ["analyse"] and len(db.copilot_plans.find_one({"tenant_id": "rt", "store": "lib"})["steps"]) > 1)
    r = http("POST", "/api/owner/copilot/plan/prepare", H("o@rt.fr", "business_owner", "rt", "all"))
    check("prepare with « all » on a multi-store shop → choose a store first", r.status_code == 400
          and "établissement" in r.json().get("detail", ""), r.text)

    # ------------------------------------------------------------------ the bell
    print("\nLa cloche nomme l'établissement")
    http("POST", "/api/owner/copilot/plan/rebuild", OP)
    http("POST", "/api/owner/copilot/plan/prepare", OP)
    alerts = K.pending_alerts("rt", now)
    check("prepared steps of every store reach the bell", any("Palissy" in a["title"] for a in alerts), alerts)
    check("…each names its store", all(("Liberté" in a["title"]) or ("Palissy" in a["title"]) for a in alerts), alerts)

    # ------------------------------------------------------------------ a single-store shop: as before
    print("\nUn seul établissement : comme avant")
    old = {"tenant_id": "solo", "start": now.date().isoformat(), "updated_at": now, "autopilot": False,
           "steps": [{"id": "old-step", "offset": 0, "key": "analyse", "kind": "analysis", "campaign_id": None}]}
    db.copilot_plans.insert_one(old)                      # a document from before: no « store »
    ps = http("GET", "/api/owner/copilot/page", H("o@solo.fr", "business_owner", "solo")).json()["plan"]
    check("the plan is shown", ps.get("available"), ps)
    check("…the old document is read as is (not rebuilt)", [s["id"] for s in ps["steps"]] == ["old-step"], ps.get("steps"))
    check("…still one document for that shop", db.copilot_plans.count_documents({"tenant_id": "solo"}) == 1)
    http("POST", "/api/owner/copilot/plan/rebuild", H("o@solo.fr", "business_owner", "solo"))
    solo = list(db.copilot_plans.find({"tenant_id": "solo"}, {"_id": 0, "store": 1}))
    check("rebuilt: still one document, now named « all »", solo == [{"store": "all"}], solo)

    # Two first loads at once: the second upsert meets the unique index. It
    # must read the plan the first one wrote, never fail the page.
    import pymongo.errors as PE
    real = K._db.copilot_plans.update_one
    calls = {"n": 0}

    def racing(q, u, upsert=False, **kw):
        calls["n"] += 1
        if upsert and calls["n"] == 1:
            real(q, u, upsert=True)                      # the other request won
            raise PE.DuplicateKeyError("E11000 duplicate key")
        return real(q, u, upsert=upsert, **kw)
    db.copilot_plans.delete_many({"tenant_id": "solo"})
    K._db.copilot_plans.update_one = racing
    try:
        r = http("GET", "/api/owner/copilot/page", H("o@solo.fr", "business_owner", "solo"))
    finally:
        K._db.copilot_plans.update_one = real
    check("a concurrent first load: the page still answers with the plan",
          r.status_code == 200 and r.json()["plan"].get("available"), r.text[:300])

    alerts = K.pending_alerts("solo", now)
    check("its bell has no store name to add", all("(" not in a["title"].split(":")[0] for a in alerts), alerts)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
