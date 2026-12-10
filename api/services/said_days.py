"""
The days a shop's sentence speaks of (« Ce que FidClic IA retient », user
2026-12-10): closed, full — or no offer wanted that day — and to fill.

    « je ferme le lundi »                     closed  Monday
    « samedi complet, remplir la semaine »    full    Saturday, fill Monday-Friday

Read at once, in French or in English, with no model: each part of the
sentence says one thing about the days it names. A day is only ever one of
the three: closed, then full, then to fill. The model reads the line again
in the regular pass (features/copilot_memory).
"""
from __future__ import annotations

import re
import unicodedata
from typing import Dict, List, Optional

DAYS = (("lundi", "monday"), ("mardi", "tuesday"), ("mercredi", "wednesday"), ("jeudi", "thursday"),
        ("vendredi", "friday"), ("samedi", "saturday"), ("dimanche", "sunday"))
_DAY = {w: i for i, ws in enumerate(DAYS) for w in ws}
_ANY_DAY = "|".join(_DAY)
MAX_CHARS = 1000        # a line is 300 at most; never a long read

# « plein tarif », « temps plein » speak of no day's crowd
_NOISE = re.compile(r"\b(plein tarif|prix plein|plein temps|temps plein|temps complet|plein air|plein ete|"
                    r"(menu|soin|repas|service) complet|(formule|prestation|coupe) complete)s?\b")
_CLOSED = re.compile(r"\bferm|pas ouvert|ne (?:travaill|bosse|ouvr)|n'ouvr|\brepos\b|\bconge|jour off|on ne bosse pas|\bclosed?\b")
_NOT_CLOSED = re.compile(r"ne ferm\w* (?:pas|jamais|plus)\b|\b(?:pas|jamais|plus|not|never) (?:ferm|clos)|"
                         r"ferm\w* (?:a|vers|plus tot|plus tard|tot|tard)\b")
_FULL_WORD = r"(?:complete?s?|pleine?s?|full|satures?|deborde\w*|surcharge\w*|blindee?s?|surbook\w*|busy|booked)"
_FULL = re.compile(rf"\b{_FULL_WORD}\b|\btrop (?:de|plein de) (?:monde|clients|travail|rdv|rendez|gens)|\b(?:plus|pas) de place|"
                   r"too many|no (?:more )?room")
_NOT_FULL = re.compile(rf"\b(?:pas|jamais|rarement|peu|not|never)\s+(?:\w+\s+)?{_FULL_WORD}\b")
# no offer wanted on that day: the same as full
_NO_OFFER = re.compile(r"pas besoin|pas la peine|\binutile|\bveu\w* pas\b|\b(?:pas|jamais|sans|aucune?|ni|no|stop)\b(?:\s+\w+){0,2}\s+"
                       r"(?:offres?|promos?|promotions?|remises?|reductions?|offers?|discounts?)\b|no need")
_CROWD = re.compile(r"(?:il y a|y a|on a|j'ai|nous avons|there (?:is|are)) (?:plus|beaucoup|more)\b")
_FILL = re.compile(r"\brempl\w*|\bcreu[xs]\w*|\bcalmes?\b|\bvides?\b|\bmorte?s?\b|\btranquilles?\b|\bfaibles?\b|\bpas (?:assez|beaucoup)\b|"
                   r"\bpeu de (?:monde|clients|passages?|visites)|\bmanqu\w*|\bplus de (?:monde|clients|passages?|visites|trafic)|\battir\w*|"
                   r"\bfaire venir\b|\bramen\w*|\bboost\w*|\bdevelopper\b|\bpersonne\b|\bpropos\w*|\boffres? (?:speciale )?(?:le|en|pour le|on)\b|"
                   r"\bquiet\w*|\bslow\w*|\bempty\b|\bfill\w*|\bmore (?:clients|customers|people)|\bbring\w*|\boffers? on\b")
_WEEK = re.compile(r"\b(?:en|la) semaine\b|\bjours de (?:la )?semaine\b|\bweekdays?\b|\bweek days?\b")
_WEEKEND = re.compile(r"\bweek ?ends?\b|\bfins? de semaine\b")
_EVERY = re.compile(r"\btous les jours\b|\bchaque jour\b|\btoute la semaine\b|\bevery ?day\b|\ball week\b")


def _flat(text: str) -> str:
    t = unicodedata.normalize("NFD", (text or "")[:MAX_CHARS].lower().replace("’", "'"))
    return "".join(c for c in t if unicodedata.category(c) != "Mn")


def _words(part: str) -> str:
    return re.sub(r"[^a-z0-9']+", " ", part).strip()


def _days(w: str) -> List[int]:
    """The weekdays a part names: one by one, « du jeudi au samedi », « en
    semaine », « le week-end », « tous les jours sauf le lundi »."""
    named, _, but = w.partition(" sauf ") if " sauf " in w else w.partition(" except ")
    out = set()
    for a, b in re.findall(rf"\b({_ANY_DAY})s? (?:au|a|to|until) ({_ANY_DAY})s?\b", named):
        i, j = _DAY[a], _DAY[b]
        out |= {(i + k) % 7 for k in range((j - i) % 7 + 1)}
    out |= {_DAY[d] for d in re.findall(rf"\b({_ANY_DAY})s?\b", named)}
    if _WEEKEND.search(named):
        out |= {5, 6}
    if _WEEK.search(_WEEKEND.sub(" ", named)):
        out |= {0, 1, 2, 3, 4}
    if _EVERY.search(named):
        out = set(range(7))
    return sorted(out - set(_days(but) if but else []))


def _kind(w: str) -> Optional[str]:
    if _CLOSED.search(w) and not _NOT_CLOSED.search(w):
        return "closed"
    w = _NOT_CLOSED.sub(" ", w)
    if _NO_OFFER.search(w):
        return "full"
    if _FULL.search(w):
        return "fill" if _NOT_FULL.search(w) else "full"
    if _CROWD.search(w):                        # « il y a plus de monde le samedi »: a fact, nothing asked
        return None
    return "fill" if _FILL.search(w) else None


def _parts(sentence: str) -> List[str]:
    out: List[str] = []
    for p in re.split(r"[,;:()]+|\s[-–—]\s|\b(?:mais|donc|alors|par contre|sauf que|but|so)\b", sentence):
        # « trop de monde le samedi et personne le mardi »: two things said
        halves = re.split(r"\b(?:et|and)\b", p)
        both = [h for h in halves if _kind(_words(h)) and _days(_words(h))]
        out += halves if len(both) > 1 else [p]
    return [w for w in (_words(p) for p in out) if w]


def _just_days(w: str) -> bool:
    return not re.sub(rf"\b(?:(?:{_ANY_DAY})s?|week ?ends?|le|la|les|l'|et|ou|and|the|on|aussi|also|du|au|to)\b|'", " ", w).strip()


def read(text: str) -> Dict[str, List[int]]:
    """{closed, full, fill}: weekdays (0 = Monday). Nothing when the sentence
    names no day, or says nothing firm about it."""
    flat = _NOISE.sub(" ", _flat(text))
    got: Dict[str, set] = {"closed": set(), "full": set(), "fill": set()}
    for sentence in re.split(r"[.!?\n]+", flat):
        waiting: set = set()            # days named before what is said of them: « lundi, mardi sont calmes »
        tail: set = set()               # …or after: « fermé le dimanche, lundi »
        last, wants = None, False       # what was said last, and whether it still has no day (« jours creux : »)
        for w in _parts(sentence):
            days, kind = set(_days(w)), _kind(w)
            if kind:
                got[kind] |= days | waiting
                waiting, tail, last, wants = set(), set(), kind, not days
            elif days and last and wants and _just_days(w):
                got[last] |= days
            elif days:
                waiting |= days
                tail |= days if _just_days(w) else set()
        if last:
            got[last] |= tail
    got["full"] -= got["closed"]
    got["fill"] -= got["closed"] | got["full"]
    return {k: sorted(v) for k, v in got.items()}
