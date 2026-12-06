"""
No platform day cap (user, 2026-12-05; « active shops × € » went on 12-02,
the fixed 20 € on 12-05). Each shop at most 15 € a day, its own; the super
admin's « Arrêt d'urgence » stops every call. Active shops are still
counted, for the page only.

Run: cd api && /usr/local/bin/python3 tests/test_ai_cap.py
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
os.environ.setdefault("JWT_SECRET", "test-secret-ai-cap")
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
    clock = [dt.datetime(2026, 11, 10, 9, 0, tzinfo=UTC)]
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

    def shops(n_active, n_trial=0, extra=()):
        db.tenants.delete_many({})
        rows = [{"id": f"a{i}", "name": f"A{i}", "plan": "gold", "subscription_status": "active", "is_active": True} for i in range(n_active)]
        rows += [{"id": f"t{i}", "name": f"T{i}", "plan": "vip", "subscription_status": "trialing", "is_active": True,
                  "trial_ends_at": clock[0] + dt.timedelta(days=10)} for i in range(n_trial)]
        if rows or extra:
            db.tenants.insert_many(rows + list(extra))
        AM._ACTIVE.clear()

    def reset(**settings):
        for c in ("ai_calls", "ai_spend", "ai_cache", "ai_blocks", "ai_rate", "platform_alerts"):
            db[c].delete_many({})
        db.platform_settings.delete_many({"key": "ai_meter"})
        if settings:
            db.platform_settings.insert_one({"key": "ai_meter", **settings})
        AM._ACTIVE.clear()

    print("Pas de plafond plateforme, quel que soit le nombre de commerces")
    reset()
    shops(0)
    check("no shop: no platform cap", AM.global_cap() == math.inf, AM.global_cap())
    shops(100, 15)
    check("115 shops: still none — fake trials change nothing", AM.global_cap() == math.inf, AM.global_cap())
    shops(12, 0, [{"id": "r", "subscription_status": "active", "is_active": True, "resiliated_at": clock[0]},
                  {"id": "u", "subscription_status": "past_due", "is_active": True},
                  {"id": "s", "subscription_status": "active", "is_active": True, "suspended_at": clock[0]},
                  {"id": "x", "subscription_status": "active", "is_active": False},
                  {"id": "e", "subscription_status": "trialing", "is_active": True, "trial_ends_at": clock[0] - dt.timedelta(days=1)},
                  {"id": "c", "subscription_status": "canceled", "is_active": True}])
    check("résiliés, unpaid, suspended, switched off, expired trials and cancelled ones do not count", AM.active_shops() == 12, AM.active_shops())

    print("Les commerces actifs restent comptés (pour la page), toutes les 10 minutes")
    shops(20)
    check("20 shops counted", AM.active_shops() == 20)
    db.tenants.insert_many([{"id": f"n{i}", "subscription_status": "active", "is_active": True} for i in range(10)])
    check("10 new shops: same count within 10 minutes", AM.active_shops() == 20)
    clock[0] += dt.timedelta(minutes=11)
    check("…counted after 10 minutes", AM.active_shops() == 30, AM.active_shops())
    clock[0] = dt.datetime(2026, 11, 10, 9, 0, tzinfo=UTC)

    print("Un commerce : 15 € par jour, le sien")
    reset()
    shops(100)
    check("the shop's day limit is 15 €", AM._shop_day_cap() == 15.0)
    db.tenants.update_one({"id": "a1"}, {"$set": {"ai_budget_eur": 300.0}})   # a big month: the day is what stops it
    db.ai_spend.insert_one({"_id": AM.key_day("a1"), "eur": 14.999})
    with AM.scope(tenant_id="a1", feature="support"):
        check("past 15 € today: this shop is refused", llm.complete("s", "u") is None and AM.blocked_reason() == "shop_day")
    with AM.scope(tenant_id="a2", feature="support"):
        check("…another shop answers", llm.complete("s", "u") == "Bonjour à vous")
    reset(shop_day_eur=0.5)
    check("the super admin's number is used", AM._shop_day_cap() == 0.5)
    reset(global_day_eur=1.0)
    check("an old stored platform cap no longer lowers it", AM._shop_day_cap() == 15.0)

    print("Plus de plafond qui arrête tout le monde")
    reset()
    shops(10)
    db.ai_spend.insert_one({"_id": AM.key_day(None), "eur": 19.999})
    with AM.scope(tenant_id="a2", feature="support"):
        check("20 € spent by the platform today: still answers", llm.complete("s", "u") == "Bonjour à vous")
    check("…no alert", db.platform_alerts.count_documents({"kind": "ai_global"}) == 0)

    print("Le super admin")
    reset(global_day_eur=0)
    shops(50)
    with AM.scope(tenant_id="a1", feature="support"):
        check("0 €: every call stopped (the emergency switch)", llm.complete("s", "u") is None and AM.blocked_reason() == "global")
    check("…its alert says « Arrêt d'urgence »", "Arrêt d'urgence" in (db.platform_alerts.find_one({"kind": "ai_global"}) or {}).get("text", ""),
          db.platform_alerts.find_one({"kind": "ai_global"}))
    reset()
    shops(30)
    d = http("GET", "/api/admin/ai/costs", BOSS).json()
    check("the page says: not stopped, 30 shops counted", d["summary"]["ai_stopped"] is False and d["summary"]["active_shops"] == 30,
          d["summary"])
    check("…and no platform cap nor « auto » knobs any more", "global_day_eur" not in d["settings"]
          and not any(k in d["settings"] for k in ("cap_mode", "per_shop_eur", "cap_min_eur", "cap_max_eur")), d["settings"])
    r = http("PUT", "/api/admin/ai/costs/settings", BOSS, json={"ai_stopped": True})
    check("the super admin stops every call", r.status_code == 200 and AM.global_cap() == 0.0, r.text[:200])
    check("audited", db.audit_logs.find_one({"action": "ai_meter.settings", "meta.ai_stopped": True}))
    for bad in ({"global_day_eur": -1}, {"global_day_eur": 5000}, {"shop_day_eur": -2}, {"ai_stopped": {"$gt": 0}}, {"ai_stopped": "oui"}):
        r = http("PUT", "/api/admin/ai/costs/settings", BOSS, json=bad)
        check(f"refused: {bad}", r.status_code == 422, r.status_code)
    PA._cache.clear()
    http("PUT", "/api/admin/ai/costs/settings", BOSS, json={"ai_stopped": False})
    r = http("PUT", "/api/admin/ai/costs/settings", READER, json={"ai_stopped": True})
    check("a team member with « Voir » only cannot change it", r.status_code == 403 and AM.global_cap() == math.inf)
    check("nobody: refused", http("PUT", "/api/admin/ai/costs/settings", {}, json={"global_day_eur": 1}).status_code in (401, 403))

    print()
    print(f"{passed} passed, {failed} failed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
