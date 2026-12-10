"""
Clients › the search bar (user, 2026-12-10: « apple wallet, google wallet,
samsung wallet, basically koi bhi term jo customer ki details mein hai, usko
search karne se woh saare customers filter hone chahiye »).

What a client's row, profile or sheet says can be typed: who they are (name,
e-mail, phone, card number, town), where their card is, their source, statut,
segment, level, what they buy, « 12 visites », « 45 € », « 28 ans »,
« 15 mars ». Several at once narrow: « apple wallet inactif », « site web marie ».

A PERSON IS NEVER HIDDEN BY A WORD
    A client called Rose Gold, or a name that begins with « mai », still comes
    up. And a word is guessed from its beginning (« samsu ») only when nobody
    has it in their name.

The words mean what the rest of the platform says they mean — each one is the
rule of its own page (wallet_passes.link_state, services/sources, the rules of
Règles clients, the segments), never a second one. One reader for the table,
« Contacter (N) », the Excel file and a saved segment (clients_page._filtered).
Reads only.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timezone
from functools import cached_property
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

_db = None
PARIS = ZoneInfo("Europe/Paris")
MAX_TEXT = 120
MAX_WORDS = 12
MAX_PRODUCTS = 500
_PERSON = ("name", "email", "phone", "barcode_id", "postal_code", "city")
Meaning = Tuple[str, Callable[[Dict[str, Any]], bool]]        # what it says, who it is


def init(db):
    global _db
    _db = db


# ---------------------------------------------------------------------------
# words
# ---------------------------------------------------------------------------
_MARKS = re.compile(r"[\u0300-\u036f]")


def fold(s: Any) -> str:
    """Lower case, no accents."""
    s = str(s or "")
    if s.isascii():                                        # most of a shop's words: ten times quicker
        return s.lower()
    return _MARKS.sub("", unicodedata.normalize("NFD", s.lower()))


def _plain(s: Any) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", fold(s)).split())


def norm(s: Any) -> str:
    """« Clients fidèles » and « client fidele » are the same words."""
    words = _plain(s).split()
    return " ".join(w[:-1] if len(w) > 4 and w[-1] in "sx" else w for w in words)


_FR = ["janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet", "aout", "septembre", "octobre", "novembre", "decembre"]
_EN = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]
_SHORT = {"janv": 1, "jan": 1, "fevr": 2, "fev": 2, "feb": 2, "mar": 3, "avr": 4, "apr": 4, "juil": 7, "jul": 7, "aug": 8,
          "sept": 9, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
MONTHS = {**{m: i + 1 for i, m in enumerate(_FR)}, **{m: i + 1 for i, m in enumerate(_EN)}}
_MONTH = "|".join(sorted([*MONTHS, *_SHORT], key=len, reverse=True))
_FR_SHOWN = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"]

_NUM = r"(\d{1,3}(?:[\s  ]\d{3})+|\d{1,7})"
_MONEY = re.compile(rf"(?<![\d.,]){_NUM}(?:[.,](\d{{1,2}}))?\s*(?:€|euros?\b|eur\b)|€\s*{_NUM}(?:[.,](\d{{1,2}}))?")
_VISITS = re.compile(r"(?<!\d)(\d{1,6})\s*(?:visites?|visits?)\b")
_POINTS = re.compile(r"(?<!\d)(\d{1,7})\s*(?:points?|pts)\b")
_AGE = re.compile(r"(?<!\d)(\d{1,3})\s*(?:ans?\b|years?(?:\s+old)?\b)")
_ISO = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")
_SLASH = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?:/(\d{4}))?(?![\d/])")
_LONG = re.compile(rf"(?<!\d)(\d{{1,2}})(?:er)?\s+({_MONTH})\b\.?(?:\s+(\d{{4}}))?")

# words that only link the others — dropped once something else was understood
_LINKS = set(norm("client clients customer customers avec sans-souci with qui ont have has dans in the le la les l de du des d a au aux "
                  "et and via par by from carte cartes card cards source statut status segment palier niveau tier level "
                  "compte liste tous all mes my un une sur on chez").split())


# ---------------------------------------------------------------------------
# the search
# ---------------------------------------------------------------------------
class Search:
    """One typed text, over these clients. `match(client)`; `read`: how the
    words were understood (for the page to say), [] when only a person."""

    def __init__(self, text: Any, rows: List[Dict[str, Any]], at: datetime, shop_avg: float, local_ids: set,
                 rules: List[Dict[str, Any]]):
        self.text = str(text or "").strip()[:MAX_TEXT]
        self.rows, self.at, self.shop_avg, self.local_ids, self.rules = rows, at, shop_avg, local_ids, rules
        self.tid = (rows[0].get("tenant_id") if rows else None) or ""
        self.groups: List[List[Meaning]] = []              # every group must say yes; one meaning of it is enough
        self.rest: List[str] = []                          # what is left is looked for in who they are
        self.raw, self.q = fold(self.text), norm(self.text)
        self._digits = re.sub(r"\D", "", self.raw) if re.fullmatch(r"[\d\s+().\-]+", self.raw or "x") else ""
        self._words = list(dict.fromkeys(self.raw.split()))[:MAX_WORDS]
        self._seen: Dict[int, str] = {}                    # who each client is, read once
        if self.text:
            self._understand()

    @property
    def read(self) -> List[str]:
        return list(dict.fromkeys(label for g in self.groups for label, _ in g))[:6]

    def match(self, c: Dict[str, Any]) -> bool:
        if not self.text:
            return True
        if not self.groups:
            return self._is_person(c)
        if all(any(p(c) for _, p in g) for g in self.groups) and self._has(c, self.rest):
            return True
        return self._is_person(c) if self.rest else self._is_called(c)

    # ---- who they are
    def _who(self, c: Dict[str, Any]) -> str:
        k = id(c)
        if k not in self._seen:
            self._seen[k] = fold(" ".join([str(c.get(f) or "") for f in _PERSON]))
        return self._seen[k]

    def _is_person(self, c: Dict[str, Any]) -> bool:
        if self.raw in self._who(c):
            return True
        if len(self._digits) >= 4:                         # « 06 12 34… » however the phone was kept
            phone = re.sub(r"\D", "", str(c.get("phone") or ""))
            local = "0" + phone[2:] if phone.startswith("33") else phone
            mine = "0" + self._digits[2:] if self._digits.startswith("33") else self._digits
            return bool(phone) and (mine in local or self._digits in phone)
        if len(self._words) < 2 or not all([w in self._who(c) for w in self._words]):
            return False
        who = fold(f"{c.get('name') or ''} {c.get('city') or ''} {c.get('postal_code') or ''}")
        return all(w in who for w in self._words)

    def _has(self, c: Dict[str, Any], words: List[str]) -> bool:
        if not words:
            return True
        who = self._who(c)
        return all(w in who for w in words)

    def _is_called(self, c: Dict[str, Any]) -> bool:
        """Their name is — or, for three letters or less, begins with — the word."""
        name = fold(c.get("name"))
        if not self.q or self.q.split()[0] not in name:     # most clients: nothing more to read
            return False
        name = _plain(name)
        if len(self.q) <= 3:
            return any(w.startswith(self.q) for w in name.split())
        return f" {self.q} " in f" {norm(name)} "

    # ---- what the words mean
    def _understand(self) -> None:
        words = self.words
        said = _plain(self.text)                           # « Nouveaux clients » is the segment, « Nouveau client » the statut
        if said in self._exact:
            self.groups = [self._exact[said]]
            return
        if self.q in words:
            self.groups = [words[self.q]]
            return
        if " " in self.q and len(self.q) >= 5:             # « apple wal »: being typed
            begun = self._begins(self.q)
            if begun and not any(self._is_person(c) for c in self.rows):
                self.groups = [begun]
                return
        left = self._patterns(self.raw)
        toks = norm(left).split()[:MAX_WORDS]
        longest = max((p.count(" ") + 1 for p in words), default=1)
        i, rest = 0, []
        while i < len(toks):
            for n in range(min(longest, len(toks) - i), 0, -1):
                phrase = " ".join(toks[i:i + n])
                if phrase in words:
                    self.groups.append(words[phrase])
                    i += n
                    break
            else:
                rest.append(toks[i])
                i += 1
        if self.groups:
            self.rest = [w for w in rest if w not in _LINKS]
            if self.rest and not any(self.match(c) for c in self.rows):
                more = self._guess(" ".join(self.rest))
                if more:
                    self.groups.append(more)
                    self.rest = []
            return
        if not any(self._is_person(c) for c in self.rows):  # nobody by that name: the beginning of a word?
            more = self._guess(self.q)
            if more:
                self.groups = [more]

    def _begins(self, q: str) -> List[Meaning]:
        return [m for p, ms in self.words.items() if p.startswith(q) for m in ms]

    def _guess(self, q: str) -> List[Meaning]:
        if len(q) < 3:
            return []
        return [m for p, ms in self.words.items() if p.startswith(q) or f" {q} " in f" {p} " for m in ms]

    def _patterns(self, text: str) -> str:
        """Figures and days, taken out of the text."""
        def take(rx, make):
            nonlocal text

            def one(m):
                got = make(m)
                if got is None:
                    return m.group(0)
                self.groups.append([got])
                return " "
            text = rx.sub(one, text)

        num = lambda s: int(re.sub(r"\D", "", s))                                              # noqa: E731
        take(_ISO, lambda m: _day_meaning(int(m[3]), int(m[2]), int(m[1])))
        take(_SLASH, lambda m: _day_meaning(int(m[1]), int(m[2]), int(m[3]) if m[3] else None))
        take(_LONG, lambda m: _day_meaning(int(m[1]), MONTHS.get(m[2]) or _SHORT[m[2]], int(m[3]) if m[3] else None))
        take(_MONEY, lambda m: _money_meaning(num(m[1] or m[3]), m[2] or m[4]))
        take(_VISITS, lambda m: _visits_meaning(int(m[1])))
        take(_POINTS, lambda m: _points_meaning(int(m[1])))
        take(_AGE, lambda m: _age_meaning(int(m[1])))
        return text

    # ---- the words of this shop
    @cached_property
    def words(self) -> Dict[str, List[Meaning]]:
        out: Dict[str, List[Meaning]] = {}
        exact = self._exact = {}                           # as written: no plural taken off

        def add(phrases, label: str, pred, weak: bool = False) -> None:
            for p in {norm(x) for x in phrases} - {""}:
                if weak and p in out:
                    continue
                out.setdefault(p, []).append((label, pred))
                for x in {_plain(x) for x in phrases if norm(x) == p}:
                    exact.setdefault(x, []).append((label, pred))

        self._cards(add)
        self._sources(add)
        self._statuses(add)
        add(("en pause", "pause", "paused", "on pause"), "Client en pause", lambda c: bool(c.get("paused_at")))
        for names, shown in ((_FR, _FR_SHOWN), (_EN, _FR_SHOWN)):
            for i, m in enumerate(names):
                add((m,), f"Anniversaire en {shown[i]}", lambda c, n=i + 1: _month(c) == n)
        self._stores(add)
        self._habits(add)
        return out

    @cached_property
    def _wallets(self) -> Dict[str, Dict[str, Any]]:
        """Where each card is: the till's own answer, read once for everybody."""
        from features import wallet_passes as WP
        serials = [c["barcode_id"] for c in self.rows if c.get("barcode_id")]
        on_iphone = {r.get("serial") for r in _db.pass_registrations.find({"serial": {"$in": serials}}, {"_id": 0, "serial": 1})}
        google = {g.get("serial"): g for g in _db.google_wallet_objects.find({"serial": {"$in": serials}},
                                                                            {"_id": 0, "serial": 1, "created_at": 1})}
        return {c.get("id"): WP.link_state(c, registered=on_iphone, google_objs=google) for c in self.rows}

    def _cards(self, add) -> None:
        from features import card_status as CS
        where = lambda c: self._wallets.get(c.get("id")) or {}                                 # noqa: E731
        linked = lambda c: bool(where(c).get("linked"))                                        # noqa: E731
        for k, brand, more in (("apple", "Apple Wallet", ("apple", "iphone", "ios")), ("google", "Google Wallet", ("google", "android")),
                               ("samsung", "Samsung Wallet", ("samsung",))):
            add((brand, f"wallet {k}", f"carte {brand}", f"carte dans {brand}", f"in {brand}", *more), f"Carte dans {brand}",
                lambda c, k=k: linked(c) and where(c).get("wallet") == k)
            add((f"sans {brand}", f"pas dans {brand}", f"without {brand}", f"not in {brand}"), f"Carte pas dans {brand}",
                lambda c, k=k: not (linked(c) and where(c).get("wallet") == k))
        add(("wallet", "dans le wallet", "carte wallet", "in wallet"), "Carte dans un Wallet (Apple, Google ou Samsung)", linked)
        add(("sans wallet", "pas dans le wallet", "pas de wallet", "no wallet", "without wallet", "not in wallet"),
            "Carte dans aucun Wallet", lambda c: not linked(c))
        why = lambda *r: (lambda c: not linked(c) and where(c).get("reason") in r)              # noqa: E731
        add(("jamais ajoutee", "jamais ajoute", "carte jamais ajoutee", "never added"), "Carte jamais ajoutée au Wallet", why("never_added"))
        add(("jamais installee", "telechargee jamais installee", "telechargee", "downloaded", "never installed"),
            "Carte Apple téléchargée, jamais installée", why("downloaded_not_registered"))
        add(("retiree", "retiree du wallet", "carte retiree", "removed", "removed from wallet"), "Carte retirée du Wallet", why("removed"))
        for key, label in CS.STATE_LABELS.items():          # the « Carte » column
            shown = {"active": ("active", "carte active", "active card"), "deleted": (label, "carte supprimee", "deleted", "deleted card"),
                     "wallet_removed": (label, "removed from apple wallet"),
                     "google_removed": (label, "removed from google wallet")}.get(key, (label,))
            add(shown, f"Carte : {label}", lambda c, k=key: CS.state_of(c)["state"] == k)

    def _sources(self, add) -> None:
        from services import sources as SRC
        more = {"qr_store": ("qr", "qr code", "magasin", "en magasin", "in store", "qr code in store", "in store qr code"),
                "website": ("site", "web", "site internet", "web site", "website"), "email": ("email", "e mail", "mail"),
                "instagram": ("insta",), "tiktok": ("tik tok",), "whatsapp": ("whats app",), "sms": ("texto",),
                "referral": ("parraine", "filleul", "referral", "referred", "sponsorship"),
                "import": ("import", "importe", "imported", "file import"), "autre": ("autre", "other")}
        for k, label in SRC.SOURCES.items():
            names = (label, *more.get(k, ()))
            add((*names, *(f"via {n}" for n in names), *(f"source {n}" for n in names)), f"Source : {label}",
                lambda c, k=k: SRC.key_of(c) == k)
        add((SRC.UNKNOWN_LABEL, "source inconnue", "unknown source", "not specified"), f"Source : {SRC.UNKNOWN_LABEL}",
            lambda c: SRC.key_of(c) == SRC.UNKNOWN)
        for k in {SRC.key_of(c) for c in self.rows}:        # an employee's own link
            if SRC.is_agent(k):
                add((SRC.label(k), f"via {SRC.label(k)}", f"apporte par {SRC.label(k)}"), f"Source : {SRC.label(k)}",
                    lambda c, k=k: SRC.key_of(c) == k)

    @cached_property
    def _crm(self) -> bool:
        """« CRM avancé »: the search is not a way round the plan."""
        try:
            from features import plan_limits
            return bool(plan_limits.allows_tenant(self.tid, "crm_advanced"))
        except Exception:
            return True

    def _statuses(self, add) -> None:
        from features import clients_page as CP
        from features import customer_rules as R
        for s in R.statuses(self.rules):
            short = re.sub(r"^clients?\s+", "", s["label"], flags=re.IGNORECASE)
            add((s["label"], short, f"statut {short}", f"status {short}"), f"Statut : {s['label']}",
                lambda c, k=s["key"]: CP.status_of(c, self.at, self.rules) == k)
        more = {"loyal": ("fidele", "loyal", "loyal customer"), "inactive": ("inactif", "inactive", "inactive customer"),
                "new": ("nouveau", "new", "new customer", "new client"),
                "big": ("gros panier", "big spender", "big basket", "large basket"),
                "local": ("local", "locaux", "client local", "local customer"),
                "birthday": ("anniversaire", "birthday", "birthdays this month"), "vip": ("vip",),
                "en_retard": ("en retard",), "at_risk": ("qui decroche", "a risque", "at risk"),
                "returning": ("revenu", "client revenu", "returning customer"), "occasional": ("occasionnel", "occasional customer")}
        labels = {**{s["key"]: s["label"] for s in CP.SEGMENTS if s["key"] != "all"}, **CP.ALERT_SEGMENTS, **CP.HOME_SEGMENTS}
        for k, label in labels.items():
            if not (self._crm or CP.drill_down(k)):
                continue
            add((label, *more.get(k, ())), f"Segment : {label}",
                lambda c, k=k: CP._matches_segment(k, c, self.at, self.shop_avg, self.local_ids, self.rules))
        add(("actif", "active customer"), "Segment : Actif",
            lambda c: CP.segment_of(c, self.at, self.shop_avg, self.local_ids, self.rules) == "active")
        if self._crm:
            for k, names in (("bronze", ("bronze",)), ("silver", ("argent", "silver")), ("gold", ("or", "gold")), ("vip", ("vip",))):
                add((*names, *(f"palier {n}" for n in names), *(f"niveau {n}" for n in names)), f"Palier : {names[0].upper() if k == 'vip' else names[0].capitalize()}",
                    lambda c, k=k: (c.get("tier") or "bronze").lower() == k)

    def _stores(self, add) -> None:
        t = (_db.tenants.find_one({"id": self.tid}, {"_id": 0, "branches": 1}) or {}) if self.tid else {}
        stores = [b for b in t.get("branches") or [] if b.get("id") and b.get("name")]
        if len(stores) < 2:
            return
        for b in stores:
            add((b["name"],), f"Établissement : {b['name']}",
                lambda c, i=b["id"]: c.get("branch_id") == i or ((c.get("brain") or {}).get("store") or {}).get("id") == i)

    def _habits(self, add) -> None:
        """The profile: what they buy, when they come, who they are."""
        from features import client_brain as CB
        def took(c):
            b = c.get("brain") or {}
            return [*(b.get("items_all") or []), *[x.get("name") for x in b.get("top_items") or []]]
        items = set()
        for c in self.rows:
            if c.get("brain"):
                items.update(took(c))
        items = sorted(n for n in items if isinstance(n, str) and n.strip())[:MAX_PRODUCTS]
        for n in items:
            add((n,), f"Prend : {n}", lambda c, n=n: n in took(c))

        def weekday(c, d):
            b = c.get("brain") or {}
            w = b.get("weekday") or {}
            return w.get("label") == d and CB.known(b) and float(w.get("share") or 0) >= CB.SLOT_SHARE
        for d in CB.WEEKDAYS:
            add((d, f"fidele du {d}"), f"Vient surtout le {d}", lambda c, d=d: weekday(c, d), weak=True)

        def kind(c, k):
            b = c.get("brain")
            if not b:
                return k == "jamais" and not int(c.get("visits") or 0)
            return CB.profil(b, c.get("created_at"), self.at) == k
        for k, label in CB.PROFILS.items():                 # the row's own words win (weak)
            add((label,), f"Profil : {label}", lambda c, k=k: kind(c, k), weak=True)
        for k, label in CB.RYTHMES.items():
            add((label,), f"Rythme : {label}", lambda c, k=k: bool(c.get("brain")) and CB.rythme(c["brain"], self.at)["key"] == k, weak=True)


# ---------------------------------------------------------------------------
# figures and days
# ---------------------------------------------------------------------------
def _month(c: Dict[str, Any]) -> Optional[int]:
    from services import customer_fields as CF
    return CF.birth_month(c)


def _visits_meaning(n: int) -> Meaning:
    return (f"{n} visite{'s' if n > 1 else ''}", lambda c: int(c.get("visits") or 0) == n)


def _points_meaning(n: int) -> Meaning:
    return (f"{n} point{'s' if n > 1 else ''}", lambda c: int(c.get("points") or 0) == n)


def _age_meaning(n: int) -> Meaning:
    from services import customer_fields as CF
    return (f"{n} ans", lambda c: CF.age_of(c.get("birth_date")) == n)


def _money_meaning(euros: int, cents: Optional[str]) -> Meaning:
    spent = lambda c: round(float(c.get("total_amount_paid") or 0), 2)                         # noqa: E731
    if cents:
        want = round(euros + int(cents.ljust(2, "0")) / 100, 2)
        return (f"{want:.2f} € dépensés".replace(".", ","), lambda c: abs(spent(c) - want) < 0.005)
    return (f"{euros} € dépensés", lambda c: int(spent(c)) == euros)


def _paris(v: Any) -> Optional[date]:
    if isinstance(v, str) and v:
        try:
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(v, datetime):
        return None
    return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).astimezone(PARIS).date()


def _day_meaning(d: int, m: int, y: Optional[int]) -> Optional[Meaning]:
    """A day of the calendar: whose birthday it is, or who last came then."""
    from services import customer_fields as CF
    try:
        day = date(y or 2028, m, d)                         # 2028: a 29 February is a day
    except ValueError:
        return None
    shown = f"{d} {_FR_SHOWN[m - 1]}" + (f" {y}" if y else "")
    if y:
        return (f"Né, inscrit ou venu en dernier le {shown}",
                lambda c: str(c.get("birth_date") or "")[:10] == day.isoformat() or day in (_paris(c.get("last_visit_date")), _paris(c.get("created_at"))))
    mmdd = day.strftime("%m-%d")

    def on(c):
        last = _paris(c.get("last_visit_date"))
        return CF.birthday_of(c) == mmdd or bool(last and last.strftime("%m-%d") == mmdd)
    return (f"Anniversaire ou dernière visite le {shown}", on)
