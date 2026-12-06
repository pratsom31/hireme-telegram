"""One function to call any LLM.

    from core import llm
    text = llm.complete("Summarise this job", system="You are concise")
    data = llm.complete_json("Score this job ... reply in JSON")

Provider is picked with LLM_PROVIDER (default: groq). Each provider reads
its own API key env var; LLM_MODEL overrides the default model.

    provider     key env var          default model
    groq         GROQ_API_KEY         openai/gpt-oss-120b
    openai       OPENAI_API_KEY       gpt-4o-mini
    anthropic    ANTHROPIC_API_KEY    claude-3-5-haiku-latest
    gemini       GEMINI_API_KEY       gemini-2.0-flash
    openrouter   OPENROUTER_API_KEY   meta-llama/llama-3.3-70b-instruct
    ollama       (none, local)        llama3.1

All but Anthropic speak the OpenAI chat-completions format.
"""
from __future__ import annotations

import json
import re
import sys
import time
from typing import Optional

import requests

from .config import env, redact

PROVIDERS = {
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "openai/gpt-oss-120b"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-4o-mini"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai",
               "GEMINI_API_KEY", "gemini-2.0-flash"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY",
                   "meta-llama/llama-3.3-70b-instruct"),
    "ollama": ("http://localhost:11434/v1", None, "llama3.1"),
    "anthropic": ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY", "claude-3-5-haiku-latest"),
}


class LLMError(RuntimeError):
    pass


class ModelUnavailableError(LLMError):
    """The provider says the model/key can't be used (HTTP 404, 401, 403).

    Retrying other jobs with the same model would fail the same way, so callers
    stop and alert once instead of repeating the error."""


class RateLimitError(LLMError):
    """The provider keeps answering HTTP 429 (or asks to wait longer than MAX_WAIT).
    Callers should stop sending more requests this run instead of burning minutes."""

    def __init__(self, msg, retry_after=None):
        super().__init__(msg)
        self.retry_after = retry_after


MAX_WAIT = 60      # seconds: a Retry-After above this means "stop now", not "wait"


class JSONValidationError(LLMError):
    """The provider rejected the reply as invalid JSON (Groq: HTTP 400
    "Failed to validate JSON"). `failed_len` is the length of the discarded
    reply when the provider returns it, to tell truncation from a format slip."""

    def __init__(self, msg, failed_len=None):
        super().__init__(msg)
        self.failed_len = failed_len


# ------------------------------------------------------------------ token usage (counts only, never text)
# One row per (purpose, model): successful calls, the tokens the provider says it counted, and failed attempts.
# purpose is a short fixed word the caller passes ("quick", "score", "pack", "setup"); "" if it did not say.
_USAGE: dict = {}


def usage_reset() -> None:
    _USAGE.clear()


def _bump(purpose: str, model: str, calls: int = 0, tin: int = 0, tout: int = 0, failed: int = 0, unreported: int = 0) -> None:
    row = _USAGE.setdefault((str(purpose or "")[:12], str(model or "")[:60]), [0, 0, 0, 0, 0])
    for i, v in enumerate((calls, tin, tout, failed, unreported)):
        row[i] += v


def _tokens(data: dict) -> tuple:
    """(in, out) from a reply: OpenAI-style prompt/completion tokens, Anthropic-style input/output; (None, None) if absent."""
    u = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(u, dict):
        return None, None
    a, b = u.get("prompt_tokens", u.get("input_tokens")), u.get("completion_tokens", u.get("output_tokens"))
    return (int(a), int(b)) if isinstance(a, (int, float)) and isinstance(b, (int, float)) else (None, None)


def usage_rows() -> list:
    """[{purpose, model, calls, in, out, failed, unreported}] sorted, ints and short words only."""
    return [{"purpose": k[0], "model": k[1], "calls": v[0], "in": v[1], "out": v[2], "failed": v[3], "unreported": v[4]}
            for k, v in sorted(_USAGE.items())]


def provider() -> str:
    name = (env("LLM_PROVIDER", "groq") or "groq").lower()
    if name not in PROVIDERS:
        raise LLMError("LLM_PROVIDER=%s is not one of %s" % (name, ", ".join(PROVIDERS)))
    return name


def available() -> bool:
    """True when the selected provider has what it needs to run."""
    try:
        _, key_env, _ = PROVIDERS[provider()]
    except LLMError:
        return False
    return key_env is None or bool(env(key_env))


def describe() -> str:
    name = provider()
    return "%s/%s" % (name, env("LLM_MODEL", PROVIDERS[name][2]))


def complete(prompt: str, system: str = "", json_mode: bool = False,
             temperature: float = 0.2, max_tokens: int = 2000, retries: int = 3,
             model_override: str = "", purpose: str = "") -> str:
    name = provider()
    base, key_env, default_model = PROVIDERS[name]
    base = env("LLM_BASE_URL", base)
    model = model_override or env("LLM_MODEL", default_model)
    key = env(key_env) if key_env else None
    if key_env and not key:
        raise LLMError("%s is not set (needed for LLM_PROVIDER=%s)" % (key_env, name))

    if name == "anthropic":
        url = base + "/messages"
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}
        body = {"model": model, "max_tokens": max_tokens, "temperature": temperature,
                "messages": [{"role": "user", "content": prompt}]}
        if system:
            body["system"] = system
    else:
        url = base + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        msgs = ([{"role": "system", "content": system}] if system else []) + \
               [{"role": "user", "content": prompt}]
        body = {"model": model, "messages": msgs, "temperature": temperature,
                "max_tokens": max_tokens}
        if json_mode:
            body["response_format"] = {"type": "json_object"}

    last = None
    limited = False                     # the last failed attempt was a 429
    for attempt in range(retries):
        final = attempt == retries - 1  # never sleep after the last attempt
        try:
            r = requests.post(url, headers=headers, json=body, timeout=90)
        except requests.RequestException as e:
            last, limited = redact(e), False
            _bump(purpose, model, failed=1)
            if not final:
                time.sleep(2 ** attempt * 2)
            continue
        if r.status_code in (429, 500, 502, 503, 529):
            last, limited = "HTTP %s" % r.status_code, r.status_code == 429
            _bump(purpose, model, failed=1)
            try:
                wait = float(r.headers.get("retry-after") or 2 ** attempt * 5)
            except (TypeError, ValueError):
                wait = 2 ** attempt * 5
            if limited and wait > MAX_WAIT:
                raise RateLimitError("%s HTTP 429: asked to wait %ds (over %ds), stopping"
                                     % (name, wait, MAX_WAIT), wait)
            if not final:
                time.sleep(min(wait, MAX_WAIT))
            continue
        if r.status_code >= 400:
            msg = "%s HTTP %s: %s" % (name, r.status_code, redact(r.text[:300]))
            _bump(purpose, model, failed=1)
            if r.status_code in (401, 403, 404):
                raise ModelUnavailableError(msg)
            low = r.text.lower()
            if r.status_code == 400 and "validate json" not in low and "generate json" not in low and (
                    "decommissioned" in low or "model_not_found" in low or
                    ("model" in low and ("does not exist" in low or "no longer supported" in low))):
                raise ModelUnavailableError(msg)
            if r.status_code == 400 and ("validate json" in low or "generate json" in low):
                failed = None
                try:
                    failed = len(str((r.json().get("error") or {}).get("failed_generation") or ""))
                except ValueError:
                    pass
                raise JSONValidationError(msg, failed)
            raise LLMError(msg)
        data = r.json()
        tin, tout = _tokens(data)
        _bump(purpose, model, calls=1, tin=tin or 0, tout=tout or 0, unreported=0 if tin is not None else 1)
        if name == "anthropic":
            return "".join(b.get("text", "") for b in data.get("content", []))
        return data["choices"][0]["message"]["content"] or ""
    if limited:
        raise RateLimitError("%s failed after %d tries (%s)" % (name, retries, last))
    raise LLMError("%s failed after %d tries (%s)" % (name, retries, last))


def parse_json(text: str) -> dict:
    """Pull the first JSON object out of a model reply (tolerates ```json fences)."""
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        if start < 0:
            raise LLMError("model reply contained no JSON object")
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
        return obj


def complete_json(prompt: str, system: str = "", **kw) -> dict:
    sys_prompt = (system + "\n\n" if system else "") + \
        "Reply with ONE valid JSON object and nothing else."
    try:
        return parse_json(complete(prompt, system=sys_prompt, json_mode=True, **kw))
    except (JSONValidationError, json.JSONDecodeError, LLMError) as e:
        bad_json = isinstance(e, (JSONValidationError, json.JSONDecodeError)) or \
            "no JSON object" in str(e)
        if isinstance(e, ModelUnavailableError) or not bad_json:
            raise
        # Retry once without json_mode (parse_json copes with fences/prose) and with
        # more room: reasoning models spend max_tokens on thinking, which can cut the JSON off.
        kw = dict(kw)
        first = kw.get("max_tokens", 2000)
        kw["max_tokens"] = first * 2
        print("llm: bad JSON reply (%s; discarded reply length=%s chars); retrying once "
              "without json_mode, max_tokens %d -> %d"
              % (type(e).__name__, getattr(e, "failed_len", "n/a"), first, kw["max_tokens"]),
              file=sys.stderr)
        return parse_json(complete(prompt, system=sys_prompt, json_mode=False, **kw))
