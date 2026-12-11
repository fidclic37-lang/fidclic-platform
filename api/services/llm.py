"""
LLM text helper — one thin function to turn a prompt into text.

Used by Le Conseiller (advisory phrasing) and any feature that wants a natural
French sentence over deterministic facts. Deliberately tiny: detection logic
stays rule-based and testable; the LLM only *phrases* what the rules found, so a
missing key or a bad model reply degrades to the caller's template, never a crash.

CONFIG
    LLM_PROVIDER   "anthropic" | "groq" | "nvidia".
                   Defaults to "anthropic" when ANTHROPIC_API_KEY is set,
                   otherwise "groq" — so dropping the key in is enough to put
                   every agent on Claude without touching another variable.
    ANTHROPIC_API_KEY / GROQ_API_KEY / NVIDIA_API_KEY
    LLM_MODEL      the model of a provider other than Claude. Claude's model is
                   per job (features/ai_routing, Super admin › Routage).
    A provider that fails hands over to the next one with a key, in the
    order groq → nvidia → anthropic (after the chosen one).

SEAM
    _force_complete = callable(system, user) -> str   for deterministic tests.
"""
from __future__ import annotations

import re
import logging
import os
from typing import Any, Optional

logger = logging.getLogger("fidelitour.llm")

_force_complete = None

# The last model call of this request / job, for the learning log
# (features/learning_log): its prompt and its answer, never stored here.
import contextvars as _cv
_LAST: _cv.ContextVar = _cv.ContextVar("llm_last_call", default=None)


def last_call() -> Optional[dict]:
    return _LAST.get()


# Which model this call is for: a forced reply in a test can tell.
_ASKED: _cv.ContextVar = _cv.ContextVar("llm_asked_model", default=None)


def asked_model() -> Optional[str]:
    return _ASKED.get()

_ENDPOINTS = {
    "anthropic": ("https://api.anthropic.com/v1/messages",
                  "ANTHROPIC_API_KEY", "claude-sonnet-5-5"),
    "groq": ("https://api.groq.com/openai/v1/chat/completions",
             "GROQ_API_KEY", "llama-3.3-70b-versatile"),
    "nvidia": ("https://integrate.api.nvidia.com/v1/chat/completions",
               "NVIDIA_API_KEY", "meta/llama-3.3-70b-instruct"),
}

ANTHROPIC_VERSION = "2023-06-01"


def _provider_name() -> str:
    explicit = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if explicit in _ENDPOINTS:
        return explicit
    # No explicit choice: prefer Claude when its key is present, else Groq.
    return "anthropic" if os.environ.get("ANTHROPIC_API_KEY", "").strip() else "groq"


def _provider() -> tuple:
    return _ENDPOINTS[_provider_name()]


# When the first provider fails (no key, quota, timeout), the next one with a
# key answers (QA F05, 2026-10-08: Groq failed and FidClic IA fell back to a
# canned reply although an NVIDIA key was there).
FALLBACK_ORDER = ("groq", "nvidia", "anthropic")


def _chain() -> list:
    first = _provider_name()
    return [first] + [p for p in FALLBACK_ORDER if p != first]


def _has_key(name: str) -> bool:
    return bool(os.environ.get(_ENDPOINTS[name][1], "").strip())


def is_configured() -> bool:
    """Any provider with a key can answer."""
    return any(_has_key(p) for p in _ENDPOINTS)


def complete(system: str, user: str, *, max_tokens: int = 400,
             temperature: float = 0.4, feature: Optional[str] = None,
             tenant_id: Any = None, read: Any = None, check: Any = None) -> Optional[str]:
    """Return the model's text, or None if no provider answered (caller falls back).

    Every call goes through the AI meter (features/ai_meter): billed to the
    shop of the request (or `tenant_id`, for background jobs), refused when a
    limit is reached — then None, like a provider that did not answer.
    `tenant_id` left out: the shop of the request.

    The job (`feature`) picks Claude's model; an answer that fails its checks
    goes once to the next model up, then None (features/ai_routing). `read(raw)`
    picks the answer to check out of a wrapper; None: nothing to check.
    `check(text)` adds the caller's own checks, as codes (services/said_guard):
    the stronger model is told what was wrong."""
    from features import ai_meter as AM, ai_routing as R
    feature = feature or (AM._ctx.get() or {}).get("feature")   # named by AM.scope(…)

    def own_faults(txt: Optional[str]) -> list:
        try:
            return list(check(read(txt) if read else txt) or []) if check else []
        except Exception as exc:               # noqa: BLE001 — a broken check never loses the answer
            logger.warning("AI checks failed: %s", exc)
            return []

    def faults(txt: Optional[str]) -> list:
        try:
            found = R.problems(feature, read(txt) if read else txt, system, user)
        except Exception as exc:               # noqa: BLE001
            logger.warning("AI checks failed: %s", exc)
            found = []
        return found + own_faults(txt)

    model = R.model_for(feature)
    args = (system, user, max_tokens, temperature, feature, tenant_id)
    txt = _ask(model, *args)
    why = faults(txt) if txt else []
    if not why:
        return txt
    up = R.stronger(model)
    if up and (_force_complete is not None or _has_key("anthropic")):
        R.note(feature, "escalated", why)
        wrong = own_faults(txt)
        if wrong:
            from services import said_guard as G
            told = G.why(wrong)
            args = (system, f"{user}\n\nTa première réponse a été refusée : {told}. Réécris-la sans cela." if told else user, *args[2:])
        txt = _ask(up, *args, climbing=True)
        if txt and not faults(txt):
            return txt
    R.note(feature, "rejected", why)
    _LAST.set(None)
    return None


def _ask(claude_model: str, system: str, user: str, max_tokens: int, temperature: float,
         feature: Optional[str], tenant_id: Any, climbing: bool = False) -> Optional[str]:
    """One answer. A climb goes to that very Claude model or nowhere: a weaker
    one, or another provider, would be no climb."""
    from features import ai_meter as AM
    tid = AM._UNSET if tenant_id is None else tenant_id
    if _force_complete is not None:
        if not AM.allow_forced(feature, tid):
            return None
        _ASKED.set(claude_model)
        txt = _force_complete(system, user)
        _LAST.set({"system": system, "user": user, "text": txt, "model": "test", "provider": "test"})
        return txt
    cache_ttl = 600 if temperature <= 0.3 else 0          # a creative call (« Rédiger ») wants a new idea each time
    for i, name in enumerate(("anthropic",) if climbing else _chain()):
        if not _has_key(name):
            continue
        default = _ENDPOINTS[name][2]
        chosen = claude_model if name == "anthropic" else (_model_for(name) if i == 0 else default)
        for model in (chosen,) if climbing else dict.fromkeys((chosen, default)):   # the chosen model, then the default once
            txt, err = _call(name, model, system, user, max_tokens, temperature, feature, tid, cache_ttl)
            if txt:
                _LAST.set({"system": system, "user": user, "text": txt, "model": model, "provider": name})
                return txt
            if err == "blocked":                           # a limit, not a provider: no other provider either
                return None
            logger.warning("LLM %s / %s gave no answer", name, model)
    return None


def _model_for(name: str) -> str:
    """LLM_MODEL, when it belongs to this provider — a Groq model name left in
    LLM_MODEL must not be sent to Claude (and the other way round). Claude's
    calls take their model from the routing table."""
    m = os.environ.get("LLM_MODEL", "").strip()
    if not m:
        return _ENDPOINTS[name][2]
    is_claude = m.lower().startswith("claude")
    return m if (name == "anthropic") == is_claude else _ENDPOINTS[name][2]


# Claude since 4.7 refuses `temperature` (HTTP 400 « temperature is deprecated
# for this model », 2026-10-15), so none is sent to Anthropic. The 4.6+ / 5.x
# models think before they answer, and the thinking counts in max_tokens: on
# these short calls (a campaign line, a menu, a receipt) effort « low » keeps
# the answer whole. Older models (Haiku 4.5…) reject `effort`: nothing sent.
_EFFORT_MODELS = re.compile(r"^claude-(?:(?:opus|sonnet)-(?:4-[6-9]|5)|(?:fable|mythos)-|haiku-5)")


THINKING_ROOM = 1024        # on top of an answer's own length: those models think first, inside max_tokens


def anthropic_extras(model: str) -> dict:
    return {"output_config": {"effort": "low"}} if _EFFORT_MODELS.match((model or "").lower()) else {}


def _anthropic_text(data: dict) -> str:
    return "".join(b.get("text", "") for b in (data.get("content") or []) if b.get("type") == "text")


def _openai_text(data: dict) -> str:
    return (((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""


def _call(name: str, model: str, system: str, user: str, max_tokens: int,
          temperature: float, feature: Optional[str] = None, tenant_id: Any = None,
          cache_ttl: int = 0) -> tuple:
    """(text or None, error or None) — error "blocked" when the meter refused."""
    from features import ai_meter as AM
    url, key_env, _default = _ENDPOINTS[name]
    key = os.environ.get(key_env, "").strip()
    tid = AM._UNSET if tenant_id is None else tenant_id

    # Anthropic speaks its own dialect: x-api-key instead of a bearer token, a
    # mandatory version header, `system` hoisted out of the message list, and a
    # content-block array coming back. Same contract out (text or None), so
    # every caller is unaffected.
    if name == "anthropic":
        body = {
            "model": model, "max_tokens": max_tokens + (THINKING_ROOM if anthropic_extras(model) else 0),
            "messages": [{"role": "user", "content": user}],
            **anthropic_extras(model),
        }
        # Only send `system` when there is one — the API rejects an empty
        # string, and several callers pass "" when the prompt needs no framing.
        if (system or "").strip():
            body["system"] = system
        headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
        reader = _anthropic_text
    else:
        body = {
            "model": model, "temperature": temperature, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
        }
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        reader = _openai_text
    try:
        data, err = AM.call(name, model, url, headers, body, feature=feature, tenant_id=tid,
                            timeout=45 if name == "anthropic" else 30, cache_ttl=cache_ttl, out_text=reader)
        if err:
            if err != "blocked":
                logger.warning("LLM completion failed (%s): %s", name, err)
            return None, err
        # cut short (2026-12-10: « Votre fauteuil vous att » shown as a message): no answer
        if (name == "anthropic" and data.get("stop_reason") == "max_tokens") or (
                name != "anthropic" and (data.get("choices") or [{}])[0].get("finish_reason") == "length"):
            logger.warning("LLM %s / %s: answer cut at %s tokens", name, model, body["max_tokens"])
            return None, "cut"
        return (reader(data) or "").strip() or None, None
    except Exception as exc:  # noqa: BLE001
        logger.exception("LLM completion failed (%s): %s", name, exc)
        return None, str(exc)
