"""
Wallet history kept from the card's birth (user, 2026-12-16: « at least for
each person keep the history till the person made the card, taaki since
inception rhe for each client »).

  • pass_registration_log lines are never deleted: no TTL index, and a shop
    database that still has the old 90-day TTL index loses it at start-up;
  • the « Carte Wallet » tab gives the whole history, page by page (50 a
    page, « Voir plus »), not only the 20 newest lines;
  • what happened before the log existed (2026-10-30) comes from the client's
    own record, marked « fiche »: « Carte créée » (always the oldest line),
    the first iPhone add and the download when they are older than the log.

Run: cd api && /usr/local/bin/python3 tests/test_wallet_history_forever.py
"""
import asyncio
import base64
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-wallet-forever")
os.environ.setdefault("DISABLE_SEED", "1")
os.environ["APPLE_PASS_TYPE_ID"] = "pass.com.fidclic.test"
os.environ["APPLE_PASS_CERT_B64"] = base64.b64encode(b"cert").decode()
os.environ["APPLE_PASS_KEY_B64"] = base64.b64encode(b"key").decode()
passed = failed = 0
UTC = dt.timezone.utc


def check(label, cond, extra=""):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + (f" — {extra}" if extra and not cond else ""))


def main():
    import server
    import auth
    import httpx
    from features import wallet_passes as W

    db = server.db
    W._db = db
    now = dt.datetime.now(UTC)
    for t in ("t1", "t2"):
        db.tenants.insert_one({"id": t, "slug": t, "name": t.upper(), "plan": "vip", "subscription_status": "active", "is_active": True})
        db.users.insert_one({"email": f"o@{t}.fr", "role": "business_owner", "tenant_id": t, "active": True})
        db.users.insert_one({"email": f"s@{t}.fr", "role": "staff", "tenant_id": t, "active": True})

    def tok(t="t1", role="business_owner", who="o"):
        return {"Authorization": "Bearer " + auth.create_access_token({"sub": f"{who}@{t}.fr", "role": role, "tenant_id": t})}

    def get(path, h=None):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.get(path, headers=h if h is not None else tok())
        return asyncio.get_event_loop().run_until_complete(run())

    def log(serial, kind, at, tenant="t1"):
        db.pass_registration_log.insert_one({"tenant_id": tenant, "serial": serial, "kind": kind, "device": "ab…cd", "at": at})

    def ttl_indexes():
        return [i for i in db.pass_registration_log.index_information().values() if i.get("expireAfterSeconds") is not None]

    print("\nNothing deletes the history any more")
    W.init(db)
    check("a new database gets no TTL index on the history", ttl_indexes() == [], ttl_indexes())
    check("…the card lookup index is there", any(i.get("key") == [("serial", 1), ("at", -1)]
                                                for i in db.pass_registration_log.index_information().values()))
    # a shop database made before this change still has the 90-day TTL index
    db.pass_registration_log.create_index("at", expireAfterSeconds=90 * 24 * 3600)
    check("(the old TTL index is there before start-up)", len(ttl_indexes()) == 1)
    W.init(db)
    check("start-up removes the old 90-day TTL index", ttl_indexes() == [], ttl_indexes())
    W.init(db)
    check("a second start-up changes nothing and does not fail", ttl_indexes() == [])
    check("no 90-day limit is left in the code", getattr(W, "REG_LOG_DAYS", None) is None)

    print("\nA client from before the log: the oldest lines come from the record")
    born = dt.datetime(2025, 6, 1, 9, 0, tzinfo=UTC)
    db.customers.insert_one({"id": "fb", "tenant_id": "t1", "name": "Fridoss", "barcode_id": "FT-FOREVER1",
                             "created_at": born, "apple_downloaded_at": born + dt.timedelta(minutes=1),
                             "wallet_first_added_at": born + dt.timedelta(minutes=2),
                             "wallet_added_at": dt.datetime(2026, 9, 1, tzinfo=UTC),
                             "wallet_removed_at": dt.datetime(2026, 12, 16, 9, 22, tzinfo=UTC)})
    log("FT-FOREVER1", "removed_by_phone", dt.datetime(2026, 12, 16, 9, 22, tzinfo=UTC))
    log("FT-FOREVER1", "added", now - dt.timedelta(days=400))        # a line 400 days old stays
    r = get("/api/owner/clients/fb/wallet")
    check(f"200 ({r.status_code})", r.status_code == 200, r.text[:200])
    ev = r.json()["apple"]["events"] if r.status_code == 200 else []
    check("a 400-day-old line is still shown", any(e["kind"] == "added" and e.get("source") != "fiche" for e in ev), ev)
    check("the newest line first", ev and ev[0]["kind"] == "removed_by_phone", [e["kind"] for e in ev])
    check("the oldest line is « Carte créée » from the record", ev and ev[-1]["kind"] == "card_created"
          and ev[-1]["source"] == "fiche" and ev[-1]["at"].startswith("2025-06-01T09:00"), ev[-1:] if ev else ev)
    check("…labelled in French", ev and ev[-1]["label"] == "Carte créée", ev[-1:] if ev else ev)
    first = [e for e in ev if e["kind"] == "first_added"]
    check("the first iPhone add, from the record, older than the log", len(first) == 1 and first[0]["source"] == "fiche"
          and first[0]["at"].startswith("2025-06-01T09:02") and first[0]["label"], first)
    dl = [e for e in ev if e["kind"] == "downloaded"]
    check("the download, from the record", len(dl) == 1 and dl[0]["source"] == "fiche", dl)
    check("dates go strictly from newest to oldest", [e["at"] for e in ev] == sorted([e["at"] for e in ev], reverse=True),
          [e["at"] for e in ev])
    check("log lines are marked « log », record lines « fiche »", {e["source"] for e in ev} == {"log", "fiche"},
          {e.get("source") for e in ev})
    check("no more pages", r.json()["apple"].get("events_more") is False, r.json()["apple"].get("events_more"))

    print("\nNo copies when the log already tells it")
    t0 = now - dt.timedelta(days=10)
    db.customers.insert_one({"id": "nw", "tenant_id": "t1", "name": "New", "barcode_id": "FT-FOREVER2", "created_at": t0,
                             "apple_downloaded_at": t0, "wallet_first_added_at": t0 + dt.timedelta(seconds=30)})
    log("FT-FOREVER2", "downloaded", t0)
    log("FT-FOREVER2", "added", t0 + dt.timedelta(seconds=30))
    ev2 = get("/api/owner/clients/nw/wallet").json()["apple"]["events"]
    check("a card made after the log began: no record copy of the add or the download",
          [e["kind"] for e in ev2] == ["added", "downloaded", "card_created"], [e["kind"] for e in ev2])

    print("\nEdge cases")
    db.customers.insert_one({"id": "nc", "tenant_id": "t1", "name": "No date", "barcode_id": "FT-FOREVER3"})
    r3 = get("/api/owner/clients/nc/wallet")
    check("no creation date → no « Carte créée », no error", r3.status_code == 200 and r3.json()["apple"]["events"] == [],
          r3.text[:200])
    db.customers.insert_one({"id": "nv", "tenant_id": "t1", "name": "Naive", "barcode_id": "FT-FOREVER4",
                             "created_at": dt.datetime(2025, 3, 30, 1, 30)})          # naive, Paris DST night
    ev4 = get("/api/owner/clients/nv/wallet").json()["apple"]["events"]
    check("a date stored without a time zone is read as UTC", ev4 and ev4[-1]["at"] == "2025-03-30T01:30:00+00:00", ev4)
    db.customers.insert_one({"id": "ns", "tenant_id": "t1", "name": "No card", "created_at": born})
    r5 = get("/api/owner/clients/ns/wallet")
    check("a client without a card number → empty history, no error", r5.status_code == 200
          and r5.json()["apple"]["events"] == [], r5.text[:200])

    print("\nPage by page")
    db.customers.insert_one({"id": "ll", "tenant_id": "t1", "name": "Long", "barcode_id": "FT-FOREVER5",
                             "created_at": now - dt.timedelta(days=900)})
    for i in range(120):
        log("FT-FOREVER5", "renewed", now - dt.timedelta(days=i))
    p1 = get("/api/owner/clients/ll/wallet").json()["apple"]
    check("first page: the 50 newest lines", len(p1["events"]) == 50 and p1["events_more"] is True,
          (len(p1["events"]), p1.get("events_more")))
    check("…no record line on a page that is not the last", all(e["source"] == "log" for e in p1["events"]))
    p2 = get("/api/owner/clients/ll/wallet?events_skip=50").json()["apple"]
    check("second page: the next 50", len(p2["events"]) == 50 and p2["events_more"] is True
          and p2["events"][0]["at"] < p1["events"][-1]["at"])
    p3 = get("/api/owner/clients/ll/wallet?events_skip=100").json()["apple"]
    check("last page: 20 lines + « Carte créée »", len(p3["events"]) == 21 and p3["events"][-1]["kind"] == "card_created"
          and p3["events_more"] is False, (len(p3["events"]), p3.get("events_more")))
    p4 = get("/api/owner/clients/ll/wallet?events_skip=5000").json()["apple"]
    check("past the end → nothing, no error", p4["events"] == [] and p4["events_more"] is False, p4.get("events"))
    check("negative page → 422", get("/api/owner/clients/ll/wallet?events_skip=-1").status_code == 422)
    check("not a number → 422", get("/api/owner/clients/ll/wallet?events_skip=abc").status_code == 422)
    check("an absurd page → 422", get("/api/owner/clients/ll/wallet?events_skip=99999999999").status_code == 422)

    print("\nAccess")
    log("FT-FOREVER1", "added", now, tenant="t2")            # same number filed under another shop
    ev6 = get("/api/owner/clients/fb/wallet").json()["apple"]["events"]
    check("another shop's line for the same number is never shown", sum(e["kind"] == "added" and e["source"] == "log"
                                                                         for e in ev6) == 1, ev6)
    check("another shop's owner → 404", get("/api/owner/clients/fb/wallet", tok("t2")).status_code == 404)
    check("staff → 403", get("/api/owner/clients/fb/wallet", tok("t1", "staff", "s")).status_code == 403)
    check("no login → 401/403", get("/api/owner/clients/fb/wallet", {}).status_code in (401, 403))

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
