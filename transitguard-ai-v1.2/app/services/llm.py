"""One place for every call to an AI model: Claude (Anthropic), OpenAI or Gemini.

* `active_provider()` picks the provider (AI_PROVIDER=auto → first configured of anthropic, openai, gemini).
* `complete()` sends a system prompt + conversation, returns text with token counts and cost.
* Every call (success or failure) is written to the `ai_usage` table so administrators can see the real cost.
* Callers must handle `LLMError` and fall back to rule-based / approved-procedure text — nothing safety-critical
  ever waits on a model.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass

import httpx

from ..config import get_settings

log = logging.getLogger("transitguard.llm")
settings = get_settings()

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
OPENAI_URL = "https://api.openai.com/v1"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models"


class LLMError(Exception):
    pass


@dataclass
class LLMResult:
    text: str
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    @property
    def cost_gbp(self) -> float:
        return self.cost_usd * settings.usd_to_gbp


def active_provider() -> str:
    p = settings.ai_provider.lower()
    keys = {"anthropic": settings.anthropic_api_key, "openai": settings.openai_api_key, "gemini": settings.gemini_api_key}
    if p in keys:
        return p if keys[p] else "rules"
    if p == "auto":
        for name in ("anthropic", "openai", "gemini"):
            if keys[name]:
                return name
    return "rules"


def model_for(provider: str) -> str:
    return {"anthropic": settings.anthropic_model, "openai": settings.openai_model, "gemini": settings.gemini_model}.get(provider, "rules")


def price(provider: str) -> tuple[float, float]:
    return {"anthropic": (settings.price_anthropic_input, settings.price_anthropic_output),
            "openai": (settings.price_openai_input, settings.price_openai_output),
            "gemini": (settings.price_gemini_input, settings.price_gemini_output)}.get(provider, (0.0, 0.0))


def cost(provider: str, input_tokens: int, output_tokens: int) -> float:
    pin, pout = price(provider)
    return (input_tokens * pin + output_tokens * pout) / 1_000_000


def record_usage(purpose: str, provider: str, model: str, input_tokens: int = 0, output_tokens: int = 0,
                 cost_usd: float = 0.0, ok: bool = True, user_id: int | None = None) -> None:
    from ..database import SessionLocal
    from ..models import AIUsage
    db = SessionLocal()
    try:
        db.add(AIUsage(user_id=user_id, purpose=purpose, provider=provider, model=model, input_tokens=input_tokens,
                       output_tokens=output_tokens, cost_usd=cost_usd, ok=ok))
        db.commit()
    except Exception as exc:  # usage logging must never break a request
        log.warning("could not record AI usage: %s", exc)
        db.rollback()
    finally:
        db.close()


# ------------------------------------------------------------------ providers
def _anthropic(system: str, messages: list[dict], images, max_tokens: int, json_mode: bool) -> LLMResult:
    msgs = [{"role": m["role"], "content": m["content"]} for m in messages]
    if images:
        last = msgs[-1]
        blocks = [{"type": "image", "source": {"type": "base64", "media_type": mime, "data": base64.b64encode(data).decode()}}
                  for data, mime in images[:3]]
        last["content"] = blocks + [{"type": "text", "text": last["content"]}]
    r = httpx.post(ANTHROPIC_URL, timeout=settings.ai_timeout_seconds,
                   headers={"x-api-key": settings.anthropic_api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                   json={"model": settings.anthropic_model, "max_tokens": max_tokens, "system": system, "messages": msgs})
    r.raise_for_status()
    j = r.json()
    text = "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text").strip()
    u = j.get("usage", {})
    return LLMResult(text, "anthropic", settings.anthropic_model, u.get("input_tokens", 0), u.get("output_tokens", 0))


def _openai(system: str, messages: list[dict], images, max_tokens: int, json_mode: bool) -> LLMResult:
    """OpenAI Responses API (recommended by OpenAI for new projects)."""
    inp: list[dict] = [{"role": m["role"], "content": m["content"]} for m in messages]
    if images:
        last = inp[-1]
        last["content"] = [{"type": "input_text", "text": last["content"]}] + [
            {"type": "input_image", "image_url": f"data:{mime};base64,{base64.b64encode(data).decode()}"} for data, mime in images[:3]]
    body: dict = {"model": settings.openai_model, "instructions": system, "input": inp, "max_output_tokens": max_tokens}
    if settings.openai_reasoning_effort:
        body["reasoning"] = {"effort": settings.openai_reasoning_effort}
    if json_mode:
        body["text"] = {"format": {"type": "json_object"}}
    r = httpx.post(f"{OPENAI_URL}/responses", timeout=settings.ai_timeout_seconds,
                   headers={"Authorization": f"Bearer {settings.openai_api_key}"}, json=body)
    r.raise_for_status()
    j = r.json()
    parts = []
    for item in j.get("output", []):
        if item.get("type") == "message":
            parts += [c.get("text", "") for c in item.get("content", []) if c.get("type") == "output_text"]
    u = j.get("usage", {})
    return LLMResult("".join(parts).strip(), "openai", settings.openai_model, u.get("input_tokens", 0), u.get("output_tokens", 0))


def _gemini(system: str, messages: list[dict], images, max_tokens: int, json_mode: bool) -> LLMResult:
    contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]} for m in messages]
    for data, mime in (images or [])[:3]:
        contents[-1]["parts"].append({"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}})
    cfg: dict = {"temperature": 0.2, "maxOutputTokens": max_tokens}
    if json_mode:
        cfg["responseMimeType"] = "application/json"
    r = httpx.post(f"{GEMINI_URL}/{settings.gemini_model}:generateContent", params={"key": settings.gemini_api_key},
                   timeout=settings.ai_timeout_seconds,
                   json={"system_instruction": {"parts": [{"text": system}]}, "contents": contents, "generationConfig": cfg})
    r.raise_for_status()
    j = r.json()
    text = "".join(p.get("text", "") for p in j["candidates"][0]["content"].get("parts", [])).strip()
    u = j.get("usageMetadata", {})
    return LLMResult(text, "gemini", settings.gemini_model, u.get("promptTokenCount", 0), u.get("candidatesTokenCount", 0))


PROVIDERS = {"anthropic": _anthropic, "openai": _openai, "gemini": _gemini}


def complete(system: str, messages: list[dict], *, purpose: str, user_id: int | None = None, images=None,
             max_tokens: int = 600, json_mode: bool = False, provider: str | None = None) -> LLMResult:
    provider = provider or active_provider()
    if provider not in PROVIDERS:
        raise LLMError("No AI provider configured")
    # Haiku 5.5 bills 5x more once a prompt passes 100k tokens — never send anything close to that.
    approx_tokens = (len(system) + sum(len(str(m["content"])) for m in messages)) // 3
    if approx_tokens > 60_000:
        raise LLMError(f"prompt too large (~{approx_tokens} tokens); refusing to send")
    try:
        res = PROVIDERS[provider](system, messages, images, max_tokens, json_mode)
    except Exception as exc:
        record_usage(purpose, provider, model_for(provider), ok=False, user_id=user_id)
        raise LLMError(f"{provider} call failed: {type(exc).__name__}: {exc}"[:300]) from exc
    if not res.text:
        record_usage(purpose, provider, res.model, res.input_tokens, res.output_tokens, ok=False, user_id=user_id)
        raise LLMError(f"{provider} returned an empty answer")
    res.cost_usd = cost(provider, res.input_tokens, res.output_tokens)
    record_usage(purpose, provider, res.model, res.input_tokens, res.output_tokens, res.cost_usd, True, user_id)
    return res


def parse_json(text: str) -> dict:
    """Models sometimes wrap JSON in code fences or add prose — extract the first JSON object."""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            raise
        return json.loads(m.group(0))


def transcribe(data: bytes, mime: str, filename: str = "audio.webm") -> tuple[str, str]:
    """Server-side speech-to-text: OpenAI gpt-transcribe, or Gemini. (Claude does not take audio input.)"""
    if settings.openai_api_key:
        r = httpx.post(f"{OPENAI_URL}/audio/transcriptions", timeout=60, headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                       data={"model": settings.openai_transcribe_model, "language": "en"}, files={"file": (filename, data, mime)})
        r.raise_for_status()
        record_usage("transcribe", "openai", settings.openai_transcribe_model)
        return r.json().get("text", "").strip(), "openai"
    if settings.gemini_api_key:
        res = _gemini("Transcribe this English speech verbatim. Return only the transcript.",
                      [{"role": "user", "content": "Transcribe."}], [(data, mime.split(";")[0])], 1000, False)
        record_usage("transcribe", "gemini", res.model, res.input_tokens, res.output_tokens, cost("gemini", res.input_tokens, res.output_tokens))
        return res.text, "gemini"
    raise LLMError("No speech-to-text provider configured (needs an OpenAI or Gemini key).")
