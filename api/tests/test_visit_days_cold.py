"""
The first read of a long period (2026-12-09).

    a shop open 40 days, asked for 12 months, wrote ~700 rows of days before
    its first visit (one write each: Atlas M0 does 100 operations a second)
    the same days asked by several requests at once were summed by each

Every figure is checked against the visits themselves (visit_days.ENABLED = False).

    cd api && python3 tests/test_visit_days_cold.py
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import os
import sys
import threading
import time

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_SEED"] = "1"
os.environ.setdefault("JWT_SECRET", "test-secret-cold")
UTC = dt.timezone.utc
passed = failed = 0


def check(label, cond, info=None):
    global passed, failed
    passed += bool(cond)
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or info is None else f"  → {str(info)[:400]}"))


with mongomock.patch(servers=(("localhost", 27017),)):
    with contextlib.redirect_stdout(io.StringIO()):
        import server                      # noqa: F401
    from features import visit_days as VD

    db = server.db
    now = dt.datetime(2026, 12, 9, 15, tzinfo=UTC)
    n_id = [0]

    def visit(tid, days_ago, amount=20.0, when=None):
        n_id[0] += 1
        db.visits.insert_one({"id": f"v{n_id[0]}", "tenant_id": tid, "customer_id": f"{tid}-c{n_id[0] % 7}", "branch_id": f"{tid}-b",
                              "amount_paid": amount, "visit_time": when if when is not None else now - dt.timedelta(days=days_ago, hours=2)})

    def read(tid, days=365):
        a = now - dt.timedelta(days=days)
        t = VD.span_many(tid, None, [(a, now), (a - (now - a), a)], now)
        return [(x.n, x.revenue, x.by_hour(), x.impact()["visits"]) for x in t]

    def truth(tid, days=365):
        VD.ENABLED = False
        try:
            return read(tid, days)
        finally:
            VD.ENABLED = True
    rows = lambda tid: db[VD.COLL].count_documents({"tenant_id": tid})   # noqa: E731

    print("Days before the first visit are not written")
    for d in range(40):
        visit("young", d)
    r = read("young")
    check("12 months asked of a 40-day shop: its 40 days at most are kept", rows("young") <= 40, rows("young"))
    check("…and the figures are the visits'", r == truth("young"), (r, truth("young")))
    check("asked again: same figures, nothing more written", read("young") == r and rows("young") <= 40, rows("young"))
    read("nobody")
    check("a shop without a visit: nothing written, zero shown", rows("nobody") == 0 and read("nobody")[0][0] == 0, rows("nobody"))
    for d in (20, 60):
        visit("holes", d)
    r = read("holes")
    check("a closed day after the first visit is kept like any other (it will not be read again)",
          rows("holes") >= 40 and r == truth("holes"), rows("holes"))
    visit("young", 200, 33.0)                                   # an old visit typed in later
    check("an older visit added later counts at once", read("young") == truth("young") and read("young")[0][0] == 41, read("young"))
    visit("odd", 0, when="2020-01-01T10:00:00Z")                # a date kept as text: never in a period, as before
    visit("odd", 5)
    check("a visit dated with text breaks nothing", read("odd") == truth("odd") and read("odd")[0][0] == 1, read("odd"))
    first = now - dt.timedelta(days=365)
    visit("edge", 0, when=VD.day_start(VD.day_of(first)) + dt.timedelta(days=1))
    check("a visit on the very first second of the period counts", read("edge") == truth("edge"), (read("edge"), truth("edge")))

    build_days = []
    real_build = VD._build

    def spy(tid, days, stamps, bv):
        build_days.append((tid, len(days)))
        return real_build(tid, days, stamps, bv)
    VD._build = spy
    for d in range(1, 8):
        visit("daily", d)
    read("daily", 30)
    db[VD.COLL].delete_one({"tenant_id": "daily", "day": VD.day_of(now - dt.timedelta(days=1))})
    build_days.clear()
    read("daily", 30)
    check("the morning's read sums yesterday alone", build_days == [("daily", 1)], build_days)

    print("\nSeveral requests at once")
    def slow(tid, days, stamps, bv):
        build_days.append((tid, len(days)))
        time.sleep(0.4)
        return real_build(tid, days, stamps, bv)

    def together(fn, n=8):
        out, errs = [None] * n, []

        def go(i):
            try:
                out[i] = fn(i)
            except Exception as e:                              # noqa: BLE001
                errs.append(repr(e))
        ts = [threading.Thread(target=go, args=(i,)) for i in range(n)]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        return out, errs, sum(t.is_alive() for t in ts)
    VD._build = slow
    for d in range(30):
        visit("rush", d)
    build_days.clear()
    out, errs, stuck = together(lambda i: read("rush"))
    check("8 at once on a cold shop: summed once", len(build_days) == 1 and not errs and not stuck, (build_days, errs, stuck))
    check("…and all 8 get the true figures", all(o == truth("rush") for o in out), out)
    for t in ("sa", "sb"):
        for d in range(10):
            visit(t, d)
    build_days.clear()
    t0 = time.perf_counter()
    out, errs, stuck = together(lambda i: read(("sa", "sb")[i % 2]), 2)
    check("two shops do not wait for each other", time.perf_counter() - t0 < 0.75 and len(build_days) == 2, (time.perf_counter() - t0, build_days))

    # a sum that fails must not block the next one
    def broken(tid, days, stamps, bv):
        raise RuntimeError("database away")
    for d in range(10):
        visit("fail", d)
    VD._build = broken
    with contextlib.suppress(RuntimeError):
        read("fail")
    VD._build = slow
    out, errs, stuck = together(lambda i: read("fail"), 3)
    check("a sum that failed blocks nobody", not errs and not stuck and all(o == truth("fail") for o in out), (errs, stuck))

    # a sum that hangs: the others stop waiting and answer
    go_on = threading.Event()

    def hung(tid, days, stamps, bv):
        if threading.current_thread().name == "hung":
            go_on.wait(10)
        return real_build(tid, days, stamps, bv)
    for d in range(10):
        visit("hang", d)
    VD._build, keep = hung, getattr(VD, "WAIT_S", None)
    VD.WAIT_S = 0.3
    h = threading.Thread(target=lambda: read("hang"), name="hung")
    h.start()
    time.sleep(0.1)
    t0 = time.perf_counter()
    r = read("hang")
    check("a sum that hangs: the next reader waits a moment, then answers itself", r == truth("hang") and time.perf_counter() - t0 < 3, time.perf_counter() - t0)
    go_on.set()
    h.join(10)
    VD.WAIT_S = keep
    check("there is a wait limit, shorter than a page's 60 s", isinstance(keep, (int, float)) and 0 < keep <= 30, keep)

    # a visit written while a reader waits is counted by that reader
    started, resume = threading.Event(), threading.Event()

    def paused(tid, days, stamps, bv):
        if threading.current_thread().name == "first":
            started.set()
            resume.wait(10)
        return real_build(tid, days, stamps, bv)
    for d in range(1, 11):
        visit("late", d)
    VD._build = paused
    a = threading.Thread(target=lambda: read("late"), name="first")
    a.start()
    started.wait(5)
    got = []
    b = threading.Thread(target=lambda: got.append(read("late")))
    b.start()
    time.sleep(0.2)
    visit("late", 4, 99.0)                                      # a past day changes during the wait
    resume.set()
    a.join(10)
    b.join(10)
    check("a past visit written during the wait is in the waiting reader's figures", got and got[0] == truth("late"), (got, truth("late")))
    VD._build = real_build

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
