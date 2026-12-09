"""
The measurement window (user, 2026-12-09): a campaign is measured over its OWN
duration — the end date the owner set (offer end, event day, défi end, « Sur
la carte jusqu'au ») — not a fixed 15 days. A message with no date of its own
is measured over 21 days. The témoin is only drawn when that window is at
least 7 days and at least 30 clients would be in it (≈ 200 recipients).

Run: cd api && /usr/local/bin/python3 tests/test_measure_window.py
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

passed = failed = 0
UTC = dt.timezone.utc
PARIS = dt.timezone(dt.timedelta(hours=1))      # winter, for the expected values


def check(label, cond, show=None):
    global passed, failed
    cond = bool(cond)
    if not cond and show is not None:
        print("    →", show)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label)


def main():
    from services import measure_window as W
    # the new rules from the first start of this code on (user, 2026-12-09:
    # yesterday's figures never move); these checks are about the new rules
    W._since = dt.datetime(2000, 1, 1, tzinfo=UTC)

    sent = dt.datetime(2026, 12, 10, 9, 0, tzinfo=UTC)          # 10:00 in Paris

    print("La fin d'une campagne")
    c = {"sent_at": sent, "kind": "offre", "offer": {"end_date": "2026-12-17"}}
    end = W.campaign_end(c)
    p = end.astimezone(PARIS) if end else None
    check("an offer ends at the end of its last day, in Paris",
          p and (p.date(), p.hour, p.minute) == (dt.date(2026, 12, 17), 23, 59), end)
    check("… and lasts 7 days (10 → 17 déc.)", W.campaign_days(c) == 7, W.campaign_days(c))
    check("an event: its day", W.campaign_days({"sent_at": sent, "kind": "evenement", "event": {"date": "2026-12-20"}}) == 10)
    check("a défi: its end", W.campaign_days({"sent_at": sent, "kind": "defi", "defi": {"end_date": "2026-12-14"}}) == 4)
    check("a nouveauté: « Sur la carte jusqu'au »",
          W.campaign_days({"sent_at": sent, "kind": "nouveaute", "visible_until": "2026-12-27"}) == 17)
    check("… also without a kind (old composer, Copilote)",
          W.campaign_days({"sent_at": sent, "visible_until": "2026-12-20"}) == 10)
    check("no date of its own: 21 days", W.campaign_days({"sent_at": sent}) == 21
          and W.campaign_end({"sent_at": sent}) == sent + dt.timedelta(days=21))
    check("… a kind with no date set is still « no date »: 21",
          W.campaign_days({"sent_at": sent, "kind": "nouveaute"}) == 21)
    check("an offer without an end date: 21", W.campaign_days({"sent_at": sent, "kind": "offre", "offer": {}}) == 21)
    check("an end before the send (bad data): 21, never a negative window",
          W.campaign_days({"sent_at": sent, "visible_until": "2026-12-01"}) == 21)
    check("a same-day flash offer: 0 days", W.campaign_days({"sent_at": sent, "kind": "offre",
                                                              "offer": {"end_date": "2026-12-10"}}) == 0)
    long = {"sent_at": sent, "kind": "offre", "offer": {"end_date": "2027-06-30"}}
    check(f"a very long offer is capped at {W.MAX_DAYS} days", W.campaign_days(long) == W.MAX_DAYS
          and W.campaign_end(long) == sent + dt.timedelta(days=W.MAX_DAYS))
    far = {"sent_at": sent, "visible_until": "9999-12-31"}
    try:
        ok = W.campaign_days(far) == W.MAX_DAYS and W.campaign_end(far) == sent + dt.timedelta(days=W.MAX_DAYS)
    except Exception as e:                       # an OverflowError would be a 500 on every page
        ok = repr(e)
    check("the last day there is (9999-12-31): capped, never a crash", ok is True, ok)
    check("year 1: before the send, so 21", W.campaign_days({"sent_at": sent, "visible_until": "0001-01-01"}) == 21)
    check("not sent yet: no window", W.campaign_end({"kind": "offre"}) is None and W.campaign_days({}) is None)
    check("a string send time and a naive one are read as UTC",
          W.campaign_days({"sent_at": "2026-12-10T09:00:00Z", "visible_until": "2026-12-17"}) == 7
          and W.campaign_days({"sent_at": dt.datetime(2026, 12, 10, 9, 0), "visible_until": "2026-12-17"}) == 7)
    check("a garbled date counts as none: 21", W.campaign_days({"sent_at": sent, "visible_until": "17/12"}) == 21)
    late = dt.datetime(2026, 12, 10, 23, 30, tzinfo=UTC)          # already the 11th in Paris
    check("days are Paris days: sent at 00:30 on the 11th, ends the 17th → 6",
          W.campaign_days({"sent_at": late, "visible_until": "2026-12-17"}) == 6)
    dst = dt.datetime(2026, 10, 20, 8, 0, tzinfo=UTC)
    e = W.campaign_end({"sent_at": dst, "visible_until": "2026-10-25"})
    check("across the clock change (25 oct.): ends 23:59 Paris winter time",
          e.astimezone(dt.timezone(dt.timedelta(hours=1))).hour == 23 and W.campaign_days({"sent_at": dst, "visible_until": "2026-10-25"}) == 5, e)

    print("Un message sans campagne")
    at = sent
    check("a relance with no offer: 21 days", W.message_end(at) == at + dt.timedelta(days=21))
    check("an anniversaire offer valid 7 days: its own end",
          W.message_end(at, at + dt.timedelta(days=7)) == at + dt.timedelta(days=7))
    check("… given as text too", W.message_end(at, (at + dt.timedelta(days=7)).isoformat()) == at + dt.timedelta(days=7))
    check("an end before the message: 21", W.message_end(at, at - dt.timedelta(days=1)) == at + dt.timedelta(days=21))
    check("capped too", W.message_end(at, at + dt.timedelta(days=400)) == at + dt.timedelta(days=W.MAX_DAYS))

    print("Le groupe témoin : quand il est tiré")
    from features import temoin as T
    check("199 clients: nobody held (29 < 30)", T.hold_count(199) == 0)
    check("200 clients: 30 held", T.hold_count(200) == 30)
    check("1 000 clients: 150 held (15 %)", T.hold_count(1000) == 150)
    check("0, one, a few, a negative count: nobody", all(T.hold_count(n) == 0 for n in (0, 1, 3, 40, -5)))
    check("a 6-day offer: nobody, whatever the size", T.hold_count(1000, 6) == 0)
    check("a 7-day offer: drawn", T.hold_count(1000, 7) == 150)
    check("no window given = no date of its own (21 days): drawn", T.hold_count(400) == 60)
    check("an unknown window (None) is « no date »: drawn", T.hold_count(400, None) == 60)
    check("never the whole send, never more than the messaged side",
          all(T.hold_count(n) <= n * 0.15 for n in range(0, 3000, 7)))

    print("\nCe qui est parti avant les nouvelles règles ne bouge pas")
    W._since = dt.datetime(2026, 12, 10, 8, 0, tzinfo=UTC)
    before = dt.datetime(2026, 12, 10, 7, 59, tzinfo=UTC)
    long_offer = {"sent_at": before, "kind": "offre", "offer": {"end_date": "2027-01-31"}}
    check("a campaign sent before: 15 days, whatever its own end", W.campaign_days(long_offer) == 15
          and W.campaign_end(long_offer) == before + dt.timedelta(days=15), W.campaign_end(long_offer))
    check("…a short one too (3-day offer: 15, as it was)",
          W.campaign_days({"sent_at": before, "offer": {"end_date": "2026-12-13"}}) == 15)
    check("…and one with no date (15, not 21)", W.campaign_days({"sent_at": before}) == 15)
    check("a message sent before: 15 days, even with an offer of its own",
          W.message_end(before, "2027-01-31") == before + dt.timedelta(days=15)
          and W.message_end(before) == before + dt.timedelta(days=15))
    after = W._since
    check("sent at the first start or later: the new rules",
          W.campaign_days({"sent_at": after}) == 21 and W.message_end(after) == after + dt.timedelta(days=21))
    check("the longest a message is read: 15 before, 90 after",
          W.longest_after(before) == dt.timedelta(days=15) and W.longest_after(after) == dt.timedelta(days=90))
    check("…what the visits of a period must look back to", W.lookback(before + dt.timedelta(days=3))
          == before + dt.timedelta(days=3) - dt.timedelta(days=15))
    later = after + dt.timedelta(days=200)
    check("…long after: 90 days back", W.lookback(later) == later - dt.timedelta(days=90))
    soon = after + dt.timedelta(days=20)
    check("…just after: back to the first start, or 15 days, whichever is earlier",
          W.lookback(soon) == min(soon - dt.timedelta(days=15), after))

    print("\nLa date des nouvelles règles : écrite une fois, au premier démarrage")
    import mongomock
    db = mongomock.MongoClient().db
    W._since = None
    W.init(db)
    first = W.rules_since()
    check("the first start writes it, about now", first and abs((dt.datetime.now(UTC) - first).total_seconds()) < 60, first)
    W._since = None
    db.platform_settings.update_one({"key": W.SINCE_KEY}, {"$set": {"value": first - dt.timedelta(days=5)}})
    check("a later start reads it back, never moves it on", W.rules_since() == first - dt.timedelta(days=5))
    W._since = None
    W.init(db)
    check("…a second init writes nothing new", W.rules_since() == first - dt.timedelta(days=5)
          and db.platform_settings.count_documents({"key": W.SINCE_KEY}) == 1)

    class Down:
        def __getattr__(self, name):
            raise RuntimeError("no database")
    W._since = None
    W.init(Down())
    got = W.rules_since()
    check("the database down: the fixed date, never a crash, not remembered",
          got == W.FALLBACK_SINCE and W._since is None, got)

    print("\nDes dates au bout du calendrier")
    W._since = dt.datetime(2000, 1, 1, tzinfo=UTC)
    edge = dt.datetime(9999, 12, 31, 22, 59, tzinfo=UTC)
    try:
        ok = (W.campaign_days({"sent_at": edge}) == 0 and W.message_end(edge) >= edge
              and W.lookback(edge) < edge)
    except Exception as e:                              # the preview's 500 (pentest, 2026-12-09)
        ok = repr(e)
    check("sent on 9999-12-31: no crash", ok is True, ok)
    last = dt.datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)       # already next year in Paris
    try:
        ok = W.days_between(last, last) == 0 and W.campaign_days({"sent_at": last, "visible_until": "9999-12-31"}) == 0
    except Exception as e:
        ok = repr(e)
    check("23:59 UTC on 9999-12-31 (no Paris date): no crash", ok is True, ok)
    early = dt.datetime(1, 1, 1, 0, 30, tzinfo=UTC)
    try:
        ok = W.lookback(early) <= early
    except Exception as e:
        ok = repr(e)
    check("a visit in year 1: no crash", ok is True, ok)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
