"""
How long after a message its effect is measured (user, 2026-12-09).

Not a fixed 15 days any more: a campaign is measured over its OWN duration,
the end the owner set — an offer's end date, an event's day, a défi's end,
« Sur la carte jusqu'au » — whatever its length (7, 10, 30 days…). A message
with no date of its own (a relance, a geo push, « Contacter », an old
composer send) is measured over NO_DURATION_DAYS: it has no deadline, so the
longer window favours accuracy.

One window for everything that counts a message's effect — the groupe
témoin, « Clients revenus » / « CA généré » on the campaign, Impact FidClic,
the campaign learning — so a campaign has one count everywhere.

    MIN_TEMOIN_DAYS  a témoin is only drawn when the window is at least this
                     long (a week holds every weekday once).
    MAX_DAYS         the longest window anything is measured over, so an
                     offer « until next year » does not claim every visit of
                     the year (and the look-back stays bounded).

Yesterday's figures never move (user, 2026-12-09: « a live shop's Impact
FidClic must not change »). The new rules apply to what is sent from the first
start of this code on — `rules_since()`, written once in platform_settings by
the first production start. Anything sent before keeps the fixed LEGACY_DAYS
(15) it was counted with, so the past is not recounted (no re-sum burst on the
database) and reading it is as fast as before. `steady_since()` is the same
mark for PR C (2026-12-10: a small send's number pulled toward the average),
`calibrated_since()` for PR D (its clients' habit checked against what
clients like them really did).
"""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

PARIS = ZoneInfo("Europe/Paris")
NO_DURATION_DAYS = 21
MIN_TEMOIN_DAYS = 7
MAX_DAYS = 90
LEGACY_DAYS = 15                # the old fixed window, for what was sent before
SINCE_KEY = "measure_rules_since"
STEADY_KEY = "steady_rules_since"
CALIBRATED_KEY = "calibrated_rules_since"
# when the database cannot be read: the day the rules were decided for
FALLBACK_SINCE = datetime(2026, 12, 10, tzinfo=PARIS).astimezone(timezone.utc)

_db = None
_since: Optional[datetime] = None     # cached once read (tests set it)
_steady: Optional[datetime] = None
_calibrated: Optional[datetime] = None
_FAR = datetime.max.replace(tzinfo=timezone.utc) - timedelta(hours=3)   # still a date in Paris
_NEAR = datetime.min.replace(tzinfo=timezone.utc)


def init(db) -> None:
    global _db
    _db = db


def _mark(key: str) -> Optional[datetime]:
    """When some rules started. Written once (the first start writes it,
    later ones read it); a Vercel preview — it reads the production database —
    never writes it, so a preview cannot start the rules before the merge."""
    try:
        if os.environ.get("VERCEL_ENV", "") != "preview":
            _db.platform_settings.update_one(
                {"key": key}, {"$setOnInsert": {"key": key, "value": datetime.now(timezone.utc)}}, upsert=True)
        doc = _db.platform_settings.find_one({"key": key}, {"_id": 0, "value": 1})
        return aware((doc or {}).get("value"))
    except Exception:
        return None


def rules_since() -> datetime:
    """When the new windows started (see _mark)."""
    global _since
    if _since is None:
        _since = _mark(SINCE_KEY)
    return _since or FALLBACK_SINCE


def steady_since() -> Optional[datetime]:
    """When small sends started being pulled toward the average; None (nothing
    is pulled) before the first start or when the database cannot be read."""
    global _steady
    if _steady is None:
        _steady = _mark(STEADY_KEY)
    return _steady


def calibrated_since() -> Optional[datetime]:
    """When a send's habit started being checked against the shop's ordinary
    days; None (the formula alone) as above."""
    global _calibrated
    if _calibrated is None:
        _calibrated = _mark(CALIBRATED_KEY)
    return _calibrated


def _plus(t: datetime, days: float) -> datetime:
    """t + days, at the calendar's ends without an overflow (a crafted date)."""
    try:
        return t + timedelta(days=days)
    except OverflowError:
        return max(t, _FAR) if days > 0 else _NEAR


def legacy(t: datetime) -> bool:
    """Sent before the new rules: counted the old way, 15 days."""
    return t < rules_since()


def longest_after(t: datetime) -> timedelta:
    """The longest a message sent at t can credit a visit."""
    return timedelta(days=LEGACY_DAYS if legacy(t) else MAX_DAYS)


def lookback(t: datetime) -> datetime:
    """The earliest send that can still credit a visit at t: 15 days back for
    the old messages, 90 for the new ones (never before the first start)."""
    since = rules_since()
    old = _plus(t, -LEGACY_DAYS)
    return min(old, max(since, _plus(t, -MAX_DAYS)))


def aware(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            d = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _day(value: Any) -> Optional[date]:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _end_of(d: date) -> datetime:
    """The last moment of that day in Paris, in UTC (DST-safe). The last day
    there is (9999-12-31) has no next day: it is « far away », capped later."""
    try:
        nxt = datetime.combine(d + timedelta(days=1), datetime.min.time(), tzinfo=PARIS)
        return (nxt - timedelta(microseconds=1)).astimezone(timezone.utc)
    except OverflowError:
        return _FAR


def own_until(c: Dict[str, Any]) -> Optional[datetime]:
    """The end the owner set, or None: an offer's end date, an event's day, a
    défi's end, « Sur la carte jusqu'au » (the same fields the card reads,
    campaign_kinds.window, without its hidden 7-day default)."""
    for d in ((c.get("offer") or {}).get("end_date"), (c.get("event") or {}).get("date"),
              (c.get("defi") or {}).get("end_date"), c.get("visible_until")):
        day = _day(d)
        if day:
            return _end_of(day)
    return None


def _clamp(start: datetime, until: Optional[datetime]) -> datetime:
    if legacy(start):
        return _plus(start, LEGACY_DAYS)
    if until is None or until <= start:
        return _plus(start, NO_DURATION_DAYS)
    return min(until, _plus(start, MAX_DAYS))


def campaign_end(c: Dict[str, Any]) -> Optional[datetime]:
    """When a sent campaign's measure ends; None while it is not sent."""
    sent = aware(c.get("sent_at"))
    return _clamp(sent, own_until(c)) if sent else None


def _paris_date(t: datetime) -> date:
    try:
        return t.astimezone(PARIS).date()
    except OverflowError:                  # 9999-12-31 late at night: Paris is already in year 10000
        return t.astimezone(timezone.utc).date()


def days_between(start: datetime, end: datetime) -> int:
    """Paris calendar days from the send's day to the end's day: a campaign
    sent on the 10th that ends on the 17th lasts 7 days.

    A fixed window (15, 21, 90 × 24 h after the send) is that many days, read
    as such: across a clock change its end is an hour off on the Paris clock,
    so near midnight it falls on the next or the previous date and the
    calendar said 14 or 16 for 15 (CI, 2026-12-23)."""
    whole, rest = divmod(end - start, timedelta(days=1))
    if not rest:
        return max(0, whole)
    return max(0, (_paris_date(end) - _paris_date(start)).days)


def campaign_days(c: Dict[str, Any]) -> Optional[int]:
    sent = aware(c.get("sent_at"))
    if not sent:
        return None
    end = campaign_end(c)
    return days_between(sent, end)


def message_end(at: datetime, until: Any = None) -> datetime:
    """A message outside a campaign (an automation): its offer's end when it
    has one (anniversaire valid N days), else NO_DURATION_DAYS."""
    return _clamp(at, aware(until))
