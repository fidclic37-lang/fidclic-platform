"""
« In an ordinary period, how many of these clients would have come? » — read
in the shop's own past (PR D, user 2026-12-10).

A send with no groupe témoin is set against what its clients would have done
anyway (features/temoin, « ≈ »). campaign_learning's formula alone — a
client's visits spread at random over 180 days — was wrong both ways: the one
who comes every three weeks was « 63 % sure » of the next three weeks, and
the one whose card is ten days old « 88 % sure » of coming back, when few do.
Measured on the past: 12 clients in 100 too few for a steady shop, 30 in 100
too many for a young one.

So the formula is checked against the shop's own last periods of the same
length (a 10-day campaign: the last 10-day periods): clients LIKE these — as
many visits, as long since the last one, as far in their rhythm — how many
really came? A kind rarely seen leans on its neighbours, then on the shop's
own bias, then on the formula.

    left out        the clients a campaign was sent to just before or during
                    that period — unless that is most of them (a shop that
                    writes every week has no other ordinary days)
    bounded         SAMPLE clients, WINDOWS periods, SPAN_DAYS of past
    nothing learnt  a shop under two weeks old, or under MIN_SEEN clients:
                    None, and the caller keeps the formula
"""
from __future__ import annotations

import random
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from features import campaign_learning as CL

SAMPLE = 600                # clients read to learn a shop's ordinary days
WINDOWS = 6                 # past periods looked at …
SPAN_DAYS = 126             # … and how far back they go, in all
FIRST_DAYS = 7              # a shop's first week is not a period
MIN_SEEN = 30               # (client, period) pairs to learn anything
WEIGHT = 10                 # what a kind's neighbours weigh, in clients
MAX_CHANCE = 0.97           # nobody is certain
AFTER_DAYS = 7              # a message still works on them this long after

Cell = Tuple[Any, ...]      # « clients like these »
Seen = Tuple[float, Cell, bool]          # (the formula's chance, like whom, came)

_db = None


def init(db):
    global _db
    _db = db


def _aware(v: Any) -> Optional[datetime]:
    return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)) if isinstance(v, datetime) else None


def periods(first: Optional[datetime], at: datetime, days: float) -> Optional[Tuple[float, int]]:
    """(how long, how many) past periods to look at before `at`: of the
    campaign's own length, shorter when the shop is too young for it."""
    if not first:
        return None
    past = (at - first).total_seconds() / 86400 - FIRST_DAYS
    long = min(days, past)
    if past <= 0 or long < min(days, FIRST_DAYS):
        return None
    return long, int(max(1, min(WINDOWS, SPAN_DAYS // long, past // long)))


def like(times: Sequence[datetime], created: Optional[datetime], at: datetime, days: float) -> Tuple[float, Cell]:
    """(the formula's chance, like whom) of one client at a moment, from
    their visits (sorted) before it."""
    times = sorted(times)
    past = times[bisect_left(times, at - timedelta(days=CL.HABIT_DAYS)):bisect_left(times, at)]
    n = len(past)
    p = CL.habit_chance(created, n, at, days)
    if not n:
        return p, ("0", int(not created or (at - created).days >= 30))
    since = (at - past[-1]).total_seconds() / 86400
    if n <= 2:
        return p, (str(n), 0 if since < 7 else 1 if since < 21 else 2 if since < 45 else 3)
    gap = max(1.0, (past[-1] - past[0]).total_seconds() / 86400 / (n - 1))
    late, turns = since / gap, days / gap
    if late >= 1.5:                                  # their rhythm has passed them by: stopping, or stopped
        return p, ("3", "tard" if late < 3 else "parti")
    due = late + turns                               # 1 = their next visit falls on the period's last day
    return p, ("3", 0 if due < .75 else 1 if due < 1 else 2 if due < 1.25 else 3 if due < 2 else 4)


class Table:
    """What clients like these did, learnt from the past."""

    def __init__(self, seen: Iterable[Seen]):
        self.cells: Dict[Cell, List[float]] = defaultdict(lambda: [0, 0])          # n, came
        groups: Dict[str, List[float]] = defaultdict(lambda: [0, 0.0, 0])          # n, the formula's sum, came
        for p, cell, came in seen:
            for s, add in ((self.cells[cell], (1, came)), (groups[cell[0]], (1, p, came)), (groups[""], (1, p, came))):
                for i, x in enumerate(add):
                    s[i] += x
        self.n = groups[""][0]
        bias = (groups[""][2] + 1) / (groups[""][1] + 1)          # the formula's error, in this shop
        self.bias = {"": bias}
        for g, (n, said, came) in groups.items():
            lean = WEIGHT * said / n if n else 0
            if g and said:
                self.bias[g] = (came + lean * bias) / (said + lean)

    def chance(self, p: float, cell: Cell) -> float:
        around = min(MAX_CHANCE, p * self.bias.get(cell[0], self.bias[""]))
        n, came = self.cells.get(cell, (0, 0))
        return min(MAX_CHANCE, max(0.0, (came + WEIGHT * around) / (n + WEIGHT)))


def chances(tid: str, ids: Sequence[str], at: datetime, days: float) -> Optional[Dict[str, float]]:
    """Each client's chance of coming within `days` of `at` had nothing been
    sent; None when the shop has too little past to tell."""
    oldest = next(iter(_db.visits.find({"tenant_id": tid, "visit_time": {"$lt": at}}, {"_id": 0, "visit_time": 1})
                       .sort("visit_time", 1).limit(1)), None)
    size = periods(_aware((oldest or {}).get("visit_time")), at, days)
    if not size or not ids:
        return None
    long, count = size
    created = {c["id"]: _aware(c.get("created_at"))
               for c in _db.customers.find({"tenant_id": tid}, {"_id": 0, "id": 1, "created_at": 1})}
    sample = sorted(i for i, t in created.items() if t and t < at)
    if len(sample) > SAMPLE:
        sample = random.Random(f"usual:{tid}").sample(sample, SAMPLE)
    lo = at - timedelta(days=CL.HABIT_DAYS + long * count)
    visits: Dict[str, List[datetime]] = defaultdict(list)
    for v in _db.visits.find({"tenant_id": tid, "customer_id": {"$in": list({*sample, *ids})},
                              "visit_time": {"$gte": lo, "$lt": at}}, {"_id": 0, "customer_id": 1, "visit_time": 1}):
        t = _aware(v.get("visit_time"))
        if t:
            visits[v["customer_id"]].append(t)
    for times in visits.values():
        times.sort()
    sent = _messages(tid, set(sample), at - timedelta(days=long * count + AFTER_DAYS), at)
    quiet: List[Seen] = []
    every: List[Seen] = []
    for j in range(1, count + 1):
        start, end = at - timedelta(days=long * j), at - timedelta(days=long * (j - 1))
        for cid in sample:
            if created[cid] >= start:
                continue
            times = visits.get(cid, [])
            row = (*like(times, created[cid], start, long), bisect_left(times, end) > bisect_right(times, start))
            every.append(row)
            if not any(start - timedelta(days=AFTER_DAYS) <= t < end for t in sent.get(cid, ())):
                quiet.append(row)
    seen = quiet if 2 * len(quiet) >= len(every) else every
    if len(seen) < MIN_SEEN:
        return None
    table = Table(seen)
    out = {}
    for cid in ids:
        q = table.chance(*like(visits.get(cid, []), created.get(cid), at, long))
        out[cid] = q if long >= days else min(MAX_CHANCE, 1 - (1 - q) ** (days / long))
    return out


def _messages(tid: str, people: set, lo: datetime, hi: datetime) -> Dict[str, List[datetime]]:
    """When a group campaign was sent to each of these clients."""
    out: Dict[str, List[datetime]] = defaultdict(list)
    for c in _db.campaigns.find({"tenant_id": tid, "sent_at": {"$gte": lo, "$lt": hi}, "recipient_ids.1": {"$exists": True}},
                                {"_id": 0, "recipient_ids": 1, "sent_at": 1}):
        at = _aware(c.get("sent_at"))
        if at:
            for cid in people.intersection(c["recipient_ids"]):
                out[cid].append(at)
    return out
