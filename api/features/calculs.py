"""
« Comment c'est calculé » — every figure of the platform explained (user,
2026-12-09: the Copilote said « 28 visites », then that it did not know how
it had counted them — « unacceptable » for an owner or their staff).

One list, features/calculs.json: a name, the page it is on, the rule in plain
words, whether it is an exact figure or an estimate, and the words people use
for it. Three readers, so they never say different things:
  - the « ? » bubbles                       (src/lib/metricHelp.js)
  - the page Aide › Comment c'est calculé   (GET /api/owner/calculs)
  - the Copilote                            (its tool « calcul », its answers)
`lines(key)` adds the calculation with the shop's own numbers, for an account
that may see that page. `FIELDS` ties every number the Copilote receives to
its rule; tests/test_copilot_calculs fails on a new one without.

Mounts at: /api/owner/calculs   Writes nothing.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cached_property, lru_cache
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request

from auth import require_role
from features import role_perms as RP
from features import store_scope as S
from models import TokenData

router = APIRouter(tags=["calculs"])
_db = None
TO = "/dashboard/aide/calculs"
EVERYONE = ["business_owner", "administrateur", "manager", "staff", "membre", "super_admin"]


def init(db):
    global _db
    _db = db


def NOW() -> datetime:                      # the clock (tests set it)
    return datetime.now(timezone.utc)


@lru_cache(maxsize=1)
def load() -> Dict[str, Dict[str, Any]]:
    with open(os.path.join(os.path.dirname(__file__), "calculs.json"), encoding="utf-8") as fh:
        return json.load(fh)


def rule(key: str) -> str:
    """What the figure is, then how it is counted."""
    e = load()[key]
    return f"{e['what']} {e['how']}".strip()


# ---------------------------------------------------------------------------
# every number the Copilote is given → its rule ("" = speaks for itself)
# ---------------------------------------------------------------------------
PLAIN = ""
FIELDS: Dict[str, str] = {
    "clients_total": "clients", "clients_inactifs.nombre": "inactive", "clients_a_risque": "a_risque",
    "anniversaires_7j": "anniversaires", "nouveaux_une_visite": "une_visite",
    "visites_30j": "visits", "evolution_visites_pct": "evolution", "ca_30j_eur": "revenue", "evolution_ca_pct": "evolution",
    "panier_moyen_eur": "basket", "meilleur_jour_ecart_pct": "meilleur_jour",
    "prevision_affluence.visites": "prevision", "frequentation_moyenne_par_jour": "frequentation",
    "moyenne_par_jour_de_semaine": "frequentation", "recommandations.clients": "gain_estime", "impact": "gain_estime",
    "visites": "visits", "chiffre_affaires_eur": "revenue", "clients_venus": "activite", "nouveaux_clients": "new_clients",
    "visites_total": "visits", "ca_total_eur": "revenue", "ca_eur": "revenue",
    "visites_par_jour": "weekdays", "heures_les_plus_chargees.visites": "hours",
    "ca_fidclic_eur": "fidclic", "visites_fidclic": "fidclic", "par_source": "fidclic", "part_du_ca_pct": "impact",
    "attendus_de_toute_facon": "fidclic", "evolution_pct": "evolution",
    "quantite": "products", "ventes": "products",
    "depense_totale_eur": "ltv_total", "panier_eur": "panier_client", "points": "points", "tampons_carte": "encore",
    "recompenses_utilisees": "rewards_used", "par_recompense": "rewards_used", "filleuls": "parrainages",
    "parrainages": "parrainages", "campagnes_recues": "reach", "destinataires": "reach",
    "taux_ouverture_pct": "open_rate", "ouverture_pct": "open_rate", "part_pct": "sources",
    "cartes": "cartes_wallet", "a_ecrire.clients": "cartes_wallet", "total_clients": "clients", "sources.total": "clients", "clients_chercher.total": "clients",
    "montant_eur": "revenue", "depense_eur": "ltv_total", "clients_segment.nombre": "segmentation", "campagnes.nombre": "campaigns_sent",
    "messages_automatiques_recus": "auto:reached", "gain_estime_eur": "effect", "gain_mesure_eur": "effect",
    "clients_en_plus_estimes": "effect", "automatisations.envois": "auto:reached", "clients_touches": "auto:reached",
    "automatisations.taux_ouverture_pct": "auto:open_rate", "ventes_periode_precedente": "products",
    "fenetre_jours": "produits_retour", "sur_10_reviennent": "produits_retour", "jours_pour_revenir": "produits_retour",
    "ca_90_jours_eur": "produits_retour", "one_shot_pas_revenus": "produits_retour",
    "rang": PLAIN, "ex_aequo_hors_liste": PLAIN, "age": PLAIN,
}


# the same name means something else from one tool to the next: « tool.field » wins
def key_of(path: Tuple[str, ...]) -> Optional[str]:
    """The rule of a number found at this path of the facts or of a tool's
    answer. None: nobody has explained it (the test fails)."""
    parts = [str(p) for p in path]
    for i in range(len(parts) - 1, -1, -1):
        for j in range(i):
            if f"{parts[j]}.{parts[i]}" in FIELDS:
                return FIELDS[f"{parts[j]}.{parts[i]}"] or "-"
        if parts[i] in FIELDS:
            return FIELDS[parts[i]] or "-"
    return None


# ---------------------------------------------------------------------------
# reading the question
# ---------------------------------------------------------------------------
def _fold(s: Any) -> str:
    s = "".join(ch for ch in unicodedata.normalize("NFD", str(s or "").lower()) if unicodedata.category(ch) != "Mn")
    s = re.sub(r"\b(?:d|l|qu|c|s|n|j|t|m)['’]", lambda m: m.group(0)[0] + " ", s)      # d'ouverture → d ouverture
    return re.sub(r"[^a-z0-9%€,.?]+", " ", s).strip()


_PAST = r"(?:count|counted|comput|get|got|arriv|came|come up|found|estimat|determin|work(?:ed)? out|figure)"
_HOW = [re.compile(p) for p in (
    r"\bcalcul(?!er un|er une|ez un)", r"\bformule\b", r"\bformula\b", r"\bcomputed\b", r"\bmethode de\b",
    r"\bsur quelle base\b", r"\bbased on what\b",
    r"\bcomment (?:est ce que )?(?:tu|vous|t|on|as|avez|a|c|ce|cette|ces|il|elle|est|sont|fidclic).{0,40}\b(?:compt|obten|obtien|trouv|arriv|determin|estim|mesur|dedui)",
    r"\bd ou (?:ca |cela |ce |cette |il |elle |tu )?(?:vient|sort|viens|sors)(?! (?:mes|nos|les) clients)",
    r"\bd ou viennent (?:ces|ce|les chiffres)", r"\bd ou vien\w+ .{0,30}\d",
    r"\bhow (?:did|does|is|are|was|were|come)\b.{0,40}\b" + _PAST,
    r"\bhow (?:do|did) (?:you|u)\b.{0,30}\b" + _PAST,
    r"\bwhere (?:do|does|did|is|are)\b.{0,40}\b(?:come|coming|from)\b",
    r"\b(?:kaise|kese|kaese)\b.{0,40}\b(?:count|calcul|nikal|nikl|aa?ya|aa?yi|gin[ae]|bana)",
    r"\b(?:kahan?|kaha|kidhar) se\b.{0,20}\b(?:aa?y|nikl|nikal)",
    r"\bpourquoi (?:\w+ ){0,2}\d", r"\bwhy (?:\w+ ){0,2}\d",
)]
_WHAT = re.compile(r"\b(?:c est quoi|qu est ce que?|que veut dire|ca veut dire|que signifie|signifie|explique|expliquer|explain|"
                   r"what (?:is|does|s)\b.*|definition|matlab|difference entre)\b")


def asks_how(question: str) -> bool:
    """Is it asking where a figure comes from, or what it means?"""
    q = _fold(question)
    if any(p.search(q) for p in _HOW):
        return True
    return bool(_WHAT.search(q) and find(question))


_NOT = (r"(?:n ai (?:malheureusement )?pas|n avons pas|ne (?:dispose|connais|sais|possede|vois) pas|ne peux (?:malheureusement )?pas|"
        r"ne suis pas (?:en mesure|capable)|pas en mesure|ignore|impossible|(?:don t|do not|doesn t|can t|cannot) (?:have|know|tell|explain|say)|"
        r"not sure|nahi pata|no details?)")
_CALC = (r"(?:calcul(?!er|ons|ez)|calculat|comput|formule|formula|methode (?:de|utilis|exacte)|facon dont|maniere dont|"
         r"d ou (?:il|elle|ca|cela|ce chiffre) (?:vient|sort)|how (?:it|this|that) (?:is|was|were))")
_DODGE = re.compile(_NOT + r"[^.!?]{0,90}\b" + _CALC)
_DODGE_HOW = re.compile(_NOT + r"[^.!?]{0,40}\b(?:detail|explication|comment (?:ce|cette|il|elle|c est)|cette information|l information|l origine|exact)")


def dodges(reply: str, how: bool = False) -> bool:
    """« Je ne sais pas comment c'est calculé », in whatever words. `how`: the
    question asked for it — « je n'ai pas le détail » is then the same."""
    r = _fold(reply)
    return bool(_DODGE.search(r) or (how and _DODGE_HOW.search(r)))


@lru_cache(maxsize=1)
def _words() -> List[Tuple[str, str]]:
    out = []
    for k, e in load().items():
        for w in {_fold(x) for x in [e["t"], *e.get("mots", "").split(";")]}:
            if len(w) > 1:
                out.append((w, k))
    return sorted(out, key=lambda x: -len(x[0]))


_LITTLE = re.compile(r"\b(?:d|l|de|des|du|le|la|les)\b ?")


def find(text: str) -> List[str]:
    """The figures a sentence names, the most precise first. A name inside a
    longer one is that one (« panier moyen » in « panier moyen par client »)."""
    text = re.sub(r"(?<!le )(?<!mon )(?<!du )(?<!de )(?<!en )(?<!notre )(?<!votre )(?<!quel )(?<!un )\b[cç]a\b", "cela", str(text or "")[:600])
    t = " " + _LITTLE.sub("", _fold(text)) + " "          # « ça » is not « le CA »
    taken: List[Tuple[int, int]] = []
    out: List[str] = []
    for w, k in _words():
        w = _LITTLE.sub("", w).strip()
        for m in re.finditer(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", t) if len(w) > 1 else ():
            if any(a <= m.start() and m.end() <= b and (m.end() - m.start()) < (b - a) for a, b in taken):
                continue
            taken.append((m.start(), m.end()))
            if k not in out:
                out.append(k)
    return out


def _numbers(text: str) -> List[float]:
    """The figures of a sentence: not its dates, hours nor « 30 jours »."""
    t = _fold(text)
    t = re.sub(r"\b(?:20\d\d|\d{1,2}(?:st|nd|rd|th|er|h)\b|\d{1,2} (?:janvier|fevrier|mars|avril|mai|juin|juillet|aout|septembre|octobre|novembre|decembre|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*)", " ", t)
    t = re.sub(r"\b\d+ (?:derni\w+ )?(?:jours?|semaines?|mois|ans?|days?|weeks?|months?|years?)\b", " ", t)
    t = re.sub(r"(?<=\d) (?=\d{3}\b)", "", t)
    return [float(x.replace(",", ".")) for x in re.findall(r"(?<![\d.,])\d+(?:[.,]\d+)?", t)]


# ---------------------------------------------------------------------------
# the calculation with the shop's own numbers
# ---------------------------------------------------------------------------
@dataclass
class Ctx:
    token: Any
    request: Any
    scope: Any
    now: datetime
    period: Optional[Dict[str, Any]] = None

    @property
    def tid(self) -> str:
        return self.token.tenant_id

    @cached_property
    def shop(self):
        from features import copilot as K, insights_page as E
        shop = E.Shop(self.tid, self.now, self.scope)
        shop.viewer = getattr(self.token, "email", None)
        return shop

    @cached_property
    def recs(self) -> List[Dict[str, Any]]:
        from features import copilot as K
        return K._for(self.token, K.recommendations(self.shop))

    @cached_property
    def forecast(self) -> Dict[str, Any]:
        from features import copilot as K
        return K.forecast_week(self.shop)

    @cached_property
    def rules(self):
        from features import customer_rules as R
        return R.load(self.tid)

    @cached_property
    def pages(self) -> set:
        return RP.open_pages(self.token, {e["page"] for e in load().values()} | {"analytics", "insights", "customers"}, self.request)

    def may(self, key: str) -> bool:
        return NEEDS.get(key, {load()[key]["page"]}) <= self.pages

    @property
    def per(self) -> Dict[str, Any]:
        from features import copilot as K
        return self.period or K.period_of("", self.now)


# a calculation that shows figures of other pages than its own
NEEDS = {"croissance": {"ai", "analytics", "insights"}, "gain_estime": {"insights"}, "frequentation": {"analytics"},
         "prevision": {"analytics"}, "activite": {"analytics"}, "meilleur_jour": {"analytics"}, "basket": {"analytics"},
         "evolution": {"analytics"}, "goal": {"analytics"}, "impact": {"analytics"}, "objectif_manque": {"analytics"}}
WD = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]


def _n(x: float, d: int = 1) -> str:
    s = f"{x:.{d}f}".replace(".", ",")
    return s[:-2] if d == 1 and s.endswith(",0") else s


def _pl(n: Any, one: str, many: Optional[str] = None) -> str:
    return f"{n} {one if abs(float(n)) < 2 else (many or one + 's')}"


def _eur(x: float) -> str:
    from features import copilot as K
    return K._eur_exact(x)


def _frequentation(c: Ctx) -> List[str]:
    from features import copilot as K
    by, off = K.weekday_samples(c.shop)
    kept = {w: v for w, v in sorted(by.items()) if len([x for x in v if x]) >= 3 and w not in off}
    if len(kept) < 3:
        return []
    out = []
    for w in range(7):
        if w in kept:
            v = kept[w]
            out.append(f"{WD[w]} : {_n(sum(v) / len(v))} visites par jour ({_pl(sum(v), 'visite')} sur {_pl(len(v), 'jour ouvert', 'jours ouverts')})")
        elif w in off:
            out.append(f"{WD[w]}, pas compté : jour de fermeture")
        else:
            out.append(f"{WD[w]}, pas compté : des visites sur moins de 3 de ces jours en 8 semaines")
    avgs = [sum(v) / len(v) for v in kept.values()]
    out.append(f"La moyenne de ces {len(avgs)} jours : ({' + '.join(_n(a) for a in avgs)}) ÷ {len(avgs)} = "
               f"{_n(sum(avgs) / len(avgs))} visites par jour ouvert.")
    return out


def _prevision(c: Ctx) -> List[str]:
    out = []
    for d in c.forecast["days"]:
        day = datetime.fromisoformat(d["date"])
        head = f"{WD[d['weekday']]} {day:%d/%m}"
        if d.get("closed"):
            out.append(f"{head} : fermé")
            continue
        s = f"{head} : {_n(d['base'])} visites d'habitude ce jour-là"
        if d.get("weather_applied"):
            s += f" × {_n(c.forecast['rain_factor'], 2)} (pluie)"
        if d.get("holiday_factor"):
            s += f" × {_n(d['holiday_factor'], 2)} ({d['holiday']['name']})"
        out.append(s + (f" = {_n(d['predicted'])}" if d["predicted"] != d["base"] else ""))
    return out


def _gain(c: Ctx, number: Optional[float] = None) -> List[str]:
    from features import copilot as K
    recs = [r for r in c.recs if r["kind"] == "campaign" and r.get("ids")]
    if number is not None:
        hit = [r for r in recs if round(number) in (round(r["worth"]["visits"]), round(r["worth"]["euros"]))]
        recs = hit or recs
    by_id = {p["id"]: p for p in c.shop.people}
    out = []
    for r in recs[:1 if number is not None else 4]:
        bands: Dict[float, List[Dict[str, Any]]] = {}
        for i in r["ids"]:
            if i in by_id:
                bands.setdefault(K._p_mid(by_id[i], c.now), []).append(by_id[i])
        sums = " + ".join(f"{_pl(len(v), 'client')} × {_n(p * 100)} %" for p, v in sorted(bands.items(), reverse=True))
        out.append(f"« {r['title']} » ({_pl(len(r['ids']), 'client')}) : {sums} = {_n(r['worth']['visits'])} visites estimées ; "
                   f"chacune × le panier moyen du client = {_eur(r['worth']['euros'])}")
    return out


def _figures(c: Ctx, what: str) -> List[str]:
    from features import copilot as K
    per = c.per
    f = K.period_figures(c.tid, per, c.scope)
    b = f["previous"]
    label = per["label"][0].upper() + per["label"][1:]
    evo = lambda k, fmt: (f"Avant : {fmt(b[k])}. Évolution : ({fmt(f[k])} − {fmt(b[k])}) ÷ {fmt(b[k])} = {round((f[k] - b[k]) / b[k] * 100):+d} %"  # noqa: E731
                          if b[k] else "Rien sur la période d'avant : pas d'évolution affichée.")
    visits = lambda n: _pl(n, "visite")       # noqa: E731
    if what == "basket":
        return ([f"{label} : {_eur(f['revenue'])} ÷ {visits(f['visits'])} = {_eur(f['basket'])}"] if f["visits"] else [])
    if what == "revenue":
        return [f"{label} : {visits(f['visits'])}, {_eur(f['revenue'])} en tout.", evo("revenue", _eur)]
    if what == "activite":
        return [f"{label} : {visits(f['visits'])}, {_eur(f['revenue'])}, {_pl(f['clients'], 'client différent', 'clients différents')}.",
                *([f"Panier : {_eur(f['revenue'])} ÷ {visits(f['visits'])} = {_eur(f['basket'])}"] if f["visits"] else [])]
    return [f"{label} : {visits(f['visits'])}.", evo("visits", visits)]


def _retour(c: Ctx) -> List[str]:
    n = len(c.shop.people)
    k = len([p for p in c.shop.people if int(p.get("visits") or 0) >= 2])
    return [f"{_pl(k, 'client')} venus au moins deux fois ÷ {_pl(n, 'client')} = {round(k / n * 100)} %"] if n else []


def _par_client(c: Ctx) -> List[str]:
    n, v = len(c.shop.people), sum(int(p.get("visits") or 0) for p in c.shop.people)
    return [f"{_pl(v, 'visite')} depuis l'inscription ÷ {_pl(n, 'client')} = {_n(v / n)} par client"] if n else []


def _ltv(c: Ctx) -> List[str]:
    n, s = len(c.shop.people), sum(float(p.get("total_amount_paid") or 0) for p in c.shop.people)
    return [f"{_eur(s)} dépensés par vos clients actuels ÷ {_pl(n, 'client')} = {_eur(s / n)}"] if n else []


def _inactifs(c: Ctx) -> List[str]:
    from features import customer_rules as R, insights_page as E
    return [f"Votre règle « Client actif » : {R.active_days(c.rules)} jours. {_pl(len(E._inactive(c.shop)), 'client')} "
            f"sans visite depuis plus longtemps, sur {len(c.shop.people)}."]


def _fideles(c: Ctx) -> List[str]:
    from features import clients_page as CP, customer_rules as R
    r = R.rule(c.rules, "fidele")
    k = len([p for p in c.shop.people if CP.is_loyal(p, c.now, c.rules)])
    vpm = next((x.get("value") for x in (r or {}).get("conditions") or [] if x.get("type") == "visits_per_month"), None)
    off = not r or not r.get("enabled", True)
    said = (f"Votre règle est désactivée : au moins {CP.LOYAL_VISITS} visites." if off
            else f"Votre règle : au moins {vpm} visites par mois en moyenne." if vpm else "Votre règle « Client fidèle ».")
    return [f"{said} {_pl(k, 'client')} la remplissent, sur {len(c.shop.people)}."]


def _count(fn_name: str, *a) -> Callable[[Ctx], List[str]]:
    def run(c: Ctx) -> List[str]:
        from features import insights_page as E
        return [f"{_pl(len(getattr(E, fn_name)(c.shop, *a)), 'client')} aujourd'hui, sur {len(c.shop.people)}."]
    return run


def _meilleur(c: Ctx) -> List[str]:
    from features import insights_page as E
    best = E._best_weekday(c.shop)
    if not best:
        return []
    visits, dates = c.shop.tot["d56"].by_weekday()
    out = [f"{WD[d]} : {_n(visits[d] / dates[d])} visites ({visits[d]} sur {dates[d]} jours)" for d in sorted(visits) if dates[d] >= 3]
    return out + [f"{WD[best['weekday']].capitalize()} est à {best['lift']:+d} % de la moyenne des autres jours."]


def _objectif(c: Ctx) -> List[str]:
    from features import dashboard_home as D
    goal = D.goal_target(c.shop.tenant, c.scope)
    ca = c.shop.tot["month"].revenue
    if goal <= 0:
        return ["Aucun objectif n'est fixé pour le moment."]
    return [f"{_eur(ca)} encaissés depuis le 1er ÷ {_eur(goal)} d'objectif = {round(ca / goal * 100)} % ; il manque {_eur(max(0.0, goal - ca))}."]


def _impact(c: Ctx) -> List[str]:
    from features import fidclic_impact as FI, visit_days as VD
    tot = VD.span_many(c.tid, c.scope, [(c.per["start"], c.per["end"])], c.now)[0]
    imp, rev = tot.impact(), round(tot.revenue, 2)
    names = {k: label for k, label, _ in FI.SOURCES}
    out = [f"{names[k]} : {_eur(s['revenue'])} ({_pl(s['visits'], 'visite')})" for k, s in imp["sources"].items() if s["visits"]]
    out.append(f"{c.per['label'][0].upper()}{c.per['label'][1:]} : {_eur(imp['revenue'])} en tout"
               + (f", soit {_eur(imp['revenue'])} ÷ {_eur(rev)} = {round(imp['revenue'] / rev * 100)} % de votre chiffre d'affaires." if rev else "."))
    at = imp.get("attendus") or {}
    if at.get("visits"):
        out.append(f"À part, « attendus de toute façon » : {_eur(at['revenue'])} ({_pl(at['visits'], 'visite')}).")
    return out


def _croissance(c: Ctx) -> List[str]:
    from features import copilot as K
    g = K.growth(c.shop, c.recs, 30)
    if not g["clients_targeted"]:
        return []
    base = c.shop.monthly
    return [f"Pour 30 jours : {len(g['campaigns'])} campagnes conseillées, {_pl(g['clients_targeted'], 'client')} visés, une fois chacun.",
            f"Panier × chance de revenir de chacun = {_eur(g['euros'])}"
            + (f" ; ÷ {_eur(base)} de chiffre d'affaires des 30 derniers jours = {g['pct']:+d} %." if g["pct"] is not None else "."),
            *[f"{r['label'].capitalize()} : {r['value']}{' %' if r.get('unit') else ''}" for r in g["rows"] if r["value"] is not None]]


def _nouveaux(c: Ctx) -> List[str]:
    n = _db.customers.count_documents({**S.customer_filter(c.scope), "created_at": {"$gte": c.per["start"], "$lte": c.per["end"]}})
    return [f"{c.per['label'][0].upper()}{c.per['label'][1:]} : {_pl(n, 'carte créée', 'cartes créées')}."]


def _jours(c: Ctx) -> List[str]:
    from features import visit_days as VD
    days, _ = VD.span_many(c.tid, c.scope, [(c.per["start"], c.per["end"])], c.now, judge=False)[0].by_weekday()
    return [f"{WD[d]} : {_pl(days[d], 'visite')}" for d in sorted(days)]


def _du_site(c: Ctx) -> List[str]:
    from services import sources as SRC
    people = c.shop.people
    n = sum(1 for p in people if SRC.key_of(p) == "website")
    if not people:
        return []
    return [f"{_pl(n, 'client')} « Site web » sur {len(people)}, soit {_n(n * 100 / len(people))} %."]


LIVE: Dict[str, Callable[[Ctx], List[str]]] = {
    "frequentation": _frequentation, "prevision": _prevision, "gain_estime": _gain, "opportunite": _gain,
    "basket": lambda c: _figures(c, "basket"), "revenue": lambda c: _figures(c, "revenue"),
    "visits": lambda c: _figures(c, "visits"), "evolution": lambda c: _figures(c, "visits"), "activite": lambda c: _figures(c, "activite"),
    "fidelisation:retention": _retour, "fidelisation:returning": _retour, "avg_visits": _par_client, "ltv": _ltv, "ltv_total": _ltv,
    "inactive": _inactifs, "loyal": _fideles, "clients": lambda c: [f"{_pl(len(c.shop.people), 'client')} avec une carte."],
    "a_risque": _count("_at_risk"), "une_visite": _count("_one_timers"), "anniversaires": _count("_birthdays", 7),
    "meilleur_jour": _meilleur, "goal": _objectif, "objectif_manque": _objectif, "fidclic": _impact, "impact": _impact,
    "croissance": _croissance, "new_clients": _nouveaux, "weekdays": _jours, "source_site_web": _du_site,
}


def lines(key: str, c: Ctx, number: Optional[float] = None) -> List[str]:
    """The calculation in this shop, one line each. [] when there is nothing
    to show; a failure is never the reader's problem."""
    fn = LIVE.get(key)
    if fn is None:
        return []
    try:
        return _gain(c, number) if fn is _gain else fn(c)
    except Exception as exc:            # noqa: BLE001
        print(f"calculs: {key} unavailable ({exc})")
        return []


# ---------------------------------------------------------------------------
# the Copilote
# ---------------------------------------------------------------------------
def _known(c: Ctx) -> List[Tuple[float, str]]:
    """The figures the Copilote puts in its answers, with their rule — how
    « 28 » in a question is recognised."""
    from features import copilot as K
    out: List[Tuple[float, str]] = []
    if "analytics" in c.pages:
        if c.forecast.get("mean"):
            out.append((c.forecast["mean"], "frequentation"))
            out += [(b, "frequentation") for b in K._weekday_bases(c.shop).values()]
            out += [(d["predicted"], "prevision") for d in c.forecast["days"] if not d.get("closed")]
        m = c.shop.tot["d30"]
        out += [(m.n, "visits"), (m.revenue, "revenue"), (m.revenue / m.n if m.n else 0, "basket")]
    if "insights" in c.pages:
        out += [(r["worth"][u], "gain_estime") for r in c.recs if r.get("worth") for u in ("visits", "euros")]
    if "customers" in c.pages:
        from features import insights_page as E
        out += [(len(E._inactive(c.shop)), "inactive"), (len(E._at_risk(c.shop)), "a_risque"),
                (len(E._one_timers(c.shop)), "une_visite"), (len(c.shop.people), "clients")]
    return out


def _by_number(text: str, c: Ctx) -> List[Tuple[str, float]]:
    out: List[Tuple[str, float]] = []
    nums = [x for x in _numbers(text) if x >= 5]
    known = _known(c) if nums else []
    for x in nums[:4]:
        for v, k in known:
            if (abs(v - x) < 0.06 or (x == int(x) and round(v) == x)) and k not in [a for a, _ in out]:
                out.append((k, x))
                break
    return out


def explain(text: str, c: Ctx, before: str = "", limit: int = 3) -> List[Dict[str, Any]]:
    """The figures a question is about — the number it quotes, then the name
    it gives, then what the last answer was about — each with its rule and,
    for an account that may see it, the calculation with the shop's numbers."""
    text = str(text or "")[:600]
    hits: List[Tuple[str, Optional[float]]] = list(_by_number(text, c))
    hits += [(k, None) for k in find(text)]
    quoted = [x for x in _numbers(text) if x >= 5]
    if not hits and before and (not quoted or set(quoted) & set(_numbers(before[:1500]))):   # a number it never said: no guess
        hits = list(_by_number(before[:1500], c)) + [(k, None) for k in find(before[:1500])]
    out, seen = [], set()
    for k, x in hits:
        if k in seen:
            continue
        seen.add(k)
        e = load()[k]
        row = {"cle": k, "nom": e["t"], "regle": rule(k), "type": e["type"]}
        got = lines(k, c, x) if c.may(k) else []
        if got:
            row["chez_vous"] = got
        elif not c.may(k):
            row["acces"] = "Ce compte n'a pas accès aux chiffres de cette page : donne la règle, sans chiffre."
        out.append(row)
        if len(out) >= limit:
            break
    return out


def text_of(rows: List[Dict[str, Any]]) -> str:
    """The explanation without a model: the rule, then the shop's numbers."""
    if not rows:
        return ("Chaque chiffre de FidClic a sa règle de calcul. Dites-moi lequel (« panier moyen », « clients inactifs », "
                "« visites par jour »…) et je vous montre le calcul, ou ouvrez « Comment c'est calculé ».")
    r = rows[0]
    out = f"« {r['nom']} » : {r['regle']}"
    if r.get("chez_vous"):
        out += "\n\nChez vous :\n" + "\n".join(f"• {x}" for x in r["chez_vous"])
    elif r.get("acces"):
        out += "\n\nVotre accès ne permet pas de voir ces chiffres ; le propriétaire peut vous l'ouvrir."
    if r["type"] == "estimation":
        out += "\n\nC'est une estimation, pas un résultat garanti."
    return out


def action(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"label": "Comment c'est calculé", "kind": "navigate", "to": TO + (f"?c={rows[0]['cle']}" if rows else "")}


# ---------------------------------------------------------------------------
# the page
# ---------------------------------------------------------------------------
def _ctx(token: TokenData, request: Request) -> Ctx:
    return Ctx(token, request, S.resolve(token, request), NOW())


@router.get("/api/owner/calculs")
def listing(request: Request = None, token_data: TokenData = Depends(require_role(EVERYONE, partial_ok=True))):
    figs = load()
    opened = RP.open_pages(token_data, {e["page"] for e in figs.values()}, request)
    pages = []
    for p in RP.PAGES:
        items = [{"key": k, "nom": e["t"], "mots": e.get("mots", ""), "regle": rule(k), "pourquoi": e.get("why"), "type": e["type"],
                  "detail": k in LIVE and NEEDS.get(k, set()) <= opened,
                  "ou": {"label": p["label"], "to": p["to"]}}
                 for k, e in figs.items() if e["page"] == p["key"] and p["key"] in opened]
        if items:
            pages.append({"key": p["key"], "label": p["label"], "items": items})
    return {"pages": pages}


@router.get("/api/owner/calculs/{key}")
def one(key: str, request: Request = None, token_data: TokenData = Depends(require_role(EVERYONE, partial_ok=True))):
    e = load().get(key)
    if not e:
        raise HTTPException(status_code=404, detail="Chiffre inconnu.")
    c = _ctx(token_data, request)
    if e["page"] not in c.pages:
        raise HTTPException(status_code=403, detail="Votre accès ne permet pas de voir ce chiffre.")
    return {"key": key, "nom": e["t"], "regle": rule(key), "type": e["type"], "chez_vous": lines(key, c) if c.may(key) else []}
