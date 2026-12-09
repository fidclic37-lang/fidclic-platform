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

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
