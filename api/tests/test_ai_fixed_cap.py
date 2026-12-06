"""
The platform's daily AI cap: the « active shops × 2 € » mode went on
2026-12-02 (fake trials inflated it), the fixed 20 €/day on 2026-12-05 (each
shop has its own 15 € day and its month). Left: « Arrêt d'urgence », every
call stopped, applied on the very next call. The cap, the plan budgets and one shop's own limit are the
super admin's alone: a team member with « FidClic AI › Modifier » may still
READ the page, but no longer change what the platform may spend.

Run: cd api && python3 tests/test_ai_fixed_cap.py
"""
import asyncio
import math
import contextlib
import datetime as dt
import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-ai-fixed")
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
    from features import ai_meter as AM

    db = server.db
    clock = [dt.datetime(2026, 12, 2, 9, 0, tzinfo=UTC)]
    AM._now = lambda: clock[0]

    def http(method, url, headers=None, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    db.users.insert_many([
        {"email": "boss@fidclic.com", "role": "super_admin", "active": True},
        {"email": "edit@fidclic.com", "role": "fidclic_team", "platform_role": "ai_edit", "active": True},
        {"email": "read@fidclic.com", "role": "fidclic_team", "platform_role": "ai_read", "active": True}])
    db.platform_roles.insert_many([
        {"id": "ai_edit", "name": "IA édition", "perms": {"ai": {"view": True, "edit": True}}},
        {"id": "ai_read", "name": "IA lecture", "perms": {"ai": {"view": True, "edit": False}}}])
    BOSS = {"Authorization": "Bearer " + auth.create_access_token({"sub": "boss@fidclic.com", "role": "super_admin", "tenant_id": None})}
    EDIT = {"Authorization": "Bearer " + auth.create_access_token({"sub": "edit@fidclic.com", "role": "fidclic_team", "tenant_id": None})}
    READER = {"Authorization": "Bearer " + auth.create_access_token({"sub": "read@fidclic.com", "role": "fidclic_team", "tenant_id": None})}

    def reset(**settings):
        db.platform_settings.delete_many({"key": "ai_meter"})
        if settings:
            db.platform_settings.insert_one({"key": "ai_meter", **settings})
        AM._ACTIVE.clear()

    print("Plus de plafond plateforme (2026-12-05) : ni fixe, ni « auto »")
    reset()
    db.tenants.delete_many({})
    db.tenants.insert_many([{"id": f"a{i}", "name": f"A{i}", "plan": "gold", "subscription_status": "active",
                             "is_active": True, "created_at": clock[0]} for i in range(50)])
    AM._ACTIVE.clear()
    check("50 commerces actifs : pas de plafond plateforme", AM.global_cap() == math.inf, AM.global_cap())
    reset(cap_mode="auto", per_shop_eur=4.0, cap_min_eur=30.0, cap_max_eur=300.0)
    check("un vieux réglage « auto » stocké ne compte pas", AM.global_cap() == math.inf, AM.global_cap())
    reset(cap_mode="auto", per_shop_eur=4.0, global_day_eur=35.0)
    check("…ni un vieux plafond fixe (35 €)", AM.global_cap() == math.inf, AM.global_cap())

    print("\nL'arrêt d'urgence, appliqué au prochain appel")
    reset()
    r = http("PUT", "/api/admin/ai/costs/settings", BOSS, json={"ai_stopped": True})
    check("le super admin arrête toute l'IA", r.status_code == 200, r.text)
    check("…appliqué tout de suite", AM.global_cap() == 0.0, AM.global_cap())
    check("…audité", db.audit_logs.find_one({"action": "ai_meter.settings", "meta.ai_stopped": True}))
    r = http("PUT", "/api/admin/ai/costs/settings", BOSS, json={"ai_stopped": False})
    check("…et la relance", r.status_code == 200 and AM.global_cap() == math.inf)
    r = http("PUT", "/api/admin/ai/costs/settings", BOSS,
             json={"shop_day_eur": 15, "cap_mode": "auto", "per_shop_eur": 9, "cap_min_eur": 1, "cap_max_eur": 999})
    s = r.json().get("settings") or {}
    check("un vieux client qui envoie les champs « auto » ne casse rien (ignorés)",
          r.status_code == 200 and AM.global_cap() == math.inf
          and not any(k in s for k in ("cap_mode", "per_shop_eur", "cap_min_eur", "cap_max_eur")), s)

    print("\nLa page")
    r = http("GET", "/api/admin/ai/costs", BOSS)
    d = r.json()
    check("la page dit si l'IA est arrêtée et compte encore les commerces actifs",
          r.status_code == 200 and d["summary"]["ai_stopped"] is False and d["summary"]["active_shops"] == 50, d.get("summary"))
    check("…et ses réglages n'ont plus de plafond plateforme ni de boutons « auto »",
          "global_day_eur" not in d["settings"] and not any(k in d["settings"] for k in ("cap_mode", "per_shop_eur", "cap_min_eur", "cap_max_eur")),
          d["settings"])

    print("\nRéservé au Super Admin (l'équipe lit, ne règle plus)")
    r = http("PUT", "/api/admin/ai/costs/settings", EDIT, json={"ai_stopped": True})
    check("« FidClic AI › Modifier » ne suffit pas pour l'arrêt d'urgence", r.status_code == 403 and "Super Admin" in r.text, r.text)
    check("…et rien n'a bougé", AM.global_cap() == math.inf)
    r = http("PUT", "/api/admin/ai/costs/shops/a1", EDIT, json={"budget_eur": 900})
    check("…ni pour le budget d'un commerce", r.status_code == 403, r.text)
    check("…et pas de trace d'audit pour un refus", not db.audit_logs.find_one({"meta.budget_eur": 900}))
    r = http("GET", "/api/admin/ai/costs", EDIT)
    check("lecture de la page : l'équipe voit toujours", r.status_code == 200)
    check("…et la page lui dit qu'il ne règle pas (can_edit)", r.json().get("can_edit") is False)
    check("le super admin, lui, règle (can_edit)", http("GET", "/api/admin/ai/costs", BOSS).json().get("can_edit") is True)
    check("le lecteur aussi", http("GET", "/api/admin/ai/costs", READER).status_code == 200)
    check("le lecteur ne règle rien", http("PUT", "/api/admin/ai/costs/settings", READER, json={"ai_stopped": True}).status_code == 403)
    check("sans login : refusé", http("PUT", "/api/admin/ai/costs/settings", json={"ai_stopped": True}).status_code in (401, 403))
    r = http("POST", "/api/admin/ai/costs/shops/a1/release", EDIT)
    check("relancer un commerce bloqué (spike) reste un geste d'équipe", r.status_code == 200, r.text)

    print("\nLe budget d'un commerce, par le super admin")
    r = http("PUT", "/api/admin/ai/costs/shops/a1", BOSS, json={"budget_eur": 3})
    check("3 € posés sur a1", r.status_code == 200 and AM.limit_for("a1") == 3.0, r.text)
    r = http("PUT", "/api/admin/ai/costs/shops/a1", BOSS, json={"budget_eur": None})
    check("retiré : le plan reprend la main (gold = 10 €)", r.status_code == 200 and AM.limit_for("a1") == 10.0, AM.limit_for("a1"))
    check("commerce inconnu → 404", http("PUT", "/api/admin/ai/costs/shops/nope", BOSS, json={"budget_eur": 3}).status_code == 404)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
