"""
La mémoire du Copilote (user, 2026-10-30: « jitna max yaad rakh sake »).

Every message of the chat is kept for good (`copilot_chats`, never deleted).
What a question carries to the model:

    Ce que FidClic IA retient   the facts this account told it (« je ferme le
                                lundi », « ma cible : les étudiants ») — the
                                owner sees, edits and deletes them
                                (Paramètres › Préférences, and the Copilote)
    a summary                   of the conversation older than the recent part
    the recent conversation     in full, up to a size budget — never « the
                                last 10 »: short messages all fit

Facts come two ways: at once when the message says so (« Retiens que… »),
and from the regular pass (the tick, every 15 min), where the model reads
the new messages once and keeps what lasts. The same pass sums up the part
of the conversation that left the recent window.

Each account has its own memory, on every plan (user: « sab plans, har
account »). Phone numbers and e-mails never reach the model: they are hidden
in everything sent to it and in every fact kept (user: names yes, phone and
e-mail never). Nothing here may break the chat or the tick.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from pymongo.errors import DuplicateKeyError

from auth import require_role
from models import TokenData

router = APIRouter(tags=["copilot-memory"])
_db = None

RECENT_CHARS = 24_000      # the recent conversation, in full (~6 000 tokens)
SUMMARY_CHARS = 6_000      # the summary of the older one
MEMO_CHARS = 8_000         # « Ce que FidClic IA retient », newest first
FACT_MAX = 300             # one fact
FACTS_MAX = 2_000          # per account — far beyond what anyone tells
EXTRACT_CHUNK = 12_000     # characters of messages read per model call
PASS_CALLS = 60            # model calls per pass at most (the tick stays short)
PASS_SECONDS = 120.0       # …and its time: what is left waits for the next pass
PASS_WORKERS = 6           # model calls at once (only the calls: the database stays in one thread)
ACCOUNT_MESSAGES = 400     # one account's new messages read in one pass
ROLES = ["business_owner", "administrateur", "manager", "staff"]
RULES_V = 2                # the kinds of firm facts a line was read for (2: full days and days to fill)
PER_READ = 10               # lines read for their firm facts by one « lire maintenant »
LINES_PER_DAY = 30         # lines written or rewritten per account: each one is read by the model
READS_PER_DAY = 20         # « lire maintenant » per account: beyond, the regular pass reads

EXTRACT_MARK = "FAITS_DURABLES"
SUMMARY_MARK = "RESUME_CONVERSATION"

_EXTRACT_SYSTEM = (
    f"[{EXTRACT_MARK}] Tu lis des messages qu'un commerçant a écrits à son assistant FidClic IA. "
    "Relève UNIQUEMENT les faits durables sur son commerce ou ses préférences : horaires et fermetures, "
    "clientèle visée, offres et habitudes, ton souhaité, contraintes, objectifs, équipe. Ignore les "
    "questions, les demandes ponctuelles et les chiffres du moment. Ne recopie jamais un numéro de "
    "téléphone ni une adresse e-mail. Ne répète pas un fait déjà connu. Réponds UNIQUEMENT par un "
    "tableau JSON d'objets {\"fait\": phrase courte en français (12 mots au plus), \"message\": numéro du "
    "message d'où il vient}, ou [] s'il n'y a rien."
)
_SUMMARY_SYSTEM = (
    f"[{SUMMARY_MARK}] Tu tiens le résumé des conversations entre un commerçant et son assistant FidClic IA. "
    "On te donne le résumé précédent et la suite de la conversation : rends le nouveau résumé, en "
    "français, 250 mots au plus. Garde ses décisions, ses préférences, ses questions récurrentes, les "
    "campagnes évoquées et les chiffres cités avec leur période. Pas de numéro de téléphone ni d'e-mail."
)


def init(db):
    global _db
    _db = db
    try:
        db.copilot_memory.create_index([("tenant_id", 1), ("by", 1), ("at", -1)])
        db.copilot_memory_state.create_index([("tenant_id", 1), ("by", 1)], unique=True)
        db.copilot_chats.create_index([("tenant_id", 1), ("by", 1), ("at", -1)])
        db.copilot_chats.create_index([("role", 1), ("memo", 1), ("at", 1)])
    except Exception:
        pass


def NOW() -> datetime:                      # the clock (tests set it)
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# the pure part
# ---------------------------------------------------------------------------
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# « karim [at] mail [dot] fr », « karim (at) mail.fr », « karim arobase mail point fr », « karim at gmail dot com »
_AT = r"(?:\s*[\[(]\s*(?:at|@|arobase)\s*[\])]\s*|\s+(?:at|arobase)\s+)"
_DOT = r"(?:\s*[\[(]\s*(?:dot|point|\.)\s*[\])]\s*|\s+(?:dot|point)\s+|\.)"
_EMAIL_SPOKEN = re.compile(rf"[\w.+-]+{_AT}[\w-]+(?:{_DOT}[\w-]+)+", re.IGNORECASE)
_PHONE = re.compile(r"(?<![\w/])(?:(?:\+|00)\d{1,3}[\s.\-]?)?\(?0?\d\)?(?:[\s.\-]?\d{2}){4}(?![\w/])")
# abroad: + or 00, then 8 to 15 digits however they are grouped (+44 20 7946 0958, +1 (415) 555-2671)
_PHONE_INTL = re.compile(r"(?<![\w/])(?:\+|00)\s?\d[\d\s.\-()]{5,24}\d(?![\w/])")
# in words: six number words or more in a row (« zéro six douze trente-quatre… »)
_NUM_WORD = (r"(?:z[ée]ro|une?|deux|trois|quatre|cinq|six|sept|huit|neuf|dix|onze|douze|treize|quatorze|quinze|"
             r"seize|vingts?|trente|quarante|cinquante|soixante|cents?)")
_PHONE_WORDS = re.compile(rf"\b{_NUM_WORD}(?:[\s,\-]+(?:et[\s\-]+)?{_NUM_WORD}){{5,}}\b", re.IGNORECASE)
_EXPLICIT = re.compile(
    r"^\s*(?:retiens(?:\s+bien)?|souviens[\s-]+toi|rappelle[\s-]+toi|n['’]oublie\s+pas|note\s+bien|note(?=\s+que\b)|"
    r"garde\s+en\s+t[eê]te|m[ée]morise)\s*(?:que\s+|qu['’]|:\s*|,\s*)?(?P<fact>.+?)\s*[.!]*\s*$",
    re.IGNORECASE | re.DOTALL)


def scrub(text: str) -> str:
    """The text with every phone number and e-mail hidden."""
    t = _EMAIL.sub("[e-mail]", text or "")
    t = _EMAIL_SPOKEN.sub("[e-mail]", t)
    t = _PHONE_INTL.sub(lambda m: "[téléphone]" if 8 <= sum(c.isdigit() for c in m.group(0)) <= 15 else m.group(0), t)
    t = _PHONE.sub("[téléphone]", t)
    return _PHONE_WORDS.sub("[téléphone]", t)


def explicit(message: str) -> Optional[str]:
    """« Retiens que je ferme le lundi » → « je ferme le lundi »."""
    m = _EXPLICIT.match(message or "")
    if not m:
        return None
    fact = m.group("fact").strip()
    return fact if len(fact) >= 3 else None


def _fold(s: str) -> str:
    s = "".join(ch for ch in unicodedata.normalize("NFD", (s or "").lower()) if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _clean_fact(text: str) -> str:
    return re.sub(r"\s+", " ", scrub(text or "")).strip()


# ---------------------------------------------------------------------------
# the facts
# ---------------------------------------------------------------------------
def facts(tid: str, by: Optional[str]) -> List[Dict[str, Any]]:
    return list(_db.copilot_memory.find({"tenant_id": tid, "by": by}, {"_id": 0}).sort("at", -1).limit(FACTS_MAX))


def store_named(tid: str, text: str) -> Tuple[Optional[str], bool]:
    """(the establishment a sentence names in full — « au Café Nord, le
    samedi… » —, whether a word of a name leaves a doubt). A lone word
    (« le nord de la ville ») decides nothing: the owner is asked (user,
    2026-12-10)."""
    from features import team_access as TA
    stores = TA.stores(tid)
    if len(stores) < 2:
        return None, False
    said = f" {_fold(text)} "
    name = {s["id"]: _fold(s["name"]) for s in stores}
    full = [i for i, n in name.items() if " " in n and f" {n} " in said]       # a one-word name is a lone word too
    full = [i for i in full if not any(j != i and f" {name[i]} " in f" {name[j]} " for j in full)]
    if full:
        return (full[0], False) if len(full) == 1 else (None, False)
    words = {i: {w for w in n.split() if len(w) >= 3 and w not in ("les", "des", "aux", "sur", "rue", "une")} for i, n in name.items()}
    own = [i for i, ws in words.items() if set(said.split()) & (ws - set().union(*(o for j, o in words.items() if j != i)))]
    return None, 0 < len(own) < len(stores)


def add(tid: str, by: Optional[str], text: str, source: str,
        src_at: Optional[List[datetime]] = None, store: Optional[str] = None, store_said: bool = False) -> Optional[Dict[str, Any]]:
    """Keep a fact, once. None when it is already known or there is no room.
    `store_said`: the account chose the establishment itself (none: all)."""
    t = _clean_fact(text)[:FACT_MAX]
    if len(t) < 3 or not by:
        return None
    key, doubt = _fold(t), False
    if not store and not store_said:
        store, doubt = store_named(tid, t)
    for f in facts(tid, by):
        if _fold(f.get("text")) == key and f.get("store") == store:
            return None
    if _db.copilot_memory.count_documents({"tenant_id": tid, "by": by}) >= FACTS_MAX:
        return None
    now = NOW()
    doc = {"id": uuid.uuid4().hex, "tenant_id": tid, "by": by, "text": t, "source": source, "at": now, "updated_at": now,
           "store": store,                           # the establishment it is about; None: the whole shop
           "store_ok": bool(store) or store_said,    # known; else the account is asked
           **({"store_doubt": True} if doubt else {}),   # it may be about one only: it changes nothing until answered
           "src_at": list(src_at or []),             # the messages it came from: deleting it forgets them
           "rules": rules_of(t), "rules_by": "regle"}   # firm facts at once; the model refines them next pass
    # the same line twice at the same moment: the database keeps one
    uid = hashlib.sha1(f"{tid}|{by}|{store or ''}|{key}".encode()).hexdigest()
    try:
        _db.copilot_memory.insert_one({**doc, "_id": uid})
    except DuplicateKeyError:
        kept = _db.copilot_memory.find_one({"_id": uid}, {"_id": 0, "text": 1, "store": 1})
        if kept and _fold(kept.get("text")) == key and kept.get("store") == store:
            return None
        _db.copilot_memory.insert_one(dict(doc))     # that line was rewritten since: its first words are free
    return doc


def link(doc: Optional[Dict[str, Any]], at: datetime) -> None:
    """The chat's « Retiens que… »: the fact came from this message."""
    if doc:
        _db.copilot_memory.update_one({"id": doc["id"]}, {"$addToSet": {"src_at": at}})


def _has_words(text: str) -> bool:
    return len(_fold(text).split()) >= 2


def forget(f: Dict[str, Any]) -> int:
    """A fact deleted or rewritten leaves everything the model reads: the
    messages it came from (and FidClic IA's reply to each), any message of
    this account that says it word for word, and the summary — rebuilt by
    the regular pass without them. The owner's own history keeps the text,
    marked « oublié »."""
    tid, by = f["tenant_id"], f["by"]
    ats = set(a for a in (f.get("src_at") or []) if isinstance(a, datetime))
    key = _fold(f.get("text"))
    if _has_words(f.get("text") or ""):
        for m in _db.copilot_chats.find({"tenant_id": tid, "by": by, "role": "user", "forgotten": {"$ne": True}},
                                        {"_id": 0, "text": 1, "at": 1}):
            if key in _fold(m.get("text")):
                ats.add(m["at"])
    n = 0
    for at in ats:
        n += _db.copilot_chats.update_many({"tenant_id": tid, "by": by, "role": "user", "at": at},
                                           {"$set": {"forgotten": True, "memo": True}}).modified_count
        nxt = _db.copilot_chats.find_one({"tenant_id": tid, "by": by, "role": "assistant", "at": {"$gt": at}},
                                         {"_id": 0, "at": 1}, sort=[("at", 1)])
        if nxt and isinstance(nxt.get("at"), datetime) and isinstance(at, datetime) and \
                _aware(nxt["at"]) - _aware(at) <= timedelta(minutes=2):
            _db.copilot_chats.update_many({"tenant_id": tid, "by": by, "role": "assistant", "at": nxt["at"]},
                                          {"$set": {"forgotten": True}})
    _db.copilot_memory_state.update_one({"tenant_id": tid, "by": by},
                                        {"$set": {"summary": "", "upto_at": None, "rebuild": True, "at": NOW()}},
                                        upsert=True)
    return n


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _public(f: Dict[str, Any]) -> Dict[str, Any]:
    at = f.get("updated_at") or f.get("at")
    return {"id": f["id"], "text": f["text"], "source": f.get("source") or "chat", "store": f.get("store"),
            "at": at.isoformat() if isinstance(at, datetime) else at}


# ---------------------------------------------------------------------------
# what a question carries
# ---------------------------------------------------------------------------
def _account(tid: str, by: Optional[str], owner: bool, view_by: Optional[str] = None) -> Dict[str, Any]:
    """The account's conversation. Messages from before accounts were told
    apart belong to the owner (as in the chat's history). What a super admin
    wrote in « Accéder au compte » is never the owner's: only that super
    admin's own session reads it back."""
    own = [{"by": by}, {"by": {"$exists": False}}, {"by": None}] if owner else [{"by": by}]
    seen = [{"view_by": {"$exists": False}}] + ([{"view_by": view_by}] if view_by else [])
    return {"tenant_id": tid, "$and": [{"$or": own}, {"$or": seen}]}


def _window(q: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[datetime]]:
    """The recent conversation, newest kept first until the budget is spent;
    returned oldest first, with the date of its oldest message."""
    out: List[Dict[str, Any]] = []
    used = 0
    q = {"$and": [q, {"forgotten": {"$ne": True}}]}
    for m in _db.copilot_chats.find(q, {"_id": 0, "role": 1, "text": 1, "at": 1}).sort("at", -1):
        n = len(m.get("text") or "") + 16
        if out and used + n > RECENT_CHARS:
            break
        out.append(m)
        used += n
    out.reverse()
    return out, (out[0].get("at") if out else None)


def _state(tid: str, by: Optional[str]) -> Dict[str, Any]:
    return _db.copilot_memory_state.find_one({"tenant_id": tid, "by": by}, {"_id": 0}) or {}


def context(tid: str, by: Optional[str], owner: bool, view_by: Optional[str] = None) -> str:
    """The memory block put before the shop's figures, all scrubbed."""
    parts: List[str] = []
    kept, used = [], 0
    mine = facts(tid, by)
    names = _names_for(tid, mine)
    for f in mine:
        line = f"- {scrub(f['text'])}{_where(f, names)}"
        if used + len(line) > MEMO_CHARS:
            break
        kept.append(line)
        used += len(line) + 1
    if kept:
        parts.append("Ce que FidClic IA retient sur ce commerçant (ce qu'il t'a dit, à respecter) :\n" + "\n".join(kept))
    summary = (_state(tid, by).get("summary") or "").strip()
    if summary:
        parts.append("Résumé des conversations plus anciennes :\n" + scrub(summary)[:SUMMARY_CHARS])
    recent, _ = _window(_account(tid, by, owner, view_by))
    if recent:
        lines = [f"{'Commerçant' if m.get('role') == 'user' else 'FidClic IA'} : {scrub(m.get('text') or '')}" for m in recent]
        parts.append("Conversation récente (de la plus ancienne à la plus récente) :\n" + "\n".join(lines))
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# the regular pass (the tick)
# ---------------------------------------------------------------------------
def _llm_ready() -> bool:
    try:
        from services import llm
        return bool(llm._force_complete) or llm.is_configured()
    except Exception:
        return False


def _ask(system: str, user: str, max_tokens: int, tid: Optional[str] = None) -> Optional[str]:
    from services import llm
    return llm.complete(system, user, max_tokens=max_tokens, temperature=0.2, feature="copilot_memory", tenant_id=tid)


def _json_facts(text: str) -> List[Tuple[str, Optional[int]]]:
    """[(fact, message number or None)] — objects {fait, message}, or plain
    strings from an older or looser answer."""
    m = re.search(r"\[.*\]", text or "", re.DOTALL)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except Exception:
        return []
    out: List[Tuple[str, Optional[int]]] = []
    for x in data if isinstance(data, list) else []:
        if isinstance(x, dict):
            t, n = str(x.get("fait") or x.get("fact") or "").strip(), x.get("message")
            out.append((t, n if isinstance(n, int) else None)) if t else None
        elif isinstance(x, (str, int, float)) and str(x).strip():
            out.append((str(x).strip(), None))
    return out


def _owners(tids: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for u in _db.users.find({"tenant_id": {"$in": tids}, "role": "business_owner"}, {"_id": 0, "tenant_id": 1, "email": 1}):
        out.setdefault(u["tenant_id"], u.get("email"))
    return out


def _backfill_owner() -> int:
    """Messages from before accounts were told apart become the owner's."""
    q = {"$or": [{"by": {"$exists": False}}, {"by": None}]}
    tids = list({m["tenant_id"] for m in _db.copilot_chats.find(q, {"_id": 0, "tenant_id": 1}).limit(5000) if m.get("tenant_id")})
    n = 0
    for tid, email in _owners(tids).items():
        if email:
            n += _db.copilot_chats.update_many({"tenant_id": tid, **q}, {"$set": {"by": email}}).modified_count
    return n


def _chunks(msgs: List[Dict[str, Any]], size: int) -> List[List[Dict[str, Any]]]:
    out: List[List[Dict[str, Any]]] = []
    cur: List[Dict[str, Any]] = []
    used = 0
    for m in msgs:
        n = len(m.get("text") or "") + 16
        if cur and used + n > size:
            out.append(cur)
            cur, used = [], 0
        cur.append(m)
        used += n
    if cur:
        out.append(cur)
    return out


def _run(jobs: List[Tuple[Any, ...]], deadline: float) -> List[Optional[str]]:
    """The model calls of a pass, PASS_WORKERS at a time — only the calls:
    the database is read and written by the caller. A job not started
    before the deadline is skipped (None) and waits for the next pass; a
    call that fails is an exception in its slot."""
    def one(job):
        if _mono() > deadline:
            return _SKIP
        try:
            return _ask(*job)
        except Exception as exc:              # noqa: BLE001 — the slot says it failed
            return exc
    if not jobs:
        return []
    with ThreadPoolExecutor(max_workers=min(PASS_WORKERS, len(jobs))) as pool:
        return list(pool.map(one, jobs))


_SKIP = object()
_mono = time.monotonic       # the pass's clock (tests set it: a slow CI machine must not decide)


def _pending_accounts(limit: int) -> List[Tuple[str, str]]:
    """The accounts with new messages, the longest waiting first."""
    rows = _db.copilot_chats.aggregate([
        {"$match": {"role": "user", "memo": {"$exists": False}, "by": {"$nin": [None]}, "view_by": {"$exists": False}}},
        {"$group": {"_id": {"t": "$tenant_id", "b": "$by"}, "first": {"$min": "$at"}}},
        {"$sort": {"first": 1}}, {"$limit": limit}])
    return [(r["_id"]["t"], r["_id"]["b"]) for r in rows if r["_id"].get("t") and r["_id"].get("b")]


def _extract_pass(accounts: List[Tuple[str, str]], budget: List[int], deadline: float, out: Dict[str, Any]) -> None:
    """Each account's new messages read together (in chunks when long),
    every account's first chunk before anyone's second."""
    per: List[List[Tuple[str, str, List[Dict[str, Any]]]]] = []
    for tid, by in accounts:
        msgs = list(_db.copilot_chats.find({"tenant_id": tid, "by": by, "role": "user", "memo": {"$exists": False},
                                            "view_by": {"$exists": False}},
                                           {"_id": 0, "text": 1, "at": 1}).sort("at", 1).limit(ACCOUNT_MESSAGES))
        per.append([(tid, by, c) for c in _chunks(msgs, EXTRACT_CHUNK)])
    order = [job for rnd in range(max((len(x) for x in per), default=0)) for x in per if rnd < len(x) for job in [x[rnd]]]
    order = order[:max(0, budget[0])]
    prompts = []
    for tid, by, chunk in order:
        known = "\n".join(f"- {scrub(f['text'])}" for f in facts(tid, by)[:200]) or "(aucun)"
        body = "\n".join(f"{i}. {scrub(m.get('text') or '')}" for i, m in enumerate(chunk, 1))
        prompts.append((_EXTRACT_SYSTEM, f"Faits déjà connus :\n{known}\n\nNouveaux messages du commerçant :\n{body}", 300, tid))
    replies = _run(prompts, deadline)
    for (tid, by, chunk), reply in zip(order, replies):
        if reply is _SKIP:
            continue
        budget[0] -= 1
        if reply is None or isinstance(reply, Exception):
            out["failures"] += 1                  # the messages wait for the next pass
            continue
        for f, n in _json_facts(reply)[:20]:
            src = [chunk[n - 1]["at"]] if n and 1 <= n <= len(chunk) else []
            out["facts"] += add(tid, by, f, "chat", src) is not None
        _db.copilot_chats.update_many({"tenant_id": tid, "by": by, "role": "user", "at": {"$in": [m["at"] for m in chunk]}},
                                      {"$set": {"memo": True}})


def _summary_job(tid: str, by: str) -> Optional[Tuple[List[Dict[str, Any]], Tuple[str, str, int]]]:
    """The next part of the account's conversation to sum up: what left the
    recent window since the last summary."""
    _recent, oldest = _window({"tenant_id": tid, "by": by, "view_by": {"$exists": False}})
    if oldest is None:
        return None
    st = _state(tid, by)
    q: Dict[str, Any] = {"tenant_id": tid, "by": by, "at": {"$lt": oldest}, "view_by": {"$exists": False},
                         "forgotten": {"$ne": True}}
    if st.get("upto_at"):
        q["at"]["$gt"] = st["upto_at"]
    msgs = list(_db.copilot_chats.find(q, {"_id": 0, "role": 1, "text": 1, "at": 1}).sort("at", 1).limit(400))
    chunk = _chunks(msgs, EXTRACT_CHUNK)[:1]
    if not chunk:
        return None
    body = "\n".join(f"{'Commerçant' if m.get('role') == 'user' else 'FidClic IA'} : {scrub(m.get('text') or '')}"
                     for m in chunk[0])
    prev = st.get("summary") or "(aucun)"
    return chunk[0], (_SUMMARY_SYSTEM, f"Résumé précédent :\n{prev}\n\nSuite de la conversation :\n{body}", 600)


def _summary_pass(accounts: List[Tuple[str, str]], budget: List[int], deadline: float, out: Dict[str, Any]) -> None:
    """Rounds: one part per account at a time (each part builds on the
    summary before it), until done, out of calls or out of time."""
    todo = list(accounts)
    while todo and budget[0] > 0 and _mono() < deadline:
        jobs = []
        for tid, by in todo[:budget[0]]:
            j = _summary_job(tid, by)
            if j:
                jobs.append((tid, by, j[0], (*j[1], tid)))
            else:                                  # caught up: a rebuild after « oublier » is done
                _db.copilot_memory_state.update_one({"tenant_id": tid, "by": by, "rebuild": True}, {"$unset": {"rebuild": ""}})
        if not jobs:
            break
        replies = _run([j[3] for j in jobs], deadline)
        todo = []
        for (tid, by, chunk, _job), reply in zip(jobs, replies):
            if reply is _SKIP:
                continue
            budget[0] -= 1
            if reply is None or isinstance(reply, Exception) or not str(reply).strip():
                out["failures"] += 1
                continue
            _db.copilot_memory_state.update_one({"tenant_id": tid, "by": by},
                                                {"$set": {"summary": scrub(str(reply).strip())[:SUMMARY_CHARS],
                                                          "upto_at": chunk[-1]["at"], "at": NOW()}}, upsert=True)
            out["summaries"] += 1
            todo.append((tid, by))


def learn_due(now: Optional[datetime] = None) -> Dict[str, Any]:
    """The tick's call: each account's new messages read once for facts, the
    older conversation summed up. At most PASS_CALLS model calls and
    PASS_SECONDS; a model that does not answer leaves the messages for the
    next pass."""
    out: Dict[str, Any] = {"owners": 0, "facts": 0, "summaries": 0, "failures": 0}
    try:
        out["owners"] = _backfill_owner()
    except Exception:
        out["failures"] += 1
    if not _llm_ready():
        return out
    deadline = _mono() + PASS_SECONDS
    budget = [PASS_CALLS]
    accounts = _pending_accounts(PASS_CALLS)
    for st in _db.copilot_memory_state.find({"rebuild": True}, {"_id": 0, "tenant_id": 1, "by": 1}).limit(PASS_CALLS):
        if (st["tenant_id"], st["by"]) not in accounts:     # a summary to rebuild after « oublier »
            accounts.append((st["tenant_id"], st["by"]))
    try:
        _extract_pass(accounts, budget, deadline, out)
    except Exception:
        out["failures"] += 1
    try:
        _summary_pass(accounts, budget, deadline, out)
    except Exception:
        out["failures"] += 1
    try:
        _rules_pass(budget, deadline, out)
    except Exception:
        out["failures"] += 1
    try:
        _ideas_pass(budget, deadline, out)
    except Exception:
        out["failures"] += 1
    out["accounts"] = len(accounts)
    return out


# ---------------------------------------------------------------------------
# « Ce que FidClic IA retient » partout (user, 2026-10-30, PR 3)
#
# The owner's facts are the shop's truth; the account's own come with them;
# automatic work (Autopilote) reads the owner's. Every AI that writes reads
# memory_block(); the pages that advise by rules read constraints() through
# features/reco_ranking: a closed day's offer is not shown, advice for the
# clients the shop aims at goes up, an offer it does not want goes down.
# ---------------------------------------------------------------------------
WEEKDAYS_FR = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
TARGETS = {
    "etudiants": ("etudiant",),
    "familles": ("famille", "parents", "enfant"),
    "seniors": ("senior", "retraite", "personnes agees"),
    "jeunes": ("jeune", "ado"),
    "professionnels": ("professionnel", "entreprise", "salarie", "bureau"),
    "quartier": ("quartier", "voisin", "habitant", "locaux", "moins de 2 km", "a proximite", "a cote"),
    "touristes": ("touriste", "vacancier"),
    "nouveaux": ("nouveaux clients", "nouveau client"),
    "fideles": ("fidele", "habitue", "regulier"),
    "inactifs": ("inactif", "ne viennent plus", "perdus", "decroch"),
}
AVOID = {
    "offres": ("promo", "remise", "reduction", "rabais", "solde", "offre", "gratuit", "cadeau"),
    "anniversaires": ("anniversaire",),
    "parrainage": ("parrainage", "parrain"),
    "avis_google": ("avis google", "avis"),
    "relances": ("relance", "relancer"),
}
_AIM = re.compile(r"cibl|vise|viser|clientele|surtout|principalement|majoritairement|beaucoup d|attir|touch|public|pour les")
_NO = re.compile(r"\b(?:pas|jamais|sans|aucune?|evit\w*|refus\w*|interdit\w*|ne veu\w* pas|n'aime pas|ne fais pas|stop)\b")
RULES_MARK = "FAITS_FERMES"
_RULES_SYSTEM = (
    f"[{RULES_MARK}] Un commerçant a dit cette phrase à son assistant. Extrais les faits fermes, en JSON "
    "UNIQUEMENT : {\"jours_fermes\": [jours en minuscules parmi lundi…dimanche où le commerce est FERMÉ], "
    "\"cible\": [clientèles qu'il VISE parmi " + ", ".join(TARGETS) + "], \"eviter\": [ce qu'il NE VEUT PAS "
    "proposer parmi " + ", ".join(AVOID) + " — pour TOUS les jours], \"jours_pleins\": [jours où il a déjà assez de monde, ou où il "
    "ne veut pas d'offre], \"jours_a_remplir\": [jours trop calmes, où il veut plus de monde]}. Les jours en français, en "
    "minuscules ; « en semaine » : lundi à vendredi. Listes vides si la phrase ne le dit pas clairement."
)


def _words(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9']+", " ", "".join(
        ch for ch in unicodedata.normalize("NFD", (text or "").lower()) if unicodedata.category(ch) != "Mn")) + " "


def rules_of(text: str) -> Dict[str, List[Any]]:
    """The firm facts a sentence says, by rules (at once; the model refines
    them in the regular pass): {jours_fermes, jours_pleins, jours_a_remplir:
    [0-6], cible: [...], eviter: [...]}."""
    from services import said_days
    w = _words(text)
    days = said_days.read(text)
    cible = sorted(k for k, kws in TARGETS.items() if any(kw in w for kw in kws)) if _AIM.search(w) else []
    eviter = sorted(k for k, kws in AVOID.items() if any(kw in w for kw in kws)) if _NO.search(w) else []
    if days["full"] and "offres" in eviter:          # « pas de promo le samedi »: that day's, not every day's
        eviter.remove("offres")
    return {"jours_fermes": days["closed"], "jours_pleins": days["full"], "jours_a_remplir": days["fill"],
            "cible": cible, "eviter": eviter}


def _clean_rules(data: Any, text: str = "") -> Optional[Dict[str, List[Any]]]:
    """The model's reading, words outside the lists dropped; what it left out
    is read by rules."""
    if not isinstance(data, dict):
        return None
    own = rules_of(text)

    def listed(k: str) -> Optional[List[Any]]:
        return data[k] if isinstance(data.get(k), list) else None

    def days(k: str) -> List[int]:
        v = listed(k)
        return own[k] if v is None else sorted({WEEKDAYS_FR.index(d.lower()) for d in v if isinstance(d, str) and d.lower() in WEEKDAYS_FR})

    def words(k: str, known: Dict[str, Any]) -> List[str]:
        v = listed(k)
        return own[k] if v is None else sorted({x for x in v if isinstance(x, str) and x in known})
    out: Dict[str, List[Any]] = {k: days(k) for k in ("jours_fermes", "jours_pleins", "jours_a_remplir")}
    out["jours_pleins"] = [d for d in out["jours_pleins"] if d not in out["jours_fermes"]]
    out["jours_a_remplir"] = [d for d in out["jours_a_remplir"] if d not in out["jours_fermes"] + out["jours_pleins"]]
    return {**out, "cible": words("cible", TARGETS), "eviter": words("eviter", AVOID)}


def _rules(f: Dict[str, Any]) -> Dict[str, List[Any]]:
    """A line's firm facts; one read before full days existed is completed by rules."""
    r = f.get("rules")
    if not r:
        return rules_of(f.get("text") or "")
    return r if "jours_pleins" in r else {**rules_of(f.get("text") or ""), **r}


def _owner(tid: str) -> Optional[str]:
    u = _db.users.find_one({"tenant_id": tid, "role": "business_owner"}, {"_id": 0, "email": 1}, sort=[("created_at", 1)])
    return (u or {}).get("email")


def shop_facts(tid: str, by: Optional[str]) -> List[Dict[str, Any]]:
    """The owner's facts (the shop's truth), then the account's own."""
    owner = _owner(tid)
    out, seen = [], set()
    for who in [owner] + ([by] if by and by != owner else []):
        for f in facts(tid, who) if who else []:
            k = (_fold(f.get("text")), f.get("store"))
            if k not in seen:
                seen.add(k)
                out.append(f)
    return out


def _store_names(tid: str) -> Dict[str, str]:
    from features import team_access as TA
    return {s["id"]: s["name"] for s in TA.stores(tid)}


def _names_for(tid: str, said: List[Dict[str, Any]]) -> Dict[str, str]:
    return _store_names(tid) if any(f.get("store") or f.get("store_doubt") for f in said) else {}


def _where(f: Dict[str, Any], names: Dict[str, str]) -> str:
    """« (Café Nord uniquement) », when the shop has several establishments."""
    if len(names) < 2:
        return ""
    if f.get("store") in names:
        return f" ({names[f['store']]} uniquement)"
    return " (établissement à préciser)" if f.get("store_doubt") else ""


def memory_block(tid: str, by: Optional[str]) -> str:
    """What every AI that writes is told — scrubbed, within MEMO_CHARS."""
    lines, used = [], 0
    said = shop_facts(tid, by)
    names = _names_for(tid, said)
    for f in said:
        line = f"- {scrub(f['text'])}{_where(f, names)}"
        if used + len(line) > MEMO_CHARS:
            break
        lines.append(line)
        used += len(line) + 1
    return ("Ce que le commerçant a dit à FidClic IA (à respecter) :\n" + "\n".join(lines)) if lines else ""


def about(tid: str, said: List[Dict[str, Any]], stores: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """The lines that speak of these establishments (None: the whole shop,
    where a line about one of several does not hold)."""
    if not any(f.get("store") or f.get("store_doubt") for f in said):
        return said
    ids = list(_store_names(tid))
    here = set(stores or []) if stores else (set(ids) if len(ids) < 2 else set())
    return [f for f in said if (f["store"] in here if f.get("store") else not f.get("store_doubt") or len(ids) < 2)]


def constraints(tid: str, by: Optional[str] = None, stores: Optional[List[str]] = None) -> Dict[str, Any]:
    """{closed, full, fill: {0-6}, targets, avoid: {...}, said: {(kind, value):
    fact text}, effects: {idea: (multiplier or None, fact text)}, ideas: [...]}."""
    out: Dict[str, Any] = {"closed": set(), "full": set(), "fill": set(), "targets": set(), "avoid": set(), "said": {},
                           "effects": {}, "ideas": []}
    said = about(tid, shop_facts(tid, by), stores)
    for f in said:
        r = _rules(f)
        for kind, key in (("closed", "jours_fermes"), ("full", "jours_pleins"), ("fill", "jours_a_remplir"),
                          ("targets", "cible"), ("avoid", "eviter")):
            for v in r.get(key) or []:
                out[kind].add(v)
                out["said"].setdefault((kind, v), f["text"])
    out["full"] -= out["closed"]
    out["fill"] -= out["closed"] | out["full"]
    if said:
        try:                                        # what the model read in the owner's lines (features/memory_ideas)
            from features import memory_ideas as MI
            out.update(MI.current(tid, said))
        except Exception as exc:
            print(f"copilot_memory: ideas unavailable ({exc})")
    return out


_KEY_TARGETS = {"relance_inactifs": {"inactifs"}, "a_risque": {"inactifs"}, "etudiants": {"etudiants"}, "proximite": {"quartier"}, "offre_locale": {"quartier"}, "seconde_visite": {"nouveaux"},
                "one_timers": {"nouveaux"}, "nouveaux_j7": {"nouveaux"}, "loyal": {"fideles"}, "palier_vip": {"fideles"},
                "familles": {"familles"}, "seniors": {"seniors"}}
_KEY_AVOID = {"offre_jour": {"offres"}, "offre_moment": {"offres"}, "happy_hour": {"offres"}, "heures_creuses": {"offres"},
              "anniversaire": {"anniversaires"}, "anniversaires_semaine": {"anniversaires"}, "anniversaire_auto": {"anniversaires"}, "anniversaires": {"anniversaires"}, "avis_google": {"avis_google"},
              "parrainage": {"parrainage"}, "relance_inactifs": {"relances"}, "a_risque": {"relances"}}


def _item_text(item: Dict[str, Any]) -> str:
    return _words(" ".join(str(item.get(k)) for k in ("title", "subtitle", "label", "description", "desc", "text")
                           if isinstance(item.get(k), str)))


def _item_days(item: Dict[str, Any], text: str) -> set:
    cta = item.get("cta") if isinstance(item.get("cta"), dict) else {}
    for v in (cta.get("day"), item.get("day"), item.get("weekday")):
        if isinstance(v, int) and 0 <= v <= 6:
            return {v}
    to = item.get("to") or cta.get("to")
    if isinstance(to, str) and (m := re.search(r"[?&]day=(\d)", to)):
        return {int(m.group(1))}
    days = {i for i, d in enumerate(WEEKDAYS_FR) if re.search(rf"\b{d}s?\b", text)}
    if re.search(r"\bweek ?end", text):
        days |= {5, 6}
    return days


def item_effect(item: Dict[str, Any], keys: Any, cons: Dict[str, Any]) -> Tuple[Optional[float], Optional[str]]:
    """(multiplier, « Selon ce que vous avez dit : … ») — None: not shown (an
    advice for a day the shop is closed or full, an idea the model found useless)."""
    full, fill, effects = cons.get("full") or set(), cons.get("fill") or set(), cons.get("effects") or {}
    if not (cons["closed"] or cons["targets"] or cons["avoid"] or full or fill or effects):
        return 1.0, None
    text = _item_text(item)
    days = _item_days(item, text)
    if days and days <= cons["closed"] | full:
        return None, None
    titled = _words(str(item.get("title") or item.get("label") or ""))
    refused = set().union(*(_KEY_AVOID.get(k, set()) for k in ([keys] if isinstance(keys, str) or keys is None else keys) if k)) | {
        k for k, kws in AVOID.items() if any(kw in titled for kw in kws)}
    if refused & cons["avoid"]:                      # « jamais de promo » means never (user, 2026-12-10)
        return None, None
    said = lambda kind, v: f"Selon ce que vous avez dit : « {scrub(cons['said'][(kind, v)])} »"   # noqa: E731
    keys = {k for k in ([keys] if isinstance(keys, str) or keys is None else keys) if k}   # its template and its own key
    read = [effects[k] for k in keys if k in effects]          # what the model read in the owner's words
    if any(m is None for m, _t in read):
        return None, None
    targets = set().union(*(_KEY_TARGETS.get(k, set()) for k in keys)) | {k for k, kws in TARGETS.items() if any(kw in text for kw in kws)}
    hit = sorted(targets & cons["targets"])
    if hit:
        return 1.5, said("targets", hit[0])
    hit = sorted(days & fill)
    if hit:
        return 1.5, said("fill", hit[0])
    hit = sorted({k for k, kws in AVOID.items() if any(kw in text for kw in kws)} & cons["avoid"])   # only mentions it
    if hit:
        return 0.5, said("avoid", hit[0])
    if read:
        return read[0][0], f"Selon ce que vous avez dit : « {scrub(read[0][1])} »"
    return 1.0, None


def _rules_pass(budget: List[int], deadline: float, out: Dict[str, Any], who: Optional[Dict[str, Any]] = None) -> None:
    """Each fact read once by the model for its firm facts (closed days,
    days full or to fill, clients aimed at, offers not wanted). `who`: one
    account's only (« lire maintenant »)."""
    todo = list(_db.copilot_memory.find({"$or": [{"rules_by": {"$ne": "ia"}}, {"rules_v": {"$ne": RULES_V}}], **(who or {})},
                                        {"_id": 0, "id": 1, "text": 1, "tenant_id": 1})
                .sort("updated_at", 1).limit(max(0, budget[0])))
    if not todo:
        return
    replies = _run([(_RULES_SYSTEM, f"Phrase : {scrub(f.get('text') or '')}", 120, f.get("tenant_id")) for f in todo], deadline)
    for f, reply in zip(todo, replies):
        if reply is _SKIP:
            continue
        budget[0] -= 1
        if reply is None or isinstance(reply, Exception):
            out["failures"] += 1
            continue
        m = re.search(r"\{.*\}", str(reply), re.DOTALL)
        try:
            rules = _clean_rules(json.loads(m.group(0)), f.get("text") or "") if m else None
        except Exception:
            rules = None
        if rules is None:
            out["failures"] += 1
            continue
        _db.copilot_memory.update_one({"id": f["id"], "text": f["text"]}, {"$set": {"rules": rules, "rules_by": "ia", "rules_v": RULES_V}})
        out["rules"] = out.get("rules", 0) + 1


def _ideas_pass(budget: List[int], deadline: float, out: Dict[str, Any], only: Optional[str] = None) -> None:
    """The owner's new lines read once for the ideas they give
    (features/memory_ideas): one question per shop. `only`: that shop's."""
    from features import memory_ideas as MI
    jobs = []
    for tid in ([only] if only else MI.waiting(max(0, budget[0]))):
        q = MI.question(tid)
        if q and len(jobs) < budget[0]:
            jobs.append((tid, *q))
    for (tid, lines, _q), reply in zip(jobs, _run([j[2] for j in jobs], deadline)):
        if reply is _SKIP:
            continue
        budget[0] -= 1
        if MI.answered(tid, lines, reply if isinstance(reply, str) else None):
            out["ideas"] = out.get("ideas", 0) + 1
        else:
            out["failures"] += 1


# ---------------------------------------------------------------------------
# what each line changes, said in the list
# ---------------------------------------------------------------------------
_TARGET_FR = {"etudiants": "étudiants", "familles": "familles", "seniors": "seniors", "jeunes": "jeunes", "professionnels": "professionnels",
              "quartier": "clients du quartier", "touristes": "touristes", "nouveaux": "nouveaux clients", "fideles": "clients fidèles",
              "inactifs": "clients inactifs"}
_AVOID_FR = {"offres": "offres et promotions", "anniversaires": "messages d'anniversaire", "parrainage": "parrainage",
             "avis_google": "avis Google", "relances": "relances"}
PLAIN = "Pris en compte dans le chat et les messages rédigés par FidClic IA"


def _day_names(days: List[int]) -> str:
    n = [WEEKDAYS_FR[d] for d in days]
    if len(n) == 7:
        return "tous les jours"
    return n[0] if len(n) == 1 else f"{', '.join(n[:-1])} et {n[-1]}"


def effects_of(f: Dict[str, Any], read: Optional[Dict[str, Any]] = None, fill: Optional[int] = None) -> List[Dict[str, str]]:
    """What a line changes, in the owner's words. `read`: what the model made
    of it; `fill`: the day the shop's « remplir » idea offers now."""
    r = _rules(f)
    out: List[Dict[str, str]] = []

    def say(kind: str, text: str) -> None:
        out.append({"kind": kind, "text": text[:1].upper() + text[1:]})
    closed, full, wanted = r.get("jours_fermes") or [], r.get("jours_pleins") or [], r.get("jours_a_remplir") or []
    if closed:
        say("closed", f"{_day_names(closed)} fermé{'s' if len(closed) > 1 else ''} : aucune offre {'ces jours-là' if len(closed) > 1 else 'ce jour-là'}")
    if full:
        say("full", f"{_day_names(full)} : plus aucune offre {'ces jours-là' if len(full) > 1 else 'ce jour-là'}")
    if fill is not None and (fill in wanted or (full and not wanted)):
        say("idea", f"Idée ajoutée : remplir le {WEEKDAYS_FR[fill]}")
    if r.get("cible"):
        say("up", "En priorité : " + ", ".join(_TARGET_FR.get(k, k) for k in r["cible"]))
    if r.get("eviter"):
        say("full", "Plus proposé : " + ", ".join(_AVOID_FR.get(k, k) for k in r["eviter"]))
    read = read or {}
    for i in read.get("ideas") or []:
        say("idea", f"Idée ajoutée : {i['title']}")
    for word, one, many, kind in (("plus", "mise en avant", "mises en avant", "up"), ("moins", "moins proposée", "moins proposées", "down"),
                                  ("cacher", "retirée", "retirées", "full")):
        n = sum(1 for e in (read.get("effects") or {}).values() if e == word)
        if n:
            say(kind, f"{n} idée{'s' if n > 1 else ''} {many if n > 1 else one}")
    return out or [{"kind": "plain", "text": PLAIN}]


def _listing(token_data: TokenData) -> Dict[str, Any]:
    tid, mine = token_data.tenant_id, facts(token_data.tenant_id, token_data.email)
    names = _store_names(tid)
    read: Dict[str, Any] = {}
    fill: Dict[Optional[str], Optional[int]] = {}
    try:
        from features import copilot as K, memory_ideas as MI
        read = MI.per_line(tid, [f["id"] for f in mine]) if mine else {}
        for store in {f.get("store") for f in mine if _rules(f).get("jours_pleins") or _rules(f).get("jours_a_remplir")}:
            fill[store] = K.fill_day_of(tid, token_data.email, store if store in names and len(names) > 1 else None)
    except Exception as exc:                        # the list opens whatever happens
        print(f"copilot_memory: effects unavailable ({exc})")
    held = _held(token_data) if len(names) > 1 else []
    items = [{**_public(f), "store_name": names.get(f.get("store")) if len(names) > 1 else None,
              "ask_store": len(held) > 1 and not f.get("store") and not f.get("store_ok"),
              "effects": effects_of(f, read.get(f["id"]), fill.get(f.get("store"))),
              "reading": _llm_ready() and (f.get("rules_by") != "ia" or "ideas_by" not in f)} for f in mine]
    return {"items": items, "count": len(items), "max_chars": FACT_MAX,
            "stores": [{"id": i, "name": n} for i, n in names.items() if i in held]}


def _held(token_data: TokenData) -> List[str]:
    """The establishments this account covers."""
    from features import store_scope as S
    try:
        return S.resolve(token_data, None).allowed
    except HTTPException:
        return []


def _store_of(token_data: TokenData, store: Optional[str]) -> Optional[str]:
    if not store:
        return None
    if store not in _store_names(token_data.tenant_id):
        raise HTTPException(status_code=400, detail="Établissement inconnu.")
    if store not in _held(token_data):
        raise HTTPException(status_code=403, detail="Cet établissement ne vous est pas attribué.")
    return store


# ---------------------------------------------------------------------------
# « Ce que FidClic IA retient » — each account's own list
# ---------------------------------------------------------------------------
class FactIn(BaseModel):
    text: str
    store: Optional[str] = None      # the establishment it is about; none: the whole shop


def _text(body: FactIn) -> str:
    t = _clean_fact(body.text)
    if not t:
        raise HTTPException(status_code=400, detail="Écrivez ce que FidClic IA doit retenir.")
    if len(t) > FACT_MAX:
        raise HTTPException(status_code=400, detail=f"{FACT_MAX} caractères au plus.")
    return t


def _writable(token_data: TokenData) -> None:
    if getattr(token_data, "view_only", False):
        raise HTTPException(status_code=403, detail="Accès en lecture seule.")


def _today() -> str:
    return NOW().astimezone(ZoneInfo("Europe/Paris")).date().isoformat()


def _count_day(tid: str, by: Optional[str], what: str, limit: int) -> bool:
    """One more of these today for this account, False beyond the limit —
    counted by the database, so many at once are still counted one by one."""
    col, who, day = _db.copilot_memory_state, {"tenant_id": tid, "by": by}, _today()
    key = f"{what}_day"
    for _ in range(2):
        if col.find_one_and_update({**who, key: day, what: {"$lt": limit}}, {"$inc": {what: 1}}):
            return True
        if col.find_one({**who, key: day}, {"_id": 1}):
            return False
        try:                                        # the day's first
            col.update_one({**who, key: {"$ne": day}}, {"$set": {key: day, what: 0}}, upsert=True)
        except DuplicateKeyError:
            pass                                    # another request opened the day
    return False


def _spend_line(token_data: TokenData) -> None:
    if not _count_day(token_data.tenant_id, token_data.email, "lines", LINES_PER_DAY):
        raise HTTPException(status_code=429, detail=f"{LINES_PER_DAY} phrases ajoutées ou modifiées aujourd'hui, c'est le maximum : réessayez demain.")


def _mine(token_data: TokenData, fid: str) -> Dict[str, Any]:
    f = _db.copilot_memory.find_one({"id": fid, "tenant_id": token_data.tenant_id, "by": token_data.email}, {"_id": 0})
    if not f:
        raise HTTPException(status_code=404, detail="Introuvable.")
    return f


def _forget_ideas(f: Dict[str, Any]) -> None:
    try:
        from features import memory_ideas as MI
        MI.drop(f["tenant_id"], f["id"])
    except Exception as exc:
        print(f"copilot_memory: ideas not removed ({exc})")


@router.get("/api/me/ai-memory")
def list_memory(token_data: TokenData = Depends(require_role(ROLES, partial_ok=True))):
    return _listing(token_data)


@router.post("/api/me/ai-memory/read")
def read_memory(token_data: TokenData = Depends(require_role(ROLES, partial_ok=True))):
    """« Lire maintenant » (user, 2026-12-10): the account's new lines read by
    the model at once, instead of at the next regular pass — the list, with
    what each one changes. READS_PER_DAY an account; nothing new, no call."""
    _writable(token_data)
    tid, by = token_data.tenant_id, token_data.email
    mine = {"tenant_id": tid, "by": by}
    new = _db.copilot_memory.find_one({**mine, "$or": [{"rules_by": {"$ne": "ia"}}, {"ideas_by": {"$exists": False}}]}, {"_id": 1})
    if new and _llm_ready():
        if _count_day(tid, by, "reads", READS_PER_DAY):
            out: Dict[str, Any] = {"failures": 0}
            deadline = _mono() + 25.0
            for job in (lambda: _rules_pass([PER_READ], deadline, out, mine), lambda: _ideas_pass([1], deadline, out, tid)):
                try:
                    job()
                except Exception as exc:
                    print(f"copilot_memory: read now failed ({exc})")
    return _listing(token_data)


@router.post("/api/me/ai-memory")
def add_memory(body: FactIn, token_data: TokenData = Depends(require_role(ROLES, partial_ok=True))):
    _writable(token_data)
    t = _text(body)
    store = _store_of(token_data, body.store)
    told = "store" in body.model_fields_set and body.store is not None      # « tous les établissements » is sent as ""
    names = _store_names(token_data.tenant_id)
    shown = lambda f: {**_public(f), "store_name": names.get(f.get("store")) if len(names) > 1 else None}   # noqa: E731
    at = store if store or told else store_named(token_data.tenant_id, t)[0]

    def known():
        return next((f for f in facts(token_data.tenant_id, token_data.email) if _fold(f["text"]) == _fold(t) and f.get("store") == at), None)
    same = known()
    if same:
        return {"item": shown(same), "already": True}
    _spend_line(token_data)
    doc = add(token_data.tenant_id, token_data.email, t, "vous", store=store, store_said=told)
    if doc is None:
        same = known()                                # written by another request meanwhile
        if same:
            return {"item": shown(same), "already": True}
        raise HTTPException(status_code=400, detail="La mémoire de ce compte est pleine : supprimez un élément.")
    return {"item": shown(doc)}


@router.patch("/api/me/ai-memory/{fid}")
def edit_memory(fid: str, body: FactIn, token_data: TokenData = Depends(require_role(ROLES, partial_ok=True))):
    _writable(token_data)
    f = _mine(token_data, fid)
    t = _text(body)
    chosen = "store" in body.model_fields_set
    store = _store_of(token_data, body.store) if chosen else f.get("store")
    ok, doubt = chosen or bool(f.get("store_ok")) or bool(store), False
    if not ok:
        store, doubt = store_named(f["tenant_id"], t)
        ok = bool(store)
    _spend_line(token_data)
    if _fold(t) != _fold(f.get("text")):
        forget(f)                                  # the old wording leaves what the model reads
    _forget_ideas(f)
    _db.copilot_memory.update_one({"id": f["id"], "tenant_id": f["tenant_id"], "by": f["by"]},
                                  {"$set": {"text": t, "updated_at": NOW(), "src_at": [], "store": store, "store_ok": ok,
                                            "store_doubt": doubt, "rules": rules_of(t), "rules_by": "regle"},
                                   "$unset": {"ideas_by": "", "ideas_tries": ""}})
    return {"item": _public(_mine(token_data, fid))}


class StoreIn(BaseModel):
    store: Optional[str] = None      # none: all the establishments


@router.post("/api/me/ai-memory/{fid}/store")
def choose_store(fid: str, body: StoreIn, token_data: TokenData = Depends(require_role(ROLES, partial_ok=True))):
    """« De quel établissement parle cette phrase ? » — the account's answer.
    The line is not read again: what was made of it holds."""
    _writable(token_data)
    f = _mine(token_data, fid)
    store = _store_of(token_data, body.store)
    key = _fold(f.get("text"))
    same = next((o for o in facts(f["tenant_id"], f["by"]) if o["id"] != fid and _fold(o.get("text")) == key and o.get("store") == store), None)
    if same:                                       # already said of that establishment: one line
        _forget_ideas(f)
        _db.copilot_memory.delete_one({"id": fid, "tenant_id": f["tenant_id"], "by": f["by"]})
        return {"item": _public(same), "already": True}
    _db.copilot_memory.update_one({"id": fid, "tenant_id": f["tenant_id"], "by": f["by"]},
                                  {"$set": {"store": store, "store_ok": True}, "$unset": {"store_doubt": ""}})
    return {"item": _public(_mine(token_data, fid))}


@router.delete("/api/me/ai-memory/{fid}")
def delete_memory(fid: str, token_data: TokenData = Depends(require_role(ROLES, partial_ok=True))):
    _writable(token_data)
    f = _mine(token_data, fid)
    forget(f)
    _forget_ideas(f)
    _db.copilot_memory.delete_one({"id": f["id"], "tenant_id": f["tenant_id"], "by": f["by"]})
    return {"ok": True}
