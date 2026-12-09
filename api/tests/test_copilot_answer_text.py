"""
The merchant never reads the model's JSON (user, 2026-12-09: an answer
started with {"reponse":"Bonne question ! …).

    cd api && python3 tests/test_copilot_answer_text.py
"""
import contextlib
import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mongomock
import pymongo

pymongo.MongoClient = mongomock.MongoClient
os.environ.setdefault("JWT_SECRET", "test-secret-answer-text")
os.environ.setdefault("DISABLE_SEED", "1")
passed = failed = 0


def check(label, cond, show=None):
    global passed, failed
    passed += bool(cond)
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or show is None else f" → {str(show)[:300]}"))


with contextlib.redirect_stdout(io.StringIO()):
    import server                      # noqa: F401
from features import copilot_tools as CT

T = lambda raw: CT.parse(raw).get("text")   # noqa: E731
cases = [
    ("plain JSON", '{"reponse": "Bonjour"}', "Bonjour"),
    ("a real line break inside the text", '{"reponse": "Vos samedis :\n- 07/11 : 51 visites\n\nTotal 252"}', "Vos samedis :\n- 07/11 : 51 visites\n\nTotal 252"),
    ("a tab inside the text", '{"reponse": "a\tb"}', "a\tb"),
    ("quotes the model forgot to escape", '{"reponse": "Le « 28 » dit "moyenne" ici."}', 'Le « 28 » dit "moyenne" ici.'),
    ("cut before its end: what is there, up to the last full sentence", '{"reponse":"Bonne question ! Le 28 est une moyenne. Elle semble inclure tous vos jo', "Bonne question ! Le 28 est une moyenne."),
    ("cut at the end of a sentence, quote and brace missing", '{"reponse":"Bonne question ! Elle inclut vos jours d’ouverture.', "Bonne question ! Elle inclut vos jours d’ouverture."),
    ("the key « answer »", '{"answer":"Good question!"}', "Good question!"),
    ("the key « réponse », capital", '{"Réponse": "Oui."}', "Oui."),
    ("words before the JSON", 'Voici : {"reponse": "Vous avez 3 clients."}', "Vous avez 3 clients."),
    ("words after the JSON", '{"reponse": "Vous avez 3 clients."} Bonne journée', "Vous avez 3 clients."),
    ("escapes of a cut answer read back", '{"reponse":"Ligne 1.\\nLigne \\"deux\\".\\nLigne tr', 'Ligne 1.\nLigne "deux".'),
    ("accents written as \\u codes in a cut answer", '{"reponse":"Pr\\u00e9vu. Cut', "Prévu."),
    ("in a fence, cut", '```json\n{"reponse":"Oui. Et', "Oui."),
    ("a decimal is not the end of a sentence", '{"reponse":"Vos samedis : 50.4 visites en moyenne, soit 2.1 fois', "Vos samedis : 50.4 visites en moyenne, soit 2.1 fois…"),
    ("plain text stays as it is", "Vous avez 3 clients.", "Vous avez 3 clients."),
    ("plain text with braces stays as it is", "Utilisez {prenom} dans le message.", "Utilisez {prenom} dans le message."),
    ("an answer list", '{"reponse": ["Un.", "Deux."]}', "Un.\nDeux."),
    ("empty", "", ""),
    ("None", None, ""),
]
for label, raw, want in cases:
    got = T(raw)
    check(label, got == want, repr(got))
for raw in ('{"outils": [', '{"outils": [{"nom": "chif', '{"foo": 1}', '{"reponse": ""}', '{', '{"reponse": null}', '{"reponse":"'):
    check(f"« {raw} » shows nothing of itself (the shop's data answers instead)", T(raw) == "", repr(T(raw)))
p = CT.parse('Je regarde. {"outils": [{"nom": "chiffres", "args": {"periode": "hier"}}]}')
check("a call for tools after words is a call", p["kind"] == "tools" and p["calls"][0]["nom"] == "chiffres", p)
p = CT.parse('{"reponse": "Je regarde", "outils": [{"nom": "chiffres", "args": {}}]}')
check("tools and an answer: the tools first", p["kind"] == "tools", p)
for raw, _ in [(c[1], 0) for c in cases if c[1]]:
    t = T(raw)
    if '"reponse"' in t or t.startswith("{"):
        check("JSON shown", False, t)
print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
