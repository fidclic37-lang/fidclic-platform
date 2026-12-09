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
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

PARIS = ZoneInfo("Europe/Paris")
NO_DURATION_DAYS = 21
MIN_TEMOIN_DAYS = 7
MAX_DAYS = 90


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
        return datetime.max.replace(tzinfo=timezone.utc) - timedelta(days=2)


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
    if until is None or until <= start:
        return start + timedelta(days=NO_DURATION_DAYS)
    return min(until, start + timedelta(days=MAX_DAYS))


def campaign_end(c: Dict[str, Any]) -> Optional[datetime]:
    """When a sent campaign's measure ends; None while it is not sent."""
    sent = aware(c.get("sent_at"))
    return _clamp(sent, own_until(c)) if sent else None


def days_between(start: datetime, end: datetime) -> int:
    """Paris calendar days from the send's day to the end's day: a campaign
    sent on the 10th that ends on the 17th lasts 7 days."""
    return max(0, (end.astimezone(PARIS).date() - start.astimezone(PARIS).date()).days)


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
