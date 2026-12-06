"""
AI spend for 100 shops (user, 2026-12-05):
- no platform day cap any more (the fixed 20 €/day of #543 is gone);
- each shop at most 15 € a day (shop_day_eur), the super admin may change it;
- the month budgets by plan stay (5 / 10 / 25 €, trial 5 €);
- « Arrêt d'urgence »: the super admin stops every AI call at once, and
  starts them again. An emergency already switched on (stored 0 €) stays on.
- once, at the first start after the deploy: a stored shop day goes to 15 €
  and a stored platform cap is removed (never an emergency stop already on).

Run: cd api && python3 tests/test_ai_shop_day_15.py
"""
import asyncio
import contextlib
import datetime as dt
import io
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-ai-shop-15")
os.environ.setdefault("DISABLE_SEED", "1")
os.environ["ANTHROPIC_API_KEY"] = "test-key"
for _k in ("LLM_PROVIDER", "LLM_MODEL", "GROQ_API_KEY", "NVIDIA_API_KEY"):
    os.environ.pop(_k, None)
passed = failed = 0
UTC = dt.timezone.utc


def check(label, cond, show=None):
    global passed, failed
    cond = bool(cond)
    if not cond and show is not None:
        print("    →", str(show)[:400])
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        import server
    import auth
    import httpx
    from features import ai_meter as AM, platform_access as PA
    from services import llm, mailer

    db = server.db
    mailer.send = lambda *a, **k: {"sent": True}
    clock = [dt.datetime(2026, 12, 10, 9, 0, tzinfo=UTC)]
    AM._now = lambda: clock[0]
    AM._send = lambda url, headers, body, timeout: (200, {"content": [{"type": "text", "text": "Bonjour à vous"}],
                                                          "usage": {"input_tokens": 100, "output_tokens": 50}})

    def http(method, url, headers=None, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    db.users.insert_many([{"email": "boss@fidclic.com", "role": "super_admin", "active": True},
                          {"email": "read@fidclic.com", "role": "fidclic_team", "platform_role": "ai_read", "active": True}])
    db.platform_roles.insert_one({"id": "ai_read", "name": "IA lecture", "perms": {"ai": {"view": True, "edit": False}}})
    BOSS = {"Authorization": "Bearer " + auth.create_access_token({"sub": "boss@fidclic.com", "role": "super_admin", "tenant_id": None})}
    READER = {"Authorization": "Bearer " + auth.create_access_token({"sub": "read@fidclic.com", "role": "fidclic_team", "tenant_id": None})}
    db.tenants.delete_many({})
    db.tenants.insert_many([{"id": f"v{i}", "name": f"V{i}", "plan": "vip", "subscription_status": "active", "is_active": True}
                            for i in range(100)]
                           + [{"id": "s1", "name": "S1", "plan": "silver", "subscription_status": "active", "is_active": True}])

    def reset(**stored):
        for c in ("ai_calls", "ai_spend", "ai_cache", "ai_blocks", "ai_rate", "platform_alerts"):
            db[c].delete_many({})
        db.platform_settings.delete_many({"key": {"$in": ["ai_meter", AM.MIGRATION_KEY]}})
        if stored:
            db.platform_settings.insert_one({"key": "ai_meter", **stored})
        AM._ACTIVE.clear()

    last = {}

    def ask(tid, feature="support", user=None):
        with AM.scope(tenant_id=tid, feature=feature, user=user):
            out = llm.complete("s", "u")
            last["why"] = AM.blocked_reason()
            return out

    AM_blocked = lambda: last.get("why")   # noqa: E731 — the refusal of the last ask()

    print("Plus de plafond plateforme")
    reset()
    check("no platform cap by default", AM.global_cap() == math.inf, AM.global_cap())
    db.ai_spend.insert_one({"_id": AM.key_day(None), "eur": 1000.0})
    check("1 000 € spent on the platform today: a shop still answers", ask("v1") == "Bonjour à vous", AM_blocked())
    check("…the platform is not « paused »", AM.state("v1")["blocked"] is None, AM.state("v1"))
    check("…no « plafond plateforme » alert", db.platform_alerts.count_documents({"kind": "ai_global"}) == 0)
    reset(global_day_eur=20.0)
    check("an old stored 20 € platform cap is no longer read", AM.global_cap() == math.inf, AM.global_cap())

    print("Un commerce : 15 € par jour")
    reset()
    check("the shop's day limit is 15 €", AM._shop_day_cap() == 15.0, AM._shop_day_cap())
    # With its plan's 25 € month, the spike guard (20 % of the month = 5 €) stops a
    # shop first; the 15 € day bites when the super admin gave it a bigger month.
    db.tenants.update_one({"id": "v1"}, {"$set": {"ai_budget_eur": 200.0}})
    db.ai_spend.insert_one({"_id": AM.key_day("v1"), "eur": 14.999})
    r1 = ask("v1"); check("past 15 € today: this shop waits for tomorrow", r1 is None and AM_blocked() == "shop_day", (r1, AM_blocked()))
    db.tenants.update_one({"id": "v2"}, {"$set": {"ai_budget_eur": 200.0}})
    db.ai_spend.insert_one({"_id": AM.key_day("v2"), "eur": 9.0})
    check("…another one at 9 € today still answers (the old 2 € day is gone)", ask("v2") == "Bonjour à vous", AM_blocked())
    db.tenants.update_one({"id": "v2"}, {"$unset": {"ai_budget_eur": ""}})
    db.ai_spend.delete_many({"_id": AM.key_day("v2")})
    check("…another shop answers", ask("v2") == "Bonjour à vous")
    clock[0] += dt.timedelta(days=1)
    check("…and the next day it answers again", ask("v1") == "Bonjour à vous")
    db.tenants.update_one({"id": "v1"}, {"$unset": {"ai_budget_eur": ""}})
    clock[0] = dt.datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    reset(shop_day_eur=8.0)
    check("the super admin's own number is used", AM._shop_day_cap() == 8.0)

    print("Le budget du mois reste")
    reset()
    check("plan budgets 5 / 10 / 25 € unchanged", AM.settings()["plan_budgets"] == {"silver": 5.0, "gold": 10.0, "vip": 25.0, "franchise": 25.0})
    db.ai_spend.insert_one({"_id": AM.key_month("s1"), "eur": 5.0})
    check("Starter at 5 € this month: refused, « budget » (before the 15 € day)", ask("s1") is None and AM_blocked() == "budget",
          AM_blocked())

    print("Arrêt d'urgence")
    reset()
    r = http("PUT", "/api/admin/ai/costs/settings", BOSS, json={"ai_stopped": True})
    check("the super admin switches it on", r.status_code == 200, r.text[:200])
    check("…every shop stopped at once", ask("v1") is None and AM_blocked() == "global")
    check("…his own assistant too", ask(None, feature="admin_ai", user="boss@fidclic.com") is None)
    check("…audited", db.audit_logs.find_one({"action": "ai_meter.settings", "meta.ai_stopped": True}))
    d = http("GET", "/api/admin/ai/costs", BOSS).json()
    check("the page says it is stopped", d["summary"].get("ai_stopped") is True and d["summary"]["paused"] is True, d["summary"])
    r = http("PUT", "/api/admin/ai/costs/settings", BOSS, json={"ai_stopped": False})
    check("switched off: answers again", r.status_code == 200 and ask("v1") == "Bonjour à vous", AM_blocked())
    check("…nothing left stored that stops it", (db.platform_settings.find_one({"key": "ai_meter"}) or {}).get("global_day_eur") is None)
    reset(global_day_eur=0)
    check("an emergency stop stored before this change (0 €) stays on", ask("v1") is None and AM_blocked() == "global")

    print("Ce que le super admin peut écrire")
    reset()
    r = http("PUT", "/api/admin/ai/costs/settings", BOSS, json={"global_day_eur": 50, "shop_day_eur": 15})
    check("a page opened before the deploy sends a 50 € cap: saved, no cap comes back",
          r.status_code == 200 and AM.global_cap() == math.inf and "global_day_eur" not in (db.platform_settings.find_one({"key": "ai_meter"}) or {}))
    r = http("PUT", "/api/admin/ai/costs/settings", BOSS, json={"global_day_eur": 0})
    check("…and its « 0 » is the emergency stop", r.status_code == 200 and AM.ai_stopped())
    http("PUT", "/api/admin/ai/costs/settings", BOSS, json={"ai_stopped": False})
    for bad in ({"global_day_eur": -1}, {"shop_day_eur": -1}, {"shop_day_eur": 5000}, {"ai_stopped": {"$ne": 1}}):
        r = http("PUT", "/api/admin/ai/costs/settings", BOSS, json=bad)
        check(f"refused: {bad}", r.status_code == 422, r.status_code)
    r = http("PUT", "/api/admin/ai/costs/settings", BOSS, json={"shop_day_eur": 12})
    check("shop day set to 12 €", r.status_code == 200 and AM._shop_day_cap() == 12.0)
    PA._cache.clear()
    r = http("PUT", "/api/admin/ai/costs/settings", READER, json={"ai_stopped": True})
    check("a team member with « Voir » only cannot stop the AI", r.status_code == 403 and ask("v1") == "Bonjour à vous")
    check("nobody: refused", http("PUT", "/api/admin/ai/costs/settings", {}, json={"ai_stopped": True}).status_code in (401, 403))
    d = http("GET", "/api/admin/ai/costs", BOSS).json()
    check("the page: no platform cap in the settings, the shop day there",
          "global_day_eur" not in d["settings"] and d["settings"]["shop_day_eur"] == 12.0 and d["summary"].get("ai_stopped") is False,
          (d["settings"], d["summary"]))

    print("Une fois, au premier démarrage")
    reset(shop_day_eur=2.0, global_day_eur=20.0)
    AM.migrate_once()
    doc = db.platform_settings.find_one({"key": "ai_meter"}) or {}
    check("stored 2 € shop day → 15 €", doc.get("shop_day_eur") == 15.0, doc)
    check("stored 20 € platform cap → removed", "global_day_eur" not in doc, doc)
    db.platform_settings.update_one({"key": "ai_meter"}, {"$set": {"shop_day_eur": 9.0}})
    AM.migrate_once()
    check("run again after the super admin set 9 €: his 9 € stays", (db.platform_settings.find_one({"key": "ai_meter"}) or {}).get("shop_day_eur") == 9.0)
    reset(shop_day_eur=2.0, global_day_eur=0)
    AM.migrate_once()
    doc = db.platform_settings.find_one({"key": "ai_meter"}) or {}
    check("an emergency stop on at deploy time stays on", doc.get("global_day_eur") == 0 and doc.get("shop_day_eur") == 15.0, doc)
    reset()
    AM.migrate_once()
    check("nothing stored: nothing written but the marker", db.platform_settings.find_one({"key": "ai_meter"}) is None
          and db.platform_settings.find_one({"key": AM.MIGRATION_KEY}) is not None)

    print()
    print(f"{passed} passed, {failed} failed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
