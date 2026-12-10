"""
Anniversaires « du … au … » (user, 2026-12-10): FidClic IA said « 25 anniversaires
dans les 7 jours » and its link opened the whole month. The dates of the Clients
page now choose the birthdays, and the Copilote's link opens its own clients.

Run: cd api && python3 tests/test_birthday_dates.py
"""
import asyncio
import datetime as dt
import os
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-birthday-dates")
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
    from services import customer_fields as CF
    from features import campaigns_page as C
    from features import clients_page as CP
    from features import copilot_tools as CT
    from features import insights_page as E
    from features import store_scope as S

    db = server.db
    UTC = dt.timezone.utc
    D = dt.date
    now = dt.datetime.now(UTC)
    today = now.astimezone(CF.PARIS).date()
    day = lambda n: today + dt.timedelta(days=n)
    mmdd = lambda n: day(n).strftime("%m-%d")

    print("\nLes jours d'une période")
    W = lambda a, b: list(CF.birthday_window(a, b))
    check("one day", W(D(2026, 12, 10), D(2026, 12, 10)) == ["12-10"])
    check("seven days, both ends in", W(D(2026, 12, 10), D(2026, 12, 16)) == [f"12-{n}" for n in range(10, 17)])
    check("over the new year, in that order", W(D(2026, 12, 30), D(2027, 1, 2)) == ["12-30", "12-31", "01-01", "01-02"])
    check("29 February in a leap year", W(D(2028, 2, 28), D(2028, 3, 1)) == ["02-28", "02-29", "03-01"])
    check("a 29 February is wished on the 28th the other years", W(D(2027, 2, 28), D(2027, 3, 1)) == ["02-28", "02-29", "03-01"])
    check("… and only then", W(D(2027, 3, 1), D(2027, 3, 1)) == ["03-01"])
    check("a whole year holds every day", len(W(D(2026, 1, 1), D(2026, 12, 31))) == 366)
    check("ten years too, without counting ten years of days", len(W(D(2020, 1, 1), D(2030, 1, 1))) == 366)
    check("the last day of the calendar", W(D(9999, 12, 30), D(9999, 12, 31)) == ["12-30", "12-31"])

    print("\nCe que la page comprend")
    B = CP._birthday_dates
    check("both dates", list(B("2026-12-10", "2026-12-11")) == ["12-10", "12-11"])
    check("one alone is that day", list(B("2026-12-10", "")) == ["12-10"] == list(B("", "2026-12-10")))
    check("backwards is put right", list(B("2026-12-11", "2026-12-10")) == ["12-10", "12-11"])
    for a, b in (("", ""), ("demain", ""), ("2026-13-40", "2026-12-10"), ("2026-02-30", ""), ("{}", "[]")):
        check(f"nothing usable in {a!r} {b!r}", B(a, b) is None, B(a, b))

    # ---- the shop ----------------------------------------------------------------------------
    for tid in ("t1", "t2"):
        db.tenants.insert_one({"id": tid, "slug": tid, "name": tid, "plan": "vip", "subscription_status": "active", "is_active": True,
                               "branches": [{"id": "b1", "name": "Nord", "status": "active"}, {"id": "b2", "name": "Sud", "status": "active"}]})
    db.users.insert_many([{"email": "o@x.fr", "role": "business_owner", "tenant_id": "t1"},
                          {"email": "r@x.fr", "role": "business_owner", "tenant_id": "t2"},
                          {"email": "s@x.fr", "role": "staff", "tenant_id": "t1"},
                          {"email": "m@x.fr", "role": "manager", "tenant_id": "t1", "branch_ids": ["b1"]}])
    token = lambda email, role, tid="t1": {"Authorization": "Bearer " + auth.create_access_token({"sub": email, "role": role, "tenant_id": tid})}
    H, RIVAL, STAFF, MANAGER = (token("o@x.fr", "business_owner"), token("r@x.fr", "business_owner", "t2"),
                                token("s@x.fr", "staff"), token("m@x.fr", "manager"))

    def http(method, url, headers=None, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=H if headers is None else headers, **kw)
        return asyncio.new_event_loop().run_until_complete(run())

    def person(cid, n=None, tid="t1", **kw):
        db.customers.insert_one({"id": cid, "tenant_id": tid, "name": f"Client {cid}", "barcode_id": f"FT-{cid.upper()}", "visits": 2,
                                 "total_amount_paid": 20.0, "created_at": now - dt.timedelta(days=100), "branch_id": "b1",
                                 "last_visit_date": now - dt.timedelta(days=5), **({"birthday": mmdd(n)} if n is not None else {}), **kw})

    person("hier", -1), person("jour", 0), person("demain", 1), person("six", 6, branch_id="b2"), person("sept", 7)
    person("loin", 60), person("sans"), person("vip", 90, tier="vip")
    person("fiche", birthday="", birth_date=f"1985-{mmdd(3)}")                 # the full date only
    person("ancien", birthday=day(4).strftime("%d/%m"))                        # an older form
    person("parti", 2, deleted_at=now)
    person("rival", 2, tid="t2")
    week = {"jour", "demain", "fiche", "ancien", "six"}

    f, t = day(0).isoformat(), day(6).isoformat()
    q7 = f"segment=birthday&birthday_from={f}&birthday_to={t}"
    rows = lambda q, h=None: http("GET", f"/api/owner/clients/list?per_page=100&{q}", headers=h).json()["rows"]
    listed = lambda q, h=None: {r["id"] for r in rows(q, h)}

    print("\nLa page Clients")
    check("the seven days' birthdays, no other", listed(q7) == week, listed(q7))
    check("in order, today first", [r["id"] for r in rows(q7 + "&sort=birthday")] == ["jour", "demain", "fiche", "ancien", "six"],
          [r["id"] for r in rows(q7 + "&sort=birthday")])
    over = f"segment=birthday&birthday_from={day(-1).isoformat()}&birthday_to={day(90).isoformat()}&sort=birthday"
    check("… from the first day asked, the new year included", [r["id"] for r in rows(over)] ==
          ["hier", "jour", "demain", "fiche", "ancien", "six", "sept", "loin", "vip"], [r["id"] for r in rows(over)])
    check("one day", listed(f"segment=birthday&birthday_from={f}") == {"jour"})
    month = {c["id"] for c in db.customers.find({"tenant_id": "t1", "deleted_at": None}) if CF.is_birth_month(c, now)}
    check("no date: the month", listed("segment=birthday") == month, (listed("segment=birthday"), month))
    check("dates nobody can read: the month", listed("segment=birthday&birthday_from=x&birthday_to=y") == month)
    everyone = listed("")
    check("with another segment too: either one", listed(q7 + "").union({"vip"}) == listed(q7.replace("birthday&", "birthday,vip&")))
    check("the dates without the segment still mean birthdays, never everybody",
          listed(f"birthday_from={f}&birthday_to={t}") == week and len(everyone) > len(week))
    check("a search narrows them", listed(q7 + "&search=Client%20six") == {"six"})
    check("« Ventes du … au … » stays about sales", listed(f"segment=birthday&sales_from={f}&sales_to={t}") == set())
    check("« Contacter (N) » is the same list", set(http("GET", f"/api/owner/clients/ids?{q7}").json()["ids"]) == week)
    csv = http("GET", f"/api/owner/clients/export?{q7}").text
    check("so is the file", all(f"Client {i}" in csv for i in week) and "Client loin" not in csv and "Client sept" not in csv)
    check("establishment Nord", listed(q7, {**H, "X-FidClic-Store": "b1"}) == week - {"six"})
    check("establishment Sud", listed(q7, {**H, "X-FidClic-Store": "b2"}) == {"six"})

    print("\nUn filtre enregistré")
    people = list(db.customers.find({"tenant_id": "t1", "deleted_at": None}, {"_id": 0}))
    of = lambda flt: {c["id"] for c in CP.filter_people("t1", flt, people, now)}
    check("a campaign reads the same clients", of({"segment": "birthday", "birthday_from": f, "birthday_to": t}) == week)
    check("without the segment, still them", of({"segment": "all", "birthday_from": f, "birthday_to": t}) == week)
    for bad in ("demain", "2026-02-30", ["2026-12-10"], {"$ne": None}):
        try:
            got = of({"segment": "birthday", "birthday_from": bad})
        except CP.UnreadableFilter:
            got = "refused"
        check(f"a date nobody can read is refused: {bad!r}", got == "refused", got)
    sid = http("POST", "/api/owner/segments", json={"name": "Semaine", "filters": {"segment": "birthday", "birthday_from": f, "birthday_to": t}}).json()["id"]
    pre = http("POST", "/api/owner/campaigns/audience-preview", json={"audience": {"mode": "segment", "segment": f"seg:{sid}"}}).json()
    check("the campaign preview counts them", pre.get("count") == len(week), pre)

    print("\nFidClic IA : un seul chiffre, et son lien ouvre ces clients")
    scope = S.Scope("t1", None)
    ctx = CT.Ctx(SimpleNamespace(tenant_id="t1", email="o@x.fr", role="business_owner"), None, scope, now)
    data, src = CT.t_clients_segment(ctx, {"segment": "anniversaires", "jours": 7})
    check("7 days are today and the six next ones", data["nombre"] == len(week), data)
    check("the week by default", CT.t_clients_segment(ctx, {"segment": "anniversaires"})[0]["nombre"] == len(week))
    check("the same as the cards and the campaign", {c["id"] for c in E._birthdays(E.Shop("t1", now), 7)} == week
          == {c["id"] for c in C.audience("t1", "birthday", now)},
          ({c["id"] for c in E._birthdays(E.Shop("t1", now), 7)}, {c["id"] for c in C.audience("t1", "birthday", now)}))
    link = urlparse(src["to"])
    args = {k: v[0] for k, v in parse_qs(link.query).items()}
    check("its link says the segment and the days", link.path == "/dashboard/customers"
          and args == {"segment": "birthday", "birthday_from": f, "birthday_to": t}, src)
    check("and opens exactly those clients", listed(link.query) == week and data["nombre"] == len(week))
    check("the days are said", data.get("du") == f and data.get("au") == t, data)
    check("each name comes with its day", dict(zip(data["exemples"], data["dates_des_exemples"])).get("Client jour") == today.strftime("%d/%m"), data)
    for n, want in ((0, {"jour"}), (1, {"jour"}), (8, week | {"sept"})):
        d, s = CT.t_clients_segment(ctx, {"segment": "anniversaires", "jours": n})
        check(f"jours={n}", d["nombre"] == len(want) and listed(urlparse(s["to"]).query) == want, (d, s))
    d, s = CT.t_clients_segment(ctx, {"segment": "anniversaires", "jours": 3650})
    check("jours=3650: every client with a birthday", d["nombre"] == 9 == len(listed(urlparse(s["to"]).query)), d)
    check("the other segments keep their link", "birthday_from" not in CT.t_clients_segment(ctx, {"segment": "inactifs"})[1]["to"])

    print("\nPentest : autres rôles, autres commerces")
    check("no token", http("GET", f"/api/owner/clients/list?{q7}", headers={}).status_code == 401)
    check("staff", http("GET", f"/api/owner/clients/list?{q7}", headers=STAFF).status_code == 403)
    check("another shop sees its own", listed(q7, RIVAL) == {"rival"})
    check("a manager of Nord sees Nord, whatever is asked", "six" not in listed(q7, MANAGER) and
          (lambda r: r.status_code == 403 or "six" not in r.text)(http("GET", f"/api/owner/clients/list?{q7}", headers={**MANAGER, "X-FidClic-Store": "b2"})))
    for odd in ("9999-12-31", "0001-01-01", "2026-12-10T00:00:00", "%7B%22%24ne%22%3A1%7D", "-1", "a" * 5000, "%00"):
        r = http("GET", f"/api/owner/clients/list?segment=birthday&birthday_from={odd}&birthday_to={odd}")
        check(f"odd date {odd[:24]!r}: an answer, never a crash", r.status_code == 200, r.status_code)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
