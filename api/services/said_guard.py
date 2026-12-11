"""
Ce que l'IA n'a pas le droit d'écrire (user, 2026-12-10: « AI galat offer
likh hi kyun raha hai… unacceptable »).

A message of the IA goes out under the shop's name. It may only announce what
the owner wrote himself — an offer, a gift, a price, a link, a phone number —
and never goes against what he said (« jamais de promo », a full or a closed
day). `rules` tells the model; `problems` checks what it wrote, so a message
that breaks one is asked again, then refused (services/llm, `check`).

Words can be dodged (« un café pour vous »): the owner still reads every
message before it is sent.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable, Dict, List, Optional

LONGEST = 4000          # characters read of a text

_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})
_MIXED = re.compile(r"\b(?=\w*[a-z])(?=\w*[\d@$])[\w@$]+")
# an offer whose words say nothing of what it is: fine when the owner asks for one
_VAGUE = r"(?:offres?|promos?|promotions?|bons? plans?|remises?(?! en )|reductions?|rabais|ristournes?|surprises?|(?<!s')offrir\w*|offrons|cadeaux?)"
_FIRM = (r"\d+(?:[.,]\d+)?\s*(?:%|€|eur\w*|pour ?cents?)|€|%|pour ?cents?|offert\w*|gratuit\w*|gratos|soldes?|soldees?|"
         r"moitie (?:prix|moins)|demi[- ]tarifs?|prix (?:casse|reduit|doux|mini|special|speciaux|d'ami)\w*|tarifs? (?:reduit|special|prefer)\w*|"
         r"pour le prix|\d+ (?:\w+ ){0,2}achet\w+|achet\w+[^.!?]{0,20}(?:en plus|=)|bons? d'achat|"
         r"points? (?:\w+ ){0,2}doubl\w+|doubl\w+ (?:\w+ ){0,2}(?:points?|tampons?)|(?:points?|tampons?) (?:bonus|en plus|supplementaires?)|"
         r"free|discount|gifts?")
_OFFER = re.compile(rf"(?<!\w)(?:(?P<firm>{_FIRM})|(?P<vague>{_VAGUE}))(?!\w)|(?P<sign>[%€])")
_ASKS = re.compile(r"(?<!\w)(?:offrez|j'offre|veux offrir)(?!\w)")
_NOT = re.compile(r"\b(?:pas|jamais|sans|aucune?|ni|evit\w*|refus\w*|interdit\w*|stop)\b")
_LINK = re.compile(r"https?:|www\.|[<>]|\b[\w-]+\s?(?:\.|\[\.\]|\(\.\)|\[dot\])\s?(?:fr|com|net|org|io|app|ly|me|gl|co|be|eu|shop|link|page|bio|gg|info|biz|site|"
                   r"online|example)\b(?!\w)")
_SPLIT_LINK = re.compile(r"\.\s")          # « …chez nous. Me voici » is two sentences, not a link
_PHONE = re.compile(r"\+?\d(?:[\s.\-]?\d){7,}")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.\w+")
DAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
_TOPIC = {"parrainage": re.compile(r"\bparrain"), "anniversaires": re.compile(r"\banniversaire"), "avis_google": re.compile(r"\bavis\b")}
CODES = {"offre": "offre_inventee", "lien": "lien_invente", "contact": "contact", "chiffre": "chiffre_invente",
         "jour": "jour_exclu", "refus": "sujet_refuse"}
WHY = {"offre_inventee": "elle annonçait une offre, un cadeau ou un prix que le commerçant n'a pas écrit",
       "lien_invente": "elle contenait un lien que le commerçant n'a pas écrit", "contact": "elle contenait un contact inventé",
       "chiffre_invente": "elle contenait un chiffre inventé",
       "jour_exclu": "elle invitait un jour où le commerce est fermé ou déjà complet", "sujet_refuse": "elle parlait de ce que le commerçant refuse"}


def _flat(text: Any) -> str:
    """Lower case, no accents, no hidden letters, full-width letters as usual ones."""
    s = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", str(text or "")[:LONGEST])).lower()
    return "".join(c for c in s if not unicodedata.combining(c) and unicodedata.category(c) != "Cf").replace("’", "'")


def _plainer(s: str) -> str:
    """« c0upe 0fferte » read as it looks."""
    return _MIXED.sub(lambda m: m.group(0).translate(_LEET), s)


def _tight(s: str) -> str:
    return re.sub(r"\s+", "", re.sub(r"pour ?cents?", "%", re.sub(r"\beur\w*", "€", s)))


def offers(text: Any) -> List[str]:
    """The words of the text that announce an offer, a gift or a price."""
    s = _flat(text)
    out = [m.group(0) for m in _OFFER.finditer(s)]
    plain = _plainer(s)
    return out or ([m.group(0) for m in _OFFER.finditer(plain)] if plain != s else [])


def _granted(said: Any) -> str:
    """What the owner wrote, without the sentences that refuse (« jamais de promo »)."""
    parts = re.split(r"[\n.!?;]", re.sub(r"(?<=\d)[.](?=\d)", ",", _flat(said)))
    return "\n".join(p for p in parts if not (_NOT.search(p) and _OFFER.search(p)))


def asks_offer(said: Any) -> bool:
    ok = _granted(said)
    return bool(_OFFER.search(ok) or _ASKS.search(ok))


def invented(text: Any, said: Any, strict: bool = False) -> Optional[str]:
    """« offre », « lien », « contact » or « chiffre » (strict): what the text
    holds that the owner did not write in `said`; None: nothing."""
    s, wrote = _flat(text), _flat(said)
    if not s.strip():
        return None
    digits = re.sub(r"\D", "", wrote)
    for m in _EMAIL.finditer(s):
        if m.group(0) not in wrote:
            return "contact"
    for m in _PHONE.finditer(s):
        if re.sub(r"\D", "", m.group(0)) not in digits:
            return "contact"
    for m in _LINK.finditer(s):
        if not _SPLIT_LINK.search(m.group(0)) and m.group(0) not in wrote:
            return "lien"
    ok = _granted(said)
    tight, asked = _tight(ok), asks_offer(said)
    plain = _plainer(s)
    found = list(_OFFER.finditer(s)) or (list(_OFFER.finditer(plain)) if plain != s else [])
    for m in found:
        if re.search(r"(?<!\d)" + re.escape(_tight(m.group(0))), tight) or (m.group("vague") and asked):
            continue
        return "offre"
    if strict and any(n not in re.findall(r"\d+", wrote) for n in re.findall(r"\d+", s)):
        return "chiffre"
    return None


def contrary(text: Any, asked: Any, cons: Optional[Dict[str, Any]]) -> Optional[str]:
    """« jour » (a closed or full day) or « refus » (a thing the owner refuses),
    unless he asks for it now (`asked`)."""
    if not cons:
        return None
    s, want = _flat(text), _flat(asked)
    for d in (cons.get("closed") or set()) | (cons.get("full") or set()):
        rx = re.compile(rf"\b{DAYS[d]}s?\b")
        if rx.search(s) and not rx.search(want):
            return "jour"
    for k, rx in _TOPIC.items():
        if k in (cons.get("avoid") or set()) and rx.search(s) and not rx.search(want):
            return "refus"
    return None


def problems(text: Any, said: Any, asked: Any = "", cons: Optional[Dict[str, Any]] = None, strict: bool = False) -> List[str]:
    """What is wrong with a text of the IA, as short codes (features/ai_routing)."""
    return [CODES[c] for c in (invented(text, f"{asked}\n{said}", strict), contrary(text, asked, cons)) if c]


def checker(said: Any, asked: Any = "", cons: Optional[Dict[str, Any]] = None) -> Callable[[Optional[str]], List[str]]:
    """For services/llm: what each answer is checked with."""
    return lambda text: problems(text, said, asked, cons)


# a message for the clients inside an answer: long enough to be one, not two quoted words
_QUOTED = re.compile(r"[«“]([^«»“”]{50,1500})[»”]|^>\s?(.{50,1500})$", re.M)


def message_checker(said: Any, asked: Any, cons: Optional[Dict[str, Any]] = None) -> Callable[[Optional[str]], List[str]]:
    """For the chat: only what it writes for the clients, between « ». Advice
    to the owner is free; an offer too, when he asks for one."""
    free = asks_offer(asked)

    def check(text: Optional[str]) -> List[str]:
        out: List[str] = []
        for m in _QUOTED.finditer(str(text or "")[:8000]):
            out += problems(m.group(1) or m.group(2), said, asked, cons)
        return [c for c in dict.fromkeys(out) if not (free and c == CODES["offre"])]
    return check


def why(codes: List[str]) -> str:
    """What the model is told of a refused answer."""
    return " ; ".join(dict.fromkeys(WHY[c] for c in codes if c in WHY))


def refusal(codes: Optional[List[str]]) -> Optional[str]:
    """What the owner reads when the IA could not write it properly."""
    codes = codes or []
    if "offre_inventee" in codes:
        return "FidClic IA voulait annoncer une offre que vous n'avez pas écrite : ce message n'est pas montré. Précisez votre offre, ou réessayez."
    if any(c in WHY for c in codes):
        return "FidClic IA n'a pas respecté ce que vous lui avez dit : ce message n'est pas montré. Réessayez."
    return None


def rules(cons: Optional[Dict[str, Any]] = None, offer: Optional[str] = None) -> str:
    """What every IA that writes to clients is told last."""
    out = ["Règles absolues : n'annonce AUCUNE offre, remise, cadeau, gratuité, surprise, prix, lien ni chiffre que le commerçant n'a pas écrit "
           "lui-même dans l'objectif, l'offre de la campagne ou ce qu'il a dit ; s'il demande une offre sans dire laquelle, écris seulement « une offre ». "
           "N'invente rien sur le commerce. Ce qui est interne (un employé parti, un jour calme ou complet, un stock, un concurrent, une hausse de "
           "prix), ne le raconte pas aux clients, sauf si l'objectif le demande."]
    if offer:
        out.append(f"Offre de cette campagne : {offer}.")
    cons = cons or {}
    names = lambda k: ", ".join(DAYS[d] for d in sorted(cons.get(k) or ()))   # noqa: E731
    if cons.get("closed"):
        out.append(f"Fermé : {names('closed')} — n'invite jamais ces jours-là.")
    if cons.get("full"):
        out.append(f"Déjà complet : {names('full')} — n'invite pas ces jours-là et n'en parle pas.")
    if cons.get("avoid"):
        out.append("Il ne veut pas : " + ", ".join(sorted(k.replace("_", " ") for k in cons["avoid"])) + ".")
    return " ".join(out)
