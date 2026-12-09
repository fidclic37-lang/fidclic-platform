"""
Copilote ↔ « Impact FidClic » (user, 2026-12-09, Royal Trim test): asked
« impact fidclic for the last month », the Copilote said it could not find
that figure — no tool read it, the help had no article on it — and answered
about campaigns instead. And « last month » said « du 1er novembre au 1er
décembre ».

    the Copilote reads CA FidClic itself: the same figure as Analyses, per
      source, the « attendus » apart, the period before, the rule in words
    the model is told every name the merchant uses for it
    the help explains it (« impact fidclic », « fidclic impact », « CA FidClic »)
    a period in English is understood like in French
    « le mois dernier » ends on its last day — never the 1st of the next month,
      and a visit at midnight on the 1st belongs to the new month (Paris, DST)
    read-only, this shop only, the role's permissions

    cd api && python3 tests/test_copilot_impact.py
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import io
import json
import os
import sys

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_SEED"] = "1"
os.environ.setdefault("JWT_SECRET", "test-secret-copilot-impact")

UTC = dt.timezone.utc
passed = failed = 0


def check(label, cond, info=None):
    global passed, failed
    passed += bool(cond)
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or info is None else f"  → {str(info)[:900]}"))


with mongomock.patch(servers=(("localhost", 27017),)):
    with contextlib.redirect_stdout(io.StringIO()):
        import server                      # noqa: F401 — boots the app + db
    import auth
    import httpx
    from services import measure_window as _MWT
    _MWT._since = dt.datetime(2000, 1, 1, tzinfo=UTC)
    from features import fidclic_impact as FI, analyses as A, copilot as K, copilot_tools as CT
    from features import store_scope as S, support_assistant as SA
    from services import llm

    db = server.db
    A.init(db); FI.init(db)

    now = dt.datetime(2026, 11, 5, 10, tzinfo=UTC)          # a Thursday, after the October DST change
    CT.NOW = lambda: now
    A._now = lambda: now
    ago = lambda d, h=0: now - dt.timedelta(days=d, hours=h)   # noqa: E731

    def T(email, role, tid):
        return type("TD", (), {"email": email, "role": role, "tenant_id": tid, "view_by": None, "view_only": False})()

    def tok(email, role, tid):
        return {"Authorization": "Bearer " + auth.create_access_token({"sub": email, "role": role, "tenant_id": tid})}

    def http(method, url, headers=None, **kw):
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers or {}, **kw)
        return asyncio.get_event_loop().run_until_complete(go())

    # ------------------------------------------------------------------ shops
    db.tenants.insert_many([
        {"id": "t1", "slug": "t1", "name": "Royal Test", "sector": "salon", "plan": "vip", "is_active": True,
         "subscription_status": "active"},
        {"id": "t2", "slug": "t2", "name": "Autre", "sector": "salon", "plan": "vip", "is_active": True,
         "subscription_status": "active"},
        {"id": "t3", "slug": "t3", "name": "Vide", "sector": "salon", "plan": "vip", "is_active": True,
         "subscription_status": "active"},
    ])
    db.users.insert_many([
        {"email": "o@t1.fr", "role": "business_owner", "tenant_id": "t1", "active": True},
        {"email": "s@t1.fr", "role": "staff", "tenant_id": "t1", "active": True},
        {"email": "o@t2.fr", "role": "business_owner", "tenant_id": "t2", "active": True},
    ])
    people = ["plain", "camp", "geo", "filleul", "reward", "x1"]
    for p in people:
        db.customers.insert_one({"id": p, "tenant_id": "t2" if p == "x1" else "t1", "name": p.title(), "visits": 3,
                                 "deleted_at": None, "created_at": ago(300), "last_visit_date": ago(1)})

    def visit(cid, d, amount, tid="t1", h=0, at=None):
        db.visits.insert_one({"id": f"v-{cid}-{d}-{h}-{amount}", "tenant_id": tid, "customer_id": cid,
                              "amount_paid": amount, "visit_time": at or ago(d, h)})

    def msg(cid, kind, d, tid="t1"):
        db.push_notifications.insert_one({"tenant_id": tid, "customer_id": cid, "type": kind,
                                          "title": "x", "body": "x", "sent_at": ago(d)})

    visit("plain", 2, 10.0)                                    # a plain scan: never FidClic
    msg("camp", "campaign", 5); visit("camp", 2, 20.0)         # Campagnes
    msg("geo", "proximity", 1); visit("geo", 0, 7.0, h=1)      # Géolocalisation
    db.referral_redemptions.insert_one({"tenant_id": "t1", "referrer_customer_id": "plain",
                                        "referee_customer_id": "filleul", "created_at": ago(250)})
    visit("filleul", 3, 37.0)                                  # Parrainage
    msg("reward", "reward_unlocked", 4); visit("reward", 2, 50.0)   # sent because of a visit: not counted
    msg("x1", "campaign", 4, tid="t2"); visit("x1", 2, 999.0, tid="t2")   # another shop
    # the period before (the 30 days before): one campaign visit
    msg("camp", "campaign", 40); visit("camp", 38, 15.0)

    OT, ST, XT = T("o@t1.fr", "business_owner", "t1"), T("s@t1.fr", "staff", "t1"), T("o@t2.fr", "business_owner", "t2")
    whole = S.resolve(OT, None)
    run = lambda name, args, tk=OT: CT.run(tk, None, S.resolve(tk, None), name, args, now)   # noqa: E731
    # the business's own data (the visit-days register is a cache any reader may fill)
    BUSINESS = ("tenants", "users", "customers", "visits", "campaigns", "push_notifications", "automations",
                "referral_redemptions", "rewards_redeemed", "copilot_chats")
    before = {c: db[c].count_documents({}) for c in BUSINESS}

    # ------------------------------------------------------------------ the tool
    print("Le Copilote lit l'Impact FidClic")
    check("a tool « impact_fidclic » exists, on the Analyses permission",
          "impact_fidclic" in CT.TOOLS and CT.TOOLS["impact_fidclic"].pages == ("analytics",))
    du, au = (now - dt.timedelta(days=29)).date().isoformat(), now.date().isoformat()
    r = run("impact_fidclic", {"du": du, "au": au})
    f = r.get("data") or {}
    check("it answers", r.get("ok"), r)
    page = A.analyses(tab="vue", days=30, date_from=du, date_to=au, token_data=OT)["data"]
    strip = {s["key"]: s for s in page["strip"]}
    check("CA FidClic = the figure Analyses shows for the same dates",
          f.get("ca_fidclic_eur") == strip["fidclic"]["value"] == 64.0, (f.get("ca_fidclic_eur"), strip["fidclic"]["value"]))
    check("…and how many visits it is", f.get("visites_fidclic") == 3, f)
    srcs = {s["source"]: s for s in f.get("par_source") or []}
    check("per source, in the page's words", srcs.get("Campagnes", {}).get("ca_eur") == 20.0
          and srcs.get("Géolocalisation", {}).get("ca_eur") == 7.0 and srcs.get("Parrainage", {}).get("ca_eur") == 37.0, srcs)
    check("…sources with nothing are left out", "Offres" not in srcs and "Automatisations" not in srcs, srcs)
    check("…and they add up to the total", round(sum(s["ca_eur"] for s in srcs.values()), 2) == f.get("ca_fidclic_eur"))
    check("the shop's whole revenue and FidClic's share of it",
          f.get("ca_total_eur") == 124.0 and f.get("part_du_ca_pct") == 52, (f.get("ca_total_eur"), f.get("part_du_ca_pct")))
    check("the period before, to compare", (f.get("periode_precedente") or {}).get("ca_fidclic_eur") == 15.0, f.get("periode_precedente"))
    check("the « attendus de toute façon » are given apart", isinstance(f.get("attendus_de_toute_facon"), dict), f)
    regle = f.get("regle") or ""
    check("the rule in words: what counts, what never does",
          "parrainage" in regle.lower() and "simple scan" in regle.lower() and "visite" in regle.lower(), regle)
    check("the source line names it and opens Analyses",
          r.get("source", {}).get("to") == "/dashboard/analytics" and r["source"]["label"].startswith("Impact FidClic"), r.get("source"))
    check("its dates are the dates asked", f.get("du") == du and f.get("au") == au, (f.get("du"), f.get("au")))
    check("never another shop's money", "999" not in json.dumps(r))
    x = run("impact_fidclic", {"du": du, "au": au}, tk=XT)
    check("the other shop sees its own (a campaign visit: 999 €)", x["ok"] and x["data"]["ca_fidclic_eur"] == 999.0, x)
    e = CT.run(T("o@t3.fr", "business_owner", "t3"), None, S.resolve(T("o@t3.fr", "business_owner", "t3"), None),
               "impact_fidclic", {"periode": "mois dernier"}, now)
    check("a shop with nothing yet: 0 €, no crash", e["ok"] and e["data"]["ca_fidclic_eur"] == 0
          and e["data"]["visites_fidclic"] == 0 and e["data"]["part_du_ca_pct"] == 0, e)
    s = run("impact_fidclic", {"du": du, "au": au}, tk=ST)
    check("a role without Analyses is refused", not s["ok"] and "droit" in s.get("erreur", ""), s)
    check("…and is not offered the tool", "impact_fidclic" not in CT.available(ST))
    check("the owner is offered it", "impact_fidclic" in CT.available(OT))
    check("bad dates → an error the model reads", not run("impact_fidclic", {"du": "hier soir"})["ok"])
    after = {c: db[c].count_documents({}) for c in BUSINESS}
    check("reading writes nothing", before == after, {k: (before.get(k), v) for k, v in after.items() if before.get(k) != v})

    # ------------------------------------------------------------------ the model is told
    print("\nLe modèle connaît tous ses noms")
    rules = CT.rules_text(CT.available(OT))
    check("the tool is in the list the owner's model reads", "- impact_fidclic :" in rules)
    doc = CT.TOOLS["impact_fidclic"].doc.lower()
    check("its names: Impact FidClic, CA FidClic, fidclic impact",
          "impact fidclic" in doc and "ca fidclic" in doc and "fidclic impact" in doc, doc)
    check("the model is told to keep the merchant's words as written",
          "tels quels" in K._SYSTEM, K._SYSTEM[-300:])

    # ------------------------------------------------------------------ the help
    print("\nL'aide explique l'Impact FidClic")
    for q in ("impact fidclic", "fidclic impact", "c'est quoi le CA FidClic ?", "Impact FidClic comment c'est calculé"):
        hits = SA.search_kb(q, 2)
        check(f"« {q} » → the article on it", hits and hits[0]["id"] == "impact-fidclic", [h["id"] for h in hits])
    art = next(a for a in SA.KB if a["id"] == "impact-fidclic")
    check("…it says how it is counted and where to see it",
          "parrainage" in art["body"].lower() and "analyses" in art["body"].lower()
          and art["link"]["to"] == "/dashboard/analytics", art)

    # ------------------------------------------------------------------ periods in English
    print("\nUne période en anglais, comme en français")
    cases = [("tell me impact fidclic for me the last month", "le mois dernier"),
             ("previous month please", "le mois dernier"),
             ("what about this month", "ce mois-ci"),
             ("last week", "la semaine dernière"),
             ("this week", "cette semaine"),
             ("yesterday", "hier"),
             ("the day before yesterday", "avant-hier"),
             ("last 7 days", "les 7 derniers jours"),
             ("past 2 weeks", "les 2 dernières semaines"),
             ("last 3 months", "les 3 derniers mois"),
             ("le mois dernier", "le mois dernier"),
             ("Bonjour", "les 30 derniers jours")]
    for words, label in cases:
        got = K.period_of(words, now)["label"]
        check(f"« {words} » → {label}", got == label, got)

    # ------------------------------------------------------------------ a period longer than what is read
    print("\nUne période plus longue que 2 ans dit ce qui est lu")
    for words, label, days in (("last 999 years", "les 2 dernières années (2 ans au plus)", 730),
                               ("mes chiffres des 5 dernières années", "les 2 dernières années (2 ans au plus)", 730),
                               ("les 30 derniers mois", "les 2 dernières années (2 ans au plus)", 730),
                               ("2 ans", "les 2 dernières années", 730),
                               ("1 an", "la dernière année", 365),
                               ("3 years", "les 2 dernières années (2 ans au plus)", 730),
                               ("104 semaines", "les 104 dernières semaines", 728),
                               ("0 jours", "le dernier jour", 1)):
        per = K.period_of(words, now)
        # Paris days, today the last one — the days Analyses reads (2026-12-09)
        days_read = (per["end"].astimezone(K.PARIS).date() - per["start"].astimezone(K.PARIS).date()).days + 1
        got = (per["label"], days_read)
        check(f"« {words} » → {label}, {days} days read", got == (label, days), got)

    # ------------------------------------------------------------------ month edges (Paris, DST)
    print("\n« Le mois dernier » finit le dernier jour du mois")
    P = dt.timezone(dt.timedelta(hours=1))          # Paris in winter (after 25 Oct 2026)
    PS = dt.timezone(dt.timedelta(hours=2))         # Paris in summer (before)
    db.tenants.insert_one({"id": "t4", "slug": "t4", "name": "Bords", "plan": "vip", "is_active": True})
    db.customers.insert_one({"id": "e1", "tenant_id": "t4", "name": "Edge", "created_at": ago(300), "deleted_at": None})
    visit("e1", 0, 1.0, tid="t4", at=dt.datetime(2026, 10, 1, 0, 30, tzinfo=PS))     # 1 Oct 00:30, summer time: in
    visit("e1", 0, 2.0, tid="t4", at=dt.datetime(2026, 10, 31, 23, 30, tzinfo=P))    # 31 Oct 23:30, winter time: in
    visit("e1", 0, 4.0, tid="t4", at=dt.datetime(2026, 11, 1, 0, 0, tzinfo=P))       # midnight, 1 Nov: November
    visit("e1", 0, 8.0, tid="t4", at=dt.datetime(2026, 9, 30, 23, 30, tzinfo=PS))    # 30 Sep: the month before
    ET = T("o@t4.fr", "business_owner", "t4")
    r = CT.run(ET, None, S.resolve(ET, None), "chiffres", {"periode": "mois dernier"}, now)
    f = r.get("data") or {}
    check("« mois dernier » on 5 November: du 2026-10-01 au 2026-10-31", f.get("du") == "2026-10-01" and f.get("au") == "2026-10-31",
          (f.get("du"), f.get("au")))
    check("…both edges of October in, midnight on 1 November out", f.get("chiffre_affaires_eur") == 3.0, f)
    check("…the month before is September, whole", (f.get("periode_precedente") or {}).get("chiffre_affaires_eur") == 8.0, f)
    r = CT.run(ET, None, S.resolve(ET, None), "chiffres", {"periode": "last month"}, now)
    check("« last month » gives the same", (r.get("data") or {}).get("au") == "2026-10-31"
          and r["data"]["chiffre_affaires_eur"] == 3.0, r.get("data"))
    r = CT.run(ET, None, S.resolve(ET, None), "chiffres", {"periode": "hier"}, now)
    check("« hier » ends the same day too", (r.get("data") or {}).get("du") == (r.get("data") or {}).get("au") == "2026-11-04",
          r.get("data"))

    # ------------------------------------------------------------------ through the chat
    print("\nPar le chat (HTTP + base)")
    seen, script = [], []

    def model(system, user):
        seen.append({"system": system, "user": user})
        if "FAITS_DURABLES" in system or "RESUME_CONVERSATION" in system:
            return "[]"
        return script.pop(0) if script else '{"reponse": "fin"}'
    llm._force_complete = model
    K._now = lambda: now
    asked = "tell me impact fidclic for me the last month"
    script[:] = ['{"outils": [{"nom": "impact_fidclic", "args": {"periode": "last month"}}]}',
                 '{"reponse": "Le mois dernier, FidClic vous a rapporté 15 €."}']
    r = http("POST", "/api/owner/copilot/chat", tok("o@t1.fr", "business_owner", "t1"), json={"message": asked})
    out = r.json()
    check("the chat reads Impact FidClic and answers", r.status_code == 200 and "FidClic vous a rapporté" in out.get("reply", ""), out)
    check("« J'ai consulté : Impact FidClic (le mois dernier) », linked to Analyses",
          out.get("sources") == [{"label": "Impact FidClic (le mois dernier)", "to": "/dashboard/analytics"}], out.get("sources"))
    check("the model got the merchant's words exactly as typed", any(asked in s["user"] for s in seen), [s["user"][-200:] for s in seen])
    check("the second round carries the figure", any("ca_fidclic_eur" in s["user"] for s in seen))
    hist = http("GET", "/api/owner/copilot/chat", tok("o@t1.fr", "business_owner", "t1")).json()["messages"]
    mine = [m for m in hist if m.get("role") == "user"]
    check("the history keeps the question exactly as typed", mine and mine[-1]["text"] == asked, mine[-1:] if mine else hist)
    llm._force_complete = None

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
