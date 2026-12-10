"""
Groupe témoin — what FidClic really brings in, measured (user, 2026-10-25).

« CA FidClic » counts every client back after a message, but many would have
come anyway (a regular due back that week). So, on a big enough group send,
15 % of its clients — drawn at random, a new draw every send, so nobody is
left out for good — do NOT get the message. Once the campaign is over both
groups are compared: what the messaged clients spent per head, minus what the
témoin spent per head, times the messaged clients, is « +X € grâce à
FidClic ». The clients who were coming anyway are in both groups alike, so
they cancel out.

    Held back    group campaigns (the composer, Autopilot, Copilote, « a
                 repéré ») and the relance automations (inactifs, géolocali-
                 sation). NEVER: anniversaire, récompense, bienvenue, a message
                 to one client (a group send never escapes by its label).
    When         (user, 2026-12-09) only when the campaign lasts at least
                 MIN_WINDOW_DAYS (7) AND at least MIN_HOLD (30) clients would
                 be in the témoin — about 200 recipients. Below that nobody is
                 held back: 10 témoin clients swing the answer from +14 to −9
                 on a real +3, and a small shop would lose clients for nothing.
                 A relance is one message at a time, so its 15 % keeps being
                 drawn and its témoin fills up over the weeks.
    Window       the campaign's own dates (services/measure_window): its
                 offer's end, its event's day, « Sur la carte jusqu'au »;
                 21 days for a message without a date. The same window as
                 « Clients revenus », « CA généré » and Impact FidClic.
    Always a     under MIN_HOLD matured témoin clients (a relance still
    number       filling up, an old small send) the figure is EXPECTED VS
                 ACTUAL instead: the messaged clients who came, minus the ones
                 their own habit said would come in that window
                 (campaign_learning.habit_chance). Less exact than a témoin,
                 never « pas encore assez de données ».
    No témoin    (PR B, user 2026-12-09) a group campaign that held nobody —
    at all       under 200 clients, under 7 days, or the témoin switched off —
                 gets expected vs actual too. Each client's habit is
                 snapshotted ONCE at the send (`campaign_habits`, from what
                 was known before it), so the figure never moves after. Only
                 sends from the new rules' start (measure_window.rules_since):
                 older ones stay as they were. Pooled with the témoin sends on
                 Analyses › Impact FidClic (« mixte », both parts shown).
    Each visit   in that total a visit counts once (user, 2026-12-09): small
    once         sends to the same clients overlap, so a visit goes to the
                 latest whose window is open, like CA FidClic — and the
                 habit's chance is shared out the same way. A client also in a
                 témoin send: that send keeps the visit (its figure never
                 moves). One campaign's own page keeps its own window.
    Steady       (PR C, user 2026-12-10) a send with no témoin is often tiny:
                 two or three clients change everything. Its own result is
                 mixed with the average of the shop's other sends — weighed as
                 STEADY_CLIENTS clients — else its sector's (3 shops at
                 least, anonymous), else left alone. The real number stays in
                 `raw` (« Comment c'est calculé ? »). Only sends from
                 measure_window.steady_since, the average kept once the
                 campaign is over; never a témoin's figure nor the total.
    Headline     under HEADLINE_EUROS (100 €) the clients come first, the €
                 stays behind « Comment c'est calculé ? » (user, 2026-12-09).
    Owner        ON by default, switchable in Paramètres (« pas mesuré » then);
                 told in the composer, the automation editor, Paramètres and
                 Analyses. Only the counts are shown, never the témoin's
                 names, so the owner cannot message them aside and break it.

    What was     for a send from PR D on, that habit is checked against the
    expected     shop's own ordinary days (features/usual_return), then
                 corrected by what its big sends' témoin — else its
                 sector's — really did (own_check). Frozen at the send.

Campaigns keep the témoin in `campaigns.holdout_ids` (`recipient_ids` stays
« sent to »). Automations write an `automation_log` row with status
« holdout » and no message, so « once per absence » and cool-downs treat the
client as handled, like a sent one.
"""
from __future__ import annotations

import hashlib
import random
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from auth import require_role
from features.platform_access import require_admin
from models import TokenData
from services import measure_window as W

SHARE = 0.15                     # user, 2026-10-25: « 15 % rakho »
MIN_HOLD = 30                    # user, 2026-12-09: « 30 rakh do » — témoin clients for a témoin figure
MIN_WINDOW_DAYS = W.MIN_TEMOIN_DAYS   # user, 2026-12-09: « minimum 1 week k offer k liye »
NO_DURATION_DAYS = W.NO_DURATION_DAYS
HEADLINE_EUROS = 100             # user, 2026-12-09: under 100 €, the clients come first
AUTOMATION_SCENARIOS = {"inactive", "geo"}          # the relance automations
SINGLE_TEMPLATES = {"client", "brain"}              # « Contacter » one client
READERS = ["business_owner", "administrateur", "manager"]

STEADY_CLIENTS = 50              # PR C: how many clients the average weighs in a small send's result
AVG_SENDS, AVG_CLIENTS = 3, 100  # under this, a shop's own average says nothing yet
AVG_DAYS, AVG_MAX_SENDS, AVG_MAX_ROWS = 365, 20, 3000
SECTOR_MIN_SHOPS = 3             # never another shop's own figure
SECTOR_KEY = "send_lift_by_sector"
SECTOR_EVERY, SECTOR_TTL_S = timedelta(hours=24), 600
CHECK_SENDS, CHECK_WEIGHT = 10, 10       # PR D: big sends read to check the expected, and what doubt weighs (clients)
CHECK_MIN, CHECK_MAX = 0.5, 2.0

HABITS = "campaign_habits"       # each no-témoin send's habit, snapshotted at the send

router = APIRouter(tags=["temoin"])
_db = None


def init(db):
    global _db
    _db = db
    from features import usual_return as U
    W.init(db)
    U.init(db)
    try:
        db[HABITS].create_index("campaign_id", unique=True)
        db[HABITS].create_index([("tenant_id", 1), ("held_end", -1)])
    except Exception:
        pass


def _aware(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, str) and v:
        try:
            p = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return p if p.tzinfo else p.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Who is held back
# ---------------------------------------------------------------------------
def enabled(tid: Optional[str]) -> bool:
    if not tid:
        return False
    t = _db.tenants.find_one({"id": tid}, {"_id": 0, "temoin": 1}) or {}
    return (t.get("temoin") or {}).get("enabled", True) is not False


def hold_count(n: int, days: Optional[int] = None) -> int:
    """How many of a send of n clients are held back: 15 %, only when that is
    at least MIN_HOLD and the campaign lasts at least MIN_WINDOW_DAYS (days
    None = no date of its own, NO_DURATION_DAYS). Otherwise nobody."""
    days = NO_DURATION_DAYS if days is None else days
    if days < MIN_WINDOW_DAYS or not isinstance(n, int) or n <= 0:
        return 0
    k = int(n * SHARE)
    return k if k >= MIN_HOLD else 0


def for_campaign(template: Optional[str], n: int = 2) -> bool:
    """Only a message to ONE client is free of the témoin; the « client » /
    « brain » label comes from the request body, so it frees nothing else
    (audit P25: a send to everyone labelled « client » escaped)."""
    return n != 1 or (template or "").split(":")[0] not in SINGLE_TEMPLATES


def split(tid: str, people: Sequence[Dict[str, Any]], seed: str,
          template: Optional[str] = None, days: Optional[int] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(sent, held back) for a group campaign lasting `days` (None: no date of
    its own); nobody held when switched off, for one client, for a campaign
    under a week or a send too small for 30 témoin clients."""
    people = list(people)
    k = hold_count(len(people), days)
    if not k or not for_campaign(template, len(people)) or not enabled(tid):
        return people, []
    rng = random.Random(f"temoin:{seed}")
    held_ids = {c["id"] for c in rng.sample(sorted(people, key=lambda c: c["id"]), k)}
    return [c for c in people if c["id"] not in held_ids], [c for c in people if c["id"] in held_ids]


def holds_automation(tid: str, row: Dict[str, Any], cust_id: str, at: datetime,
                     until: Any = None) -> bool:
    """One relance automation message: is this client the témoin this time?
    A fresh draw per message (the moment is in the key), reproducible. Never
    when the message's offer is valid under MIN_WINDOW_DAYS."""
    if row.get("scenario") not in AUTOMATION_SCENARIOS or not enabled(tid):
        return False
    if W.days_between(at, W.message_end(at, until)) < MIN_WINDOW_DAYS:
        return False
    h = hashlib.sha256(f"{row.get('id')}:{cust_id}:{at.isoformat()}".encode()).digest()
    return int.from_bytes(h[:4], "big") / 2 ** 32 < SHARE


# ---------------------------------------------------------------------------
# What it shows
# ---------------------------------------------------------------------------
Row = Tuple[str, datetime, bool, datetime]        # (client, sent at, held back, window end)


def _rows_campaign(c: Dict[str, Any]) -> List[Row]:
    at = _aware(c.get("sent_at"))
    if not at or not c.get("holdout_ids"):
        return []
    end = W.campaign_end(c)
    return ([(i, at, False, end) for i in c.get("recipient_ids") or []]
            + [(i, at, True, end) for i in c.get("holdout_ids") or []])


def _automation_rows(q: Dict[str, Any]) -> Dict[str, List[Row]]:
    """Per automation, its messages and témoin since its first témoin (sends
    from before had none to compare with), each with its own window."""
    logs = list(_db.automation_log.find({**q, "scenario": {"$in": list(AUTOMATION_SCENARIOS)},
                                         "status": {"$in": ["sent", "holdout"]}},
                                        {"_id": 0, "automation_id": 1, "customer_id": 1, "sent_at": 1, "status": 1,
                                         "tenant_id": 1, "offer_until": 1}))
    first: Dict[str, datetime] = {}
    for g in logs:
        t = _aware(g.get("sent_at"))
        if g.get("status") == "holdout" and t and (g["automation_id"] not in first or t < first[g["automation_id"]]):
            first[g["automation_id"]] = t
    out: Dict[str, List[Row]] = defaultdict(list)
    for g in logs:
        t = _aware(g.get("sent_at"))
        start = first.get(g.get("automation_id"))
        if t and start and t >= start:
            out[g["automation_id"]].append((g["customer_id"], t, g.get("status") == "holdout",
                                            W.message_end(t, g.get("offer_until"))))
    return out


def headline(extra_revenue: Optional[float]) -> str:
    """What the result leads with: the € from HEADLINE_EUROS up, else the
    clients (the € stays in « Comment c'est calculé ? »)."""
    return "euros" if extra_revenue is not None and extra_revenue >= HEADLINE_EUROS else "clients"


Chances = Dict[Tuple[str, datetime], float]      # (client, sent at) → their habit's chance


def _expected(tid: str, rows: List[Row], known: Optional[Chances] = None) -> float:
    """How many of these messaged clients their own habit said would come in
    their message's window anyway — from the send's snapshot when there is
    one (`known`), else read now."""
    known = known or {}
    rest = [r for r in rows if (r[0], r[1]) not in known]
    return sum(known[(r[0], r[1])] for r in rows if (r[0], r[1]) in known) + sum(_chances(tid, rest))


def _chances(tid: str, rows: List[Row]) -> List[float]:
    """Each row's chance the client comes in its window anyway, from their
    visits before the send (campaign_learning's habit, same window)."""
    from features import campaign_learning as CL
    if not rows:
        return []
    ids = list({r[0] for r in rows})
    first = {p["id"]: _aware(p.get("created_at"))
             for p in _db.customers.find({"tenant_id": tid, "id": {"$in": ids}}, {"_id": 0, "id": 1, "created_at": 1})}
    lo = min(r[1] for r in rows) - timedelta(days=CL.HABIT_DAYS)
    hi = max(r[1] for r in rows)
    seen: Dict[str, List[datetime]] = defaultdict(list)
    for v in _db.visits.find({"tenant_id": tid, "customer_id": {"$in": ids}, "visit_time": {"$gte": lo, "$lt": hi}},
                             {"_id": 0, "customer_id": 1, "visit_time": 1}):
        t = _aware(v.get("visit_time"))
        if t:
            seen[v["customer_id"]].append(t)
    out = []
    for cid, at, _, end in rows:
        prior = sum(1 for t in seen.get(cid, []) if at - timedelta(days=CL.HABIT_DAYS) <= t < at)
        out.append(CL.habit_chance(first.get(cid), prior, at, (end - at).total_seconds() / 86400))
    return out


# ---------------------------------------------------------------------------
# A send with no témoin (PR B)
# ---------------------------------------------------------------------------
def small_send(c: Dict[str, Any]) -> bool:
    """A group campaign (2+ clients) sent with nobody held back, from the new
    rules' start — the ones measured by expected vs actual alone."""
    at = _aware((c or {}).get("sent_at"))
    return bool(at and not c.get("holdout_ids") and len(c.get("recipient_ids") or []) >= 2
                and at >= W.rules_since())


def _small_rows(c: Dict[str, Any]) -> List[Row]:
    at = _aware(c.get("sent_at"))
    end = W.campaign_end(c)
    return [(i, at, False, end) for i in c.get("recipient_ids") or []]


def snapshot(tid: str, c: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What this send's clients would have done anyway, written once (at the
    send, or the first time it is read) from the visits before it — never
    rewritten. A big send keeps its held clients' alone, to check the
    expected against (own_check)."""
    if not c or not c.get("id") or c.get("tenant_id") not in (None, tid):
        return None
    if not small_send(c):
        return _held_snapshot(tid, c)
    q = {"tenant_id": tid, "campaign_id": c["id"]}
    have = _db[HABITS].find_one(q, {"_id": 0})
    if have:
        return have
    rows = _small_rows(c)
    doc = {**q, "sent_at": rows[0][1], "n": len(rows), "taken_at": _now(), "basis": "habitudes"}
    usual = _usual(tid, c, [r[0] for r in rows])
    if usual:
        check = _check(tid, rows[0][1])
        doc.update(basis="boutique", **({"check": check} if check else {}))
        from features import usual_return as U
        by = [min(U.MAX_CHANCE, usual[r[0]] * (check or {}).get("factor", 1.0)) for r in rows]
    else:
        by = _chances(tid, rows)
    p = [[r[0], round(x, 6)] for r, x in zip(rows, by)]
    doc.update(p=p, expected=sum(x for _, x in p))
    return _keep(q, doc)


def _keep(q: Dict[str, Any], doc: Dict[str, Any]) -> Dict[str, Any]:
    try:
        _db[HABITS].update_one(q, {"$setOnInsert": doc}, upsert=True)
    except Exception:
        pass                                     # two first reads at once: either row is right
    return _db[HABITS].find_one(q, {"_id": 0}) or doc


# ---------------------------------------------------------------------------
# The expected, checked against what really happens (PR D)
# ---------------------------------------------------------------------------
def _usual(tid: str, c: Dict[str, Any], ids: List[str]) -> Optional[Dict[str, float]]:
    """Each client's chance from the shop's own ordinary days; None for a send
    from before these rules, or when they cannot tell (the formula stays)."""
    since, at = W.calibrated_since(), _aware(c.get("sent_at"))
    if since is None or at < since:
        return None
    from features import usual_return as U
    try:
        return U.chances(tid, ids, at, (W.campaign_end(c) - at).total_seconds() / 86400)
    except Exception as exc:
        print(f"temoin: ordinary days skipped for {c.get('id')}: {exc}")
        return None


def _held_snapshot(tid: str, c: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What was expected of the clients a big send holds back: they get no
    message, so what they really do shows how right it was."""
    if len(c.get("holdout_ids") or []) < MIN_HOLD or not _aware(c.get("sent_at")):
        return None
    q = {"tenant_id": tid, "campaign_id": c["id"]}
    have = _db[HABITS].find_one(q, {"_id": 0})
    usual = None if have else _usual(tid, c, c["holdout_ids"])
    if not usual:
        return have
    return _keep(q, {**q, "sent_at": _aware(c["sent_at"]), "held_end": W.campaign_end(c), "taken_at": _now(),
                     "held": [[cid, round(usual[cid], 6)] for cid in c["holdout_ids"]]})


def own_check(tid: str, at: datetime) -> Optional[float]:
    """How many of this shop's held clients came for one expected, over its
    last big sends finished by `at`; None under MIN_HOLD of them."""
    sends = list(_db[HABITS].find({"tenant_id": tid, "held_end": {"$gt": at - timedelta(days=AVG_DAYS), "$lte": at}},
                                  {"_id": 0, "held": 1, "sent_at": 1, "held_end": 1}
                                  ).sort("held_end", -1).limit(CHECK_SENDS))
    rows: List[Row] = [(cid, _aware(s["sent_at"]), True, _aware(s["held_end"])) for s in sends for cid, _ in s.get("held") or []]
    if len(rows) < MIN_HOLD:
        return None
    said = sum(float(x) for s in sends for _, x in s["held"])
    came = measure(tid, rows, at)["temoin"]["came"]
    return round(min(CHECK_MAX, max(CHECK_MIN, (came + CHECK_WEIGHT) / (said + CHECK_WEIGHT))), 3)


def _check(tid: str, at: datetime) -> Optional[Dict[str, Any]]:
    """What the big sends' témoin says of the expected: the shop's own, else
    its sector's (never said which shops)."""
    own = own_check(tid, at)
    if own is not None:
        return {"source": "boutique", "factor": own}
    from features import client_brain as CB
    t = _db.tenants.find_one({"id": tid}, {"_id": 0, "sector": 1}) or {}
    of = _sector_doc().get("check", {}).get(CB.sector_key(t.get("sector")))
    return {"source": "secteur", "factor": of} if of is not None else None


def _known(c: Dict[str, Any], snap: Optional[Dict[str, Any]]) -> Chances:
    at = _aware(c.get("sent_at"))
    return {(cid, at): float(x) for cid, x in (snap or {}).get("p") or []}


Spans = Dict[Tuple[str, datetime], List[Tuple[datetime, datetime]]]   # (client, sent at) → the moments it answers for


def _one_a_day(rows: Iterable[Row]) -> List[Row]:
    """Several sends to one client on one day (Paris) are one message: from
    the first, until the last of their windows ends."""
    days: Dict[Tuple[str, Any], List[datetime]] = {}
    for cid, at, _, end in rows:
        s = days.setdefault((cid, at.astimezone(W.PARIS).date()), [at, end])
        s[0], s[1] = min(s[0], at), max(s[1], end)
    return [(cid, at, False, end) for (cid, _), (at, end) in days.items()]


def _minus(span: Tuple[datetime, datetime], cuts: Iterable[Tuple[datetime, datetime]]) -> List[Tuple[datetime, datetime]]:
    """What is left of one span (start, end] once `cuts` (sorted) are out."""
    at, end = span
    out = []
    for a, b in cuts:
        if a >= end:
            break
        if b <= at:
            continue
        if a > at:
            out.append((at, a))
        at = max(at, b)
    if at < end:
        out.append((at, end))
    return out


def _own_time(rows: Iterable[Row], taken: Dict[str, List[Tuple[datetime, datetime]]]) -> Spans:
    """The moments each message answers for, so a visit belongs to one: the
    client's latest whose window is open, outside what a témoin send already
    counts for them (`taken`)."""
    per: Dict[str, List[Row]] = defaultdict(list)
    for r in rows:
        per[r[0]].append(r)
    out: Spans = {}
    for cid, mine in per.items():
        cuts = sorted(taken.get(cid) or [])
        later: List[Tuple[datetime, datetime]] = []      # what the later ones cover, the earliest last
        for _, at, _, end in sorted(mine, key=lambda r: r[1], reverse=True):
            spans = _minus((at, end), reversed(later))
            out[(cid, at)] = [x for sp in spans for x in _minus(sp, cuts)] if cuts else spans
            while later and later[-1][0] <= end:         # merged: each is passed over once
                end = max(end, later.pop()[1])
            later.append((at, end))
    return out


def _small_part(tid: str, since: datetime, until: datetime, now: datetime, keep) -> Dict[str, Any]:
    """The period's sends that held nobody, from the new rules' start: each
    visit counted once, whatever period it is read in (the sends around the
    period are read too)."""
    start = max(since, W.rules_since())
    fields = {"_id": 0, "id": 1, "tenant_id": 1, "recipient_ids": 1, "holdout_ids": 1, "sent_at": 1, "kind": 1,
              "offer": 1, "event": 1, "defi": 1, "visible_until": 1}

    def small(lo, hi):
        return [c for c in _db.campaigns.find({"tenant_id": tid, "sent_at": {"$gte": lo, "$lt": hi},
                                               "holdout_ids.0": {"$exists": False}}, fields) if small_send(c)]

    # a day earlier too: a message of that same day may have begun before
    mine = small(start - timedelta(days=1), until) if start < until else []
    rows = [r for c in mine for r in _small_rows(c) if keep(r)]
    part = measure(tid, [], now)
    if any(start <= r[1] for r in rows):
        hi = min(max(r[3] for r in rows), now)           # nothing after it can take one of their visits
        if until < hi:
            rows += [r for c in small(until, hi) for r in _small_rows(c) if keep(r)]
        msgs = _one_a_day(rows)
        counted = [r for r in msgs if start <= r[1] < until]
        people = {r[0] for r in counted}
        spans = _own_time((r for r in msgs if r[0] in people), _taken(tid, people, start, hi))
        # wholly inside another's window: nothing to measure
        counted = [r for r in counted if spans[(r[0], r[1])]]
        snaps = {s["campaign_id"]: s for s in _db[HABITS].find(
            {"tenant_id": tid, "campaign_id": {"$in": [c["id"] for c in mine]}}, {"_id": 0})}
        whole: Dict[Tuple[str, datetime], Tuple[float, float]] = {}    # the send's chance, over how long
        for c in mine:
            at = _aware(c.get("sent_at"))
            long = max(86400.0, (W.campaign_end(c) - at).total_seconds())   # habit_chance's window, a day at least
            for k, p in _known(c, snaps.get(c["id"]) or snapshot(tid, c)).items():
                whole[k] = (p, long)
        known: Chances = {}
        for cid, at, _, _ in counted:
            if (cid, at) in whole:
                p, long = whole[(cid, at)]
                own = sum((b - a).total_seconds() for a, b in spans[(cid, at)])
                known[(cid, at)] = 1 - (1 - p) ** (own / long)
        part = measure(tid, counted, now, known, spans)
    part["method"] = "attendus"
    return part


def _taken(tid: str, people: set, start: datetime, hi: datetime) -> Dict[str, List[Tuple[datetime, datetime]]]:
    """The moments a send WITH a témoin already counts those clients' visits."""
    rng = {"$gte": W.lookback(start), "$lt": hi}
    out: Dict[str, List[Tuple[datetime, datetime]]] = defaultdict(list)
    for c in _db.campaigns.find({"tenant_id": tid, "sent_at": rng, "holdout_ids.0": {"$exists": True}},
                                {"_id": 0, "recipient_ids": 1, "sent_at": 1, "kind": 1, "offer": 1,
                                 "event": 1, "defi": 1, "visible_until": 1}):
        at, end = _aware(c["sent_at"]), W.campaign_end(c)
        for cid in people.intersection(c.get("recipient_ids") or []):
            out[cid].append((at, end))
    for rows in _automation_rows({"tenant_id": tid, "sent_at": rng}).values():
        for cid, at, held, end in rows:
            if not held and cid in people:
                out[cid].append((at, end))
    return out


def _why(c: Dict[str, Any]) -> str:
    """Why nobody was held back: too short, too small, or switched off."""
    d = W.campaign_days(c)
    if (NO_DURATION_DAYS if d is None else d) < MIN_WINDOW_DAYS:
        return "short"
    return "small" if not hold_count(len(c.get("recipient_ids") or []), d) else "off"


def measure(tid: str, rows: Iterable[Row], now: Optional[datetime] = None,
            known: Optional[Chances] = None, spans: Optional[Spans] = None) -> Dict[str, Any]:
    """Both groups' return and spend in each message's own window — only the
    messages whose window is over — and the difference it made. Under
    MIN_HOLD témoin clients: expected vs actual, still a number. `spans`:
    only the moments each message answers for (_own_time)."""
    now = now or _now()
    rows = list(rows)
    done = [r for r in rows if r[3] <= now]
    pending = len(rows) - len(done)
    g = {False: {"n": 0, "came": 0, "revenue": 0.0}, True: {"n": 0, "came": 0, "revenue": 0.0}}
    if done:
        ids = list({r[0] for r in done})
        lo = min(r[1] for r in done)
        hi = max(r[3] for r in done)
        visits: Dict[str, List[Tuple[datetime, float]]] = defaultdict(list)
        for v in _db.visits.find({"tenant_id": tid, "customer_id": {"$in": ids}, "visit_time": {"$gte": lo, "$lte": hi}},
                                 {"_id": 0, "customer_id": 1, "visit_time": 1, "amount_paid": 1}):
            t = _aware(v.get("visit_time"))
            if t:
                visits[v["customer_id"]].append((t, float(v.get("amount_paid") or 0)))
        for cid, at, held, end in done:
            own = spans[(cid, at)] if spans is not None else [(at, end)]
            mine = [a for t, a in visits.get(cid, []) if any(x < t <= y for x, y in own)]
            s = g[held]
            s["n"] += 1
            s["came"] += bool(mine)
            s["revenue"] += sum(mine)
    out = _figures(g[False], g[True], pending)
    if not out["enough"] and g[False]["n"]:
        sent = g[False]
        exp = _expected(tid, [r for r in done if not r[2]], known)
        more = sent["came"] - exp
        per_visitor = sent["revenue"] / sent["came"] if sent["came"] else 0.0
        out.update(method="attendus", expected_clients=round(exp, 1), extra_clients=round(more),
                   extra_revenue=round(more * per_visitor, 2), points=round(100 * more / sent["n"], 1))
        out["headline"] = headline(out["extra_revenue"])
    return out


def _figures(sent: Dict[str, Any], hold: Dict[str, Any], pending: int = 0) -> Dict[str, Any]:
    def side(s):
        n = s["n"]
        return {"n": n, "came": s["came"], "rate": round(100 * s["came"] / n, 1) if n else None,
                "revenue": round(s["revenue"], 2), "per_client": round(s["revenue"] / n, 2) if n else None}
    a, b = side(sent), side(hold)
    enough = b["n"] >= MIN_HOLD and a["n"] > 0
    extra = round((a["per_client"] - b["per_client"]) * a["n"], 2) if a["n"] and b["n"] else None
    extra_visits = round((a["came"] / a["n"] - b["came"] / b["n"]) * a["n"]) if a["n"] and b["n"] else None
    return {"sent": a, "temoin": b, "pending": pending, "enough": enough, "min_hold": MIN_HOLD,
            "method": "temoin", "extra_revenue": extra, "extra_clients": extra_visits, "headline": headline(extra),
            "points": round(a["rate"] - b["rate"], 1) if a["rate"] is not None and b["rate"] is not None else None,
            "window_days": None, "no_duration_days": NO_DURATION_DAYS, "share": int(SHARE * 100)}


def campaign_block(tid: str, c: Dict[str, Any], now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """The campaign detail's « Groupe témoin » — or, for a send that held
    nobody, its expected vs actual: counts, never names."""
    if not c.get("holdout_ids"):
        return _small_block(tid, c, now) if small_send(c) else None
    out = measure(tid, _rows_campaign(c), now)
    end = W.campaign_end(c)
    out["counts"] = {"sent": len(c.get("recipient_ids") or []), "temoin": len(c["holdout_ids"])}
    out["window_days"] = W.campaign_days(c)
    out["ready_on"] = end.isoformat() if end else None
    return out


def _small_block(tid: str, c: Dict[str, Any], now: Optional[datetime]) -> Dict[str, Any]:
    snap = snapshot(tid, c)
    out = measure(tid, _small_rows(c), now, _known(c, snap))
    end = W.campaign_end(c)
    out.update(method="attendus", why=_why(c), window_days=W.campaign_days(c),
               basis=(snap or {}).get("basis") or "habitudes",
               ready_on=end.isoformat() if end else None,
               counts={"sent": len(c.get("recipient_ids") or []), "temoin": 0})
    return _steady(tid, c, out)


# ---------------------------------------------------------------------------
# An odd number on a small send, pulled toward the average (PR C)
# ---------------------------------------------------------------------------
def pulled(more: float, n: int, came: int, average: float) -> float:
    """`more` clients brought by a send to n, mixed with the average (clients
    brought per 100) weighing STEADY_CLIENTS clients. Never more than came."""
    if n <= 0:
        return 0.0
    return min((more + STEADY_CLIENTS * average / 100) * n / (n + STEADY_CLIENTS), float(came))


def shop_average(tid: str, before: datetime, but: Optional[str] = None) -> Optional[float]:
    """Clients brought per 100 messaged, over this shop's last group sends
    finished by `before`; None under AVG_SENDS sends or AVG_CLIENTS clients."""
    held: List[Row] = []
    small: List[Row] = []
    known: Chances = {}
    picked = []
    sure = W.calibrated_since()
    if sure and before < sure:
        sure = None
    for c in _db.campaigns.find({"tenant_id": tid, "sent_at": {"$gte": before - timedelta(days=AVG_DAYS), "$lt": before}},
                                {"_id": 0, "id": 1, "recipient_ids": 1, "holdout_ids": 1, "sent_at": 1, "kind": 1,
                                 "offer": 1, "event": 1, "defi": 1, "visible_until": 1}
                                ).sort("sent_at", -1).limit(3 * AVG_MAX_SENDS):
        if c.get("id") == but or len(c.get("recipient_ids") or []) < 2 or W.campaign_end(c) > before:
            continue
        if sure and not c.get("holdout_ids") and _aware(c["sent_at"]) < sure:
            continue                                 # its expected was the formula's, wrong (PR D)
        picked.append(c)
        if c.get("holdout_ids"):
            held += _rows_campaign(c)
        else:
            small += _small_rows(c)
        if len(picked) >= AVG_MAX_SENDS or (len(picked) >= AVG_SENDS and len(held) + len(small) >= AVG_MAX_ROWS):
            break
    if len(picked) < AVG_SENDS or sum(1 for r in held + small if not r[2]) < AVG_CLIENTS:
        return None
    snaps = {s["campaign_id"]: s for s in _db[HABITS].find(
        {"tenant_id": tid, "campaign_id": {"$in": [c["id"] for c in picked if c.get("id")]}}, {"_id": 0})}
    for c in picked:
        if not c.get("holdout_ids"):
            known.update(_known(c, snaps.get(c.get("id"))))
    n, brought = 0, 0.0
    for m in (measure(tid, held, before), measure(tid, small, before, known)):
        if m["sent"]["n"] and m["points"] is not None:
            n += m["sent"]["n"]
            brought += m["points"] * m["sent"]["n"]
    return brought / n if n else None


_sector_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _sector_doc() -> Dict[str, Any]:
    hit = _sector_cache.get("doc")
    if hit and time.monotonic() - hit[0] < SECTOR_TTL_S:
        return hit[1]
    doc = _db.platform_settings.find_one({"key": SECTOR_KEY}, {"_id": 0, "by": 1, "check": 1}) or {}
    _sector_cache["doc"] = (time.monotonic(), doc)
    return doc


def _sector_averages() -> Dict[str, float]:
    return _sector_doc().get("by") or {}


def learn_sectors(now: Optional[datetime] = None) -> Dict[str, float]:
    """Each sector's average: the middle shop's, every shop weighing the
    same, SECTOR_MIN_SHOPS at least. Stored with no shop in it."""
    from features import client_brain as CB
    now = now or _now()
    shops: Dict[str, List[str]] = defaultdict(list)
    for t in _db.tenants.find({}, {"_id": 0, "id": 1, "sector": 1}):
        key = CB.sector_key(t.get("sector"))
        if t.get("id") and key != "other":               # « other » is not a trade
            shops[key].append(t["id"])
    by: Dict[str, float] = {}
    check: Dict[str, float] = {}                         # PR D: what their big sends' témoin says of the expected
    for key, ids in shops.items():
        if len(ids) < SECTOR_MIN_SHOPS:
            continue
        got = [a for a in (shop_average(i, now) for i in ids) if a is not None]
        if len(got) >= SECTOR_MIN_SHOPS:
            by[key] = round(median(got), 2)
        said = [f for f in (own_check(i, now) for i in ids) if f is not None]
        if len(said) >= SECTOR_MIN_SHOPS:
            check[key] = round(median(said), 3)
    _db.platform_settings.update_one({"key": SECTOR_KEY}, {"$set": {"key": SECTOR_KEY, "by": by, "check": check, "at": now}}, upsert=True)
    _sector_cache.clear()
    return by


def learn_due(now: Optional[datetime] = None) -> Optional[Dict[str, float]]:
    """The tick's call: the sectors, relearned once a day."""
    now = now or _now()
    W.steady_since(), W.calibrated_since()               # start the rules with the first tick
    at = _aware((_db.platform_settings.find_one({"key": SECTOR_KEY}, {"_id": 0, "at": 1}) or {}).get("at"))
    return None if at and now - at < SECTOR_EVERY else learn_sectors(now)


def _average(tid: str, c: Dict[str, Any], end: datetime) -> Dict[str, Any]:
    """What this finished send is pulled toward: {"source": "shop" | "sector"
    | None, "points"}. Found once, then kept on its habit row."""
    q = {"tenant_id": tid, "campaign_id": c.get("id")}
    have = (_db[HABITS].find_one(q, {"_id": 0, "steady": 1}) or {}).get("steady")
    if isinstance(have, dict):
        return have
    own = shop_average(tid, end, c.get("id"))
    if own is not None:
        out: Dict[str, Any] = {"source": "shop", "points": round(own, 2)}
    else:
        from features import client_brain as CB
        t = _db.tenants.find_one({"id": tid}, {"_id": 0, "sector": 1}) or {}
        of = _sector_averages().get(CB.sector_key(t.get("sector")))
        out = {"source": "sector", "points": of} if of is not None else {"source": None, "points": None}
    try:
        _db[HABITS].update_one({**q, "steady": {"$exists": False}}, {"$set": {"steady": out}})
        have = (_db[HABITS].find_one(q, {"_id": 0, "steady": 1}) or {}).get("steady")
    except Exception:
        pass
    return have if isinstance(have, dict) else out       # two first reads at once: the one kept


def _steady(tid: str, c: Dict[str, Any], out: Dict[str, Any]) -> Dict[str, Any]:
    """A finished small send's result, pulled toward the average; what really
    happened (sent, expected) stays, its own difference in `raw`."""
    since, n = W.steady_since(), out["sent"]["n"]
    if out["pending"] or not n or since is None or _aware(c.get("sent_at")) < since:
        return out
    avg = _average(tid, c, W.campaign_end(c))
    if not avg.get("source"):
        return out
    came = out["sent"]["came"]
    more = pulled(came - out["expected_clients"], n, came, float(avg["points"]))
    per_visitor = out["sent"]["revenue"] / came if came else 0.0
    out["raw"] = {k: out[k] for k in ("extra_clients", "extra_revenue", "points")}
    # the sector's figure is other shops': said, never shown
    out["steady"] = {"source": avg["source"], "points": round(avg["points"], 1) if avg["source"] == "shop" else None}
    out.update(extra_clients=round(more), extra_revenue=round(more * per_visitor, 2), points=round(100 * more / n, 1))
    out["headline"] = headline(out["extra_revenue"])
    return out


def _empty(m: Dict[str, Any]) -> bool:
    return not m["sent"]["n"] and not m["temoin"]["n"] and not m["pending"]


def _pool(a: Dict[str, Any], b: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The témoin sends' figure (a) with the no-témoin sends' (b): one total,
    « mixte » when a témoin measured part of it, both parts kept."""
    if b is None or _empty(b):
        return dict(a)                           # copies: one part may sit in two totals (by)
    if _empty(a):
        return dict(b)
    has_a, has_b = a.get("extra_clients") is not None, b.get("extra_clients") is not None
    out = dict(a if has_a or not has_b else b)
    out["pending"] = a["pending"] + b["pending"]
    out["parts"] = {"temoin": a, "attendus": b}
    if not (has_a and has_b):
        return out
    n, came = a["sent"]["n"] + b["sent"]["n"], a["sent"]["came"] + b["sent"]["came"]
    revenue = round(a["sent"]["revenue"] + b["sent"]["revenue"], 2)
    extra = round((a.get("extra_revenue") or 0) + (b.get("extra_revenue") or 0), 2)
    clients = (a.get("extra_clients") or 0) + (b.get("extra_clients") or 0)
    out.update(method="mixte" if a.get("method") == "temoin" else "attendus",
               sent={"n": n, "came": came, "rate": round(100 * came / n, 1) if n else None,
                     "revenue": revenue, "per_client": round(revenue / n, 2) if n else None},
               extra_revenue=extra, extra_clients=clients, headline=headline(extra),
               points=round(100 * clients / n, 1) if n else None,
               expected_clients=round((b.get("expected_clients") or 0)
                                      + (a.get("expected_clients") or 0 if a.get("method") == "attendus" else 0), 1))
    return out


def automation_block(tid: str, automation_id: str, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    rows = _automation_rows({"tenant_id": tid, "automation_id": automation_id}).get(automation_id)
    if not rows:
        return None
    out = measure(tid, rows, now)
    out["counts"] = {"sent": sum(1 for r in rows if not r[2]), "temoin": sum(1 for r in rows if r[2])}
    return out


def period(tid: str, since: datetime, until: datetime, now: Optional[datetime] = None,
           customer_ids: Optional[set] = None) -> Dict[str, Any]:
    """Analyses › Impact FidClic: every measured send of the period, pooled,
    and split by campagnes / automatisations."""
    now = now or _now()
    rng = {"$gte": since, "$lt": until}
    keep = (lambda r: r[0] in customer_ids) if customer_ids is not None else (lambda r: True)
    camp_rows: List[Row] = []
    for c in _db.campaigns.find({"tenant_id": tid, "sent_at": rng, "holdout_ids.0": {"$exists": True}},
                                {"_id": 0, "recipient_ids": 1, "holdout_ids": 1, "sent_at": 1, "kind": 1, "offer": 1,
                                 "event": 1, "defi": 1, "visible_until": 1}):
        camp_rows += [r for r in _rows_campaign(c) if keep(r)]
    auto_rows = [r for rows in _automation_rows({"tenant_id": tid, "sent_at": rng}).values() for r in rows if keep(r)]
    part = _small_part(tid, since, until, now, keep)      # the sends that held nobody (PR B)
    out = _pool(measure(tid, camp_rows + auto_rows, now), part)
    out["by"] = {"campagnes": _pool(measure(tid, camp_rows, now), part),
                 "automatisations": measure(tid, auto_rows, now)}
    out["enabled"] = enabled(tid)
    return out


# ---------------------------------------------------------------------------
# Paramètres › Groupe témoin
# ---------------------------------------------------------------------------
class TemoinIn(BaseModel):
    enabled: bool


@router.get("/api/owner/temoin")
def get_settings(token_data: TokenData = Depends(require_role(READERS, partial_ok=True))):
    return {"enabled": enabled(token_data.tenant_id), "share": int(SHARE * 100), "min_hold": MIN_HOLD,
            "min_window_days": MIN_WINDOW_DAYS, "no_duration_days": NO_DURATION_DAYS,
            "can_edit": token_data.role == "business_owner"}


@router.put("/api/owner/temoin")
def put_settings(body: TemoinIn, token_data: TokenData = Depends(require_role(["business_owner"]))):
    _db.tenants.update_one({"id": token_data.tenant_id},
                           {"$set": {"temoin": {"enabled": bool(body.enabled), "changed_at": _now()}}})
    return {"enabled": bool(body.enabled)}


# ---------------------------------------------------------------------------
# Super admin › Précision: the uplift journal, every shop, by sector
# ---------------------------------------------------------------------------
@router.get("/api/admin/ai/uplift")
def admin_uplift(_: TokenData = Depends(require_admin("ai"))):
    now = _now()
    sectors: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"shops": set(), "sends": 0, "rows": []})
    tenants = {t["id"]: (t.get("sector") or "autre") for t in _db.tenants.find({}, {"_id": 0, "id": 1, "sector": 1})}
    for c in _db.campaigns.find({"holdout_ids.0": {"$exists": True}},
                                {"_id": 0, "tenant_id": 1, "recipient_ids": 1, "holdout_ids": 1, "sent_at": 1,
                                 "kind": 1, "offer": 1, "event": 1, "defi": 1, "visible_until": 1}):
        s = sectors[tenants.get(c["tenant_id"], "autre")]
        s["shops"].add(c["tenant_id"])
        s["sends"] += 1
        s["rows"].append((c["tenant_id"], _rows_campaign(c)))
    for aid, rows in _automation_rows({}).items():
        a = _db.automations.find_one({"id": aid}, {"_id": 0, "tenant_id": 1}) or {}
        tid = a.get("tenant_id")
        if not tid:
            continue
        s = sectors[tenants.get(tid, "autre")]
        s["shops"].add(tid)
        s["sends"] += 1
        s["rows"].append((tid, rows))
    out = []
    total = {False: {"n": 0, "came": 0, "revenue": 0.0}, True: {"n": 0, "came": 0, "revenue": 0.0}}
    for sector, s in sorted(sectors.items()):
        g = {False: {"n": 0, "came": 0, "revenue": 0.0}, True: {"n": 0, "came": 0, "revenue": 0.0}}
        pending = 0
        for tid, rows in s["rows"]:
            m = measure(tid, rows, now)
            pending += m["pending"]
            for held, key in ((False, "sent"), (True, "temoin")):
                for k in ("n", "came", "revenue"):
                    g[held][k] += m[key][k]
                    total[held][k] += m[key][k]
        f = _figures(g[False], g[True], pending)
        out.append({"sector": sector, "shops": len(s["shops"]), "sends": s["sends"], **f,
                    "per_100": round(f["extra_revenue"] / f["sent"]["n"] * 100, 2)
                    if f["extra_revenue"] is not None and f["sent"]["n"] else None})
    return {"sectors": out, "total": _figures(total[False], total[True]),
            "share": int(SHARE * 100), "no_duration_days": NO_DURATION_DAYS, "min_hold": MIN_HOLD}
