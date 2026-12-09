"""
Hot lookups that read a whole collection (load lab, 100 shops, 2026-12-08).

The realistic lab (M10 CPU, Paris network, real push delays) found these
queries with no index — MongoDB read every row each time:
- customers by card number alone (every card page, every iPhone card
  download, every Google sync): 16 000 full reads of ~36 000 cards per run,
  about 27 minutes of database time;
- the Apple push history pruned by date, and counted per shop;
- the Apple devices counted per shop;
- the Google cards by card number;
- the brain's day runs (predictions and stage rows by `run`), and the shops
  by `id`.

Part 1 (mongomock): each index is asked for by the module that owns it, none
is unique (an old duplicate would make a unique one fail to build, and then
there would be no index at all).
Part 2 (a real mongod, started here on a private port, if the binary is
there): each query, in the exact shape the code sends, is answered by an
index — not by reading the collection.

Run: cd api && /usr/local/bin/python3 tests/test_hot_lookup_indexes.py
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock

passed = failed = 0


def check(label, cond):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


# (collection, index keys) — what each hot lookup needs.
WANTED = [
    ("customers", [("barcode_id", 1)]),
    ("tenants", [("id", 1)]),
    ("pass_push_log", [("sent_at", 1)]),
    ("pass_push_log", [("tenant_id", 1), ("sent_at", -1)]),
    ("pass_registrations", [("tenant_id", 1)]),
    ("google_wallet_objects", [("serial", 1)]),
    ("brain_predictions", [("run", 1), ("chunk", 1)]),
    ("brain_v2_stage", [("run", 1), ("kind", 1)]),
]


def init_owners(db):
    """Every module that owns one of these indexes, as the server starts them."""
    import features.brain_journal as BJ
    import features.brain_v2 as B2
    import features.card_page as CP
    import features.onboarding as OB
    import features.wallet_passes as WP
    for m in (WP, CP, OB, BJ, B2):
        m.init(db)


def keys_of(coll):
    return {tuple(v["key"]): v for v in coll.index_information().values()}


def part_unit():
    print("indexes asked for (mongomock)")
    db = mongomock.MongoClient().db
    init_owners(db)
    for coll, keys in WANTED:
        idx = keys_of(db[coll])
        check(f"{coll} {keys} is indexed", tuple(keys) in idx)
        check(f"…and not unique ({coll} {keys})", tuple(keys) in idx and not idx[tuple(keys)].get("unique"))
    before = {c: len(db[c].index_information()) for c, _ in WANTED}
    init_owners(db)
    check("starting again adds nothing", before == {c: len(db[c].index_information()) for c, _ in WANTED})


# ── Part 2: a real mongod ──────────────────────────────────────────────────
MONGOD = os.environ.get("MONGOD_BIN") or os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "..", ".tools", "mongo", "mongodb-macos-aarch64-8.0.4", "bin", "mongod"))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def winning_stages(plan):
    out = [plan.get("stage")]
    for k in ("inputStage", "inputStages", "queryPlan"):
        v = plan.get(k)
        for p in (v if isinstance(v, list) else [v] if v else []):
            out += winning_stages(p)
    return out


def part_real():
    if not os.path.exists(MONGOD):
        print(f"\n(real mongod not found at {MONGOD}: part 2 skipped)")
        return
    import pymongo
    print("\nqueries answered by an index (real mongod)")
    tmp = tempfile.mkdtemp(prefix="hotidx-")
    port = free_port()
    proc = subprocess.Popen([MONGOD, "--dbpath", tmp, "--port", str(port), "--bind_ip", "127.0.0.1",
                             "--wiredTigerCacheSizeGB", "0.25"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        c = pymongo.MongoClient(f"mongodb://127.0.0.1:{port}/?directConnection=true", serverSelectionTimeoutMS=20000,
                                datetime_conversion="DATETIME_AUTO")   # explain shows date bounds out of range
        c.admin.command("ping")
        db = c.hotidx
        now = datetime.now(timezone.utc)
        # Enough rows that the planner has a real choice.
        db.customers.insert_many([{"id": f"c{i}", "tenant_id": f"t{i % 50}", "barcode_id": f"FT-H{i:07d}",
                                   "created_at": now} for i in range(3000)])
        db.tenants.insert_many([{"id": f"t{i}", "slug": f"s{i}"} for i in range(200)])
        db.pass_push_log.insert_many([{"tenant_id": f"t{i % 50}", "serial": f"FT-H{i:07d}", "device_id": f"d{i}",
                                       "sent_at": now - timedelta(hours=i), "checked_at": None} for i in range(3000)])
        db.pass_registrations.insert_many([{"tenant_id": f"t{i % 50}", "serial": f"FT-H{i:07d}", "device_id": f"d{i}"}
                                           for i in range(3000)])
        db.google_wallet_objects.insert_many([{"tenant_id": f"t{i % 50}", "serial": f"FT-H{i:07d}"} for i in range(3000)])
        db.brain_predictions.insert_many([{"run": f"r{i % 30}", "chunk": i % 7, "tenant_id": f"t{i % 50}",
                                           "customer_id": f"c{i}", "status": "open", "source": "backtest",
                                           "model": 2} for i in range(3000)])
        db.brain_v2_stage.insert_many([{"run": f"r{i % 30}", "kind": "rhythm" if i % 2 else "other", "tenant_id": "t1"}
                                       for i in range(3000)])
        init_owners(db)
        since = now - timedelta(hours=2)
        # The exact shapes the code sends (load-lab profiler, 2026-12-08).
        queries = [
            ("a card by its number alone", "customers", {"find": "customers", "filter": {"barcode_id": "FT-H0001234"}, "limit": 1}),
            ("several cards by number", "customers", {"find": "customers", "filter": {"barcode_id": {"$in": ["FT-H0000001", "FT-H0000002"]}}}),
            ("a shop by id", "tenants", {"find": "tenants", "filter": {"id": "t42"}, "limit": 1}),
            ("old push history pruned", "pass_push_log", {"delete": "pass_push_log", "deletes": [{"q": {"sent_at": {"$lt": now - timedelta(days=30)}}, "limit": 0}]}),
            ("today's pushes of a shop counted", "pass_push_log", {"count": "pass_push_log", "query": {"tenant_id": "t7", "sent_at": {"$gte": since}}}),
            ("the devices of a shop counted", "pass_registrations", {"count": "pass_registrations", "query": {"tenant_id": "t7"}}),
            ("a Google card by number", "google_wallet_objects", {"find": "google_wallet_objects", "filter": {"serial": "FT-H0000042"}, "limit": 1}),
            ("Google sync marks a card", "google_wallet_objects", {"update": "google_wallet_objects", "updates": [{"q": {"serial": "FT-H0000042"}, "u": {"$set": {"x": 1}}}]}),
            ("a dead slice of a run cleared", "brain_predictions", {"delete": "brain_predictions", "deletes": [{"q": {"run": "r3", "chunk": {"$gte": 2}}, "limit": 0}]}),
            ("a run's predictions cleared", "brain_predictions", {"delete": "brain_predictions", "deletes": [{"q": {"run": "r3"}, "limit": 0}]}),
            ("a run's rhythm rows read", "brain_v2_stage", {"find": "brain_v2_stage", "filter": {"run": "r3", "kind": "rhythm"}}),
            ("a run's stage rows cleared", "brain_v2_stage", {"delete": "brain_v2_stage", "deletes": [{"q": {"run": "r3"}, "limit": 0}]}),
        ]
        for label, coll, cmd in queries:
            ex = db.command({"explain": cmd, "verbosity": "queryPlanner"}, codec_options=db.codec_options)
            stages = winning_stages(ex["queryPlanner"]["winningPlan"])
            check(f"{label}: index used, no full read ({' → '.join(s for s in stages if s)})",
                  "COLLSCAN" not in stages and any(s in ("IXSCAN", "EXPRESS_IXSCAN", "COUNT_SCAN", "IDHACK") for s in stages))
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    part_unit()
    part_real()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
