"""
A customer's own details, checked the same way wherever they are typed: the
signup form (/api/join) and the shop's « Modifier la fiche » (user,
2026-10-08). Each function returns the clean value or raises a 400 with a
French sentence naming the field.
"""
from __future__ import annotations

import calendar
import re
from datetime import timedelta, timezone
from typing import Dict, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException

PARIS = ZoneInfo("Europe/Paris")


def _bad(msg: str) -> HTTPException:
    return HTTPException(status_code=400, detail=msg)


def name(v: Optional[str]) -> str:
    s = re.sub(r"\s+", " ", (v or "").strip())
    if not s or len(s) > 80:
        raise _bad("Indiquez le nom (80 caractères au plus).")
    return s


FR_PHONE_MESSAGE = "Numéro de téléphone français : 9 chiffres après +33 (par exemple 6 12 34 56 78)."


def phone(v: Optional[str]) -> str:
    """Digits only (user, 2026-10-09: « # », « * » and letters got through).

    France: the 9 digits after +33, a 0 in front or not (user, 2026-10-14: the
    form shows +33, which does the 0's job) — returned as « 0612345678 ».
    « +33 6 … » is the same number and comes back in that form too.
    Abroad: « + », a country code from the list (services/dial_codes, the
    same as the forms' list), then the number — returned as « +447700900123 ».
    Spaces, dots and dashes between digits are tolerated (a pasted number),
    anything else is refused."""
    from services.dial_codes import DIAL_CODES
    raw = (v or "").strip()
    if not raw:
        raise _bad("Indiquez le numéro de téléphone.")
    if re.search(r"[^\d\s().+\-]", raw) or "+" in raw[1:]:
        raise _bad("Le téléphone ne peut contenir que des chiffres.")
    digits = re.sub(r"\D", "", raw)
    international = raw.startswith("+") or digits.startswith("00")
    if international:
        if digits.startswith("00"):
            digits = digits[2:]
        if digits.startswith("33"):                       # France written abroad-style
            national = digits[2:]
            national = national if national.startswith("0") else "0" + national
            if re.fullmatch(r"0[1-9]\d{8}", national):
                return national
            raise _bad(FR_PHONE_MESSAGE)
        code = next((digits[:n] for n in (3, 2, 1) if digits[:n] in DIAL_CODES), None)
        if not code:
            raise _bad("Indicatif pays inconnu : choisissez le pays dans la liste.")
        if len(digits) - len(code) < 4 or len(digits) > 15:
            raise _bad("Numéro de téléphone invalide pour ce pays.")
        return "+" + digits
    if re.fullmatch(r"[1-9]\d{8}", digits):              # « 612345678 »: +33 was the 0
        digits = "0" + digits
    if not re.fullmatch(r"0[1-9]\d{8}", digits):
        raise _bad(FR_PHONE_MESSAGE)
    return digits


# A French postal code starts with its département (user, 2026-11-12: « pin
# code pure France ka accept krna chahiye » — 37001, 37002… Tours CEDEX were
# refused): 01–95 (Corse 20xxx), the DROM 971–976, the COM 984–988.
_FR_POSTCODE = re.compile(r"(?:0[1-9]|[1-8]\d|9[0-5])\d{3}|97[1-6]\d{2}|98[4-8]\d{2}")


def is_french_postcode(s: str) -> bool:
    """La Poste's list (Monaco's 98000 too), or any code of a real
    département — the CEDEX codes of companies and offices are not in the
    list of communes but are French postal codes all the same."""
    from services.fr_postcodes import CODES
    return s in CODES or bool(_FR_POSTCODE.fullmatch(s))


def postal_code(v: Optional[str]) -> str:
    """A real French postal code (user, 2026-10-11: « france ka valid pincodes
    hi allowed »; 2026-11-12: every one of them, CEDEX included), not any five
    digits."""
    s = (v or "").strip()
    if not re.fullmatch(r"\d{5}", s):
        raise _bad("Code postal invalide : 5 chiffres (par exemple 37000).")
    if not is_french_postcode(s):
        raise _bad("Code postal inconnu en France : vérifiez-le (par exemple 37000).")
    return s


# Nobody older than this joins (user, 2026-10-11): a birth year far in the
# past is a typing slip — or a made-up date — far more often than a real age.
MAX_AGE = 85
AGE_MESSAGE = f"Date de naissance : l'inscription est ouverte jusqu'à {MAX_AGE} ans. Vérifiez l'année."


def birth(v: Optional[str], need_year: bool = False, max_age: bool = True) -> Dict[str, Optional[str]]:
    """The date of birth (user, 2026-10-09: the full date, so the age shows in
    Clients). Reads « 25/12/1990 », « 1990-12-25 », and the older « 25/12 » /
    « 12-25 » without a year. Returns {"birthday": "MM-DD" (the birthday
    automations' key, as before), "birth_date": "YYYY-MM-DD" or None}.
    `need_year`: the signup form asks for the year. `max_age`: refuse an age
    over MAX_AGE (off only to read back a date already on file)."""
    b = (v or "").strip()
    year = None
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", b)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", b)
        if m:
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else:
            m = re.fullmatch(r"(\d{1,2})/(\d{1,2})", b) or None
            if m:
                day, month = int(m.group(1)), int(m.group(2))
            else:
                m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", b)
                if not m:
                    raise _bad("Date de naissance invalide : JJ/MM/AAAA, par exemple 25/12/1990.")
                month, day = int(m.group(1)), int(m.group(2))
    if year is None and need_year:
        raise _bad("Date de naissance complète : JJ/MM/AAAA, par exemple 25/12/1990.")
    if not 1 <= month <= 12 or not 1 <= day <= calendar.monthrange(year or 2024, month)[1]:
        raise _bad("Date de naissance invalide : ce jour n'existe pas.")
    iso = None
    if year is not None:
        today = _paris_today()
        if year < 1900 or (year, month, day) > (today.year, today.month, today.day):
            raise _bad("Date de naissance invalide : vérifiez l'année.")
        iso = f"{year:04d}-{month:02d}-{day:02d}"
        if max_age and age_of(iso, today) > MAX_AGE:
            raise _bad(AGE_MESSAGE)
    return {"birthday": f"{month:02d}-{day:02d}", "birth_date": iso}


def birthday(v: Optional[str]) -> str:
    """MM-DD — the birthday automations' key (see birth for the full date)."""
    return birth(v)["birthday"]


def _paris_today():
    from datetime import datetime
    return datetime.now(PARIS).date()


def birthday_of(cust: Dict) -> Optional[str]:
    """A client's birthday as MM-DD, or None. Dates kept before the form was
    strict come in any form birth() reads; the full date is the fallback."""
    for v in (cust.get("birthday"), cust.get("birth_date")):
        if not isinstance(v, str) or not v.strip():
            continue
        try:
            return birth(v, max_age=False)["birthday"]
        except HTTPException:
            continue
    return None


def birth_month(cust: Dict) -> Optional[int]:
    """The month of a client's birthday, 1–12, or None."""
    b = birthday_of(cust)
    return int(b[:2]) if b else None


def is_birth_month(cust: Dict, at) -> bool:
    """« Anniversaires du mois », the one definition: the month of the shop's
    calendar, so the list turns at midnight in Paris (not 1–2 hours later, in UTC)."""
    aware = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    return birth_month(cust) == aware.astimezone(PARIS).month


def birthday_window(start, end) -> Dict[str, int]:
    """The birthdays (MM-DD) that fall on these days, both included, each with
    its place in the order they come — a period over the new year goes
    December, then January. The one rule for « les anniversaires de ces
    jours-là » (Clients, FidClic IA, Campagnes). A 29 February is wished on the
    28th in a common year, like the automations (custom_rules._yearly_match)."""
    out: Dict[str, int] = {}
    d = start
    for _ in range(min((end - start).days, 1500) + 1):       # 1500 days: at least one 29 February
        out.setdefault(d.strftime("%m-%d"), len(out))
        if (d.month, d.day) == (2, 28) and not calendar.isleap(d.year):
            out.setdefault("02-29", len(out))
        if len(out) == 366 or d == end:
            break
        d += timedelta(days=1)
    return out


def next_birthdays(at, days: int) -> Dict[str, int]:
    """« Les N prochains jours »: today in Paris, and the N − 1 after it."""
    aware = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    today = aware.astimezone(PARIS).date()
    return birthday_window(today, today + timedelta(days=max(1, days) - 1))


def age_of(birth_date: Optional[str], today=None) -> Optional[int]:
    """Whole years on the shop's calendar (Paris). A 29 February birthday
    turns a year older on 1 March in a common year."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", str(birth_date or ""))
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    t = today or _paris_today()
    return t.year - y - ((t.month, t.day) < (mo, d))

def email(v: Optional[str], dns: bool = True) -> str:
    """Optional: « » stays « ». Given, it must be a real address (user,
    2026-10-11: « email kuch bhi daal de rhe toh chal jaa rha »): the same
    checks as a shop's own sign-up — shape and a real extension, typos
    (« Vouliez-vous dire …@gmail.com ? »), throwaway inboxes, and a domain
    that receives mail (services/email_check; DNS unreachable → accepted)."""
    from services import email_check
    s = email_check.clean(v, lower=False)
    if not s:
        return s
    verdict = email_check.check(s, dns=dns)
    if not verdict["ok"]:
        raise _bad(verdict["reason"] or "Adresse e-mail invalide.")
    return s


def phone_digits(v: Optional[str]) -> str:
    """The comparison key of a phone — the same person whatever the writing:
    « 06 12 34 56 78 », « +33 6 12 34 56 78 » and « 0033612345678 » all give
    « 0612345678 »."""
    raw = (v or "").strip()
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("0033"):
        digits = digits[4:]
        return digits if digits.startswith("0") else "0" + digits
    if raw.startswith("+") and digits.startswith("33"):
        rest = digits[2:]
        return rest if rest.startswith("0") else "0" + rest
    return digits
