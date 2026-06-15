#!/usr/bin/env python3
"""llm_client.py - a tiny, dependency-free, provider-agnostic LLM client.

Supports two backends, selected by ``--provider`` / ``LLM_PROVIDER`` (default
``auto``, which picks whichever API key is present):

  * ``anthropic``  - Anthropic Messages API     (env: ANTHROPIC_API_KEY)
  * ``openai``     - any OpenAI-compatible API   (env: OPENAI_API_KEY,
                     optional OPENAI_BASE_URL for Azure / vLLM / OpenRouter / ...)

Stdlib only (urllib), so it drops into the same zero-dependency tooling as the
F2P validator. Used by gen_candidates.py for both refactor generation and the
equivalence judge.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Optional

DEFAULT_MODELS = {
    # Sensible defaults; override with --model / LLM_MODEL for your account.
    "anthropic": "claude-3-7-sonnet-latest",
    "openai": "gpt-4o",
}


@dataclass
class LLMConfig:
    provider: str = "auto"
    model: Optional[str] = None
    base_url: Optional[str] = None
    max_tokens: int = 8192
    timeout: int = 180


class LLMError(RuntimeError):
    pass


def resolve_provider(provider: str) -> str:
    if provider and provider != "auto":
        return provider
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    raise LLMError(
        "No LLM provider configured. Set ANTHROPIC_API_KEY or OPENAI_API_KEY "
        "(or pass --provider explicitly)."
    )


def _post_json(url: str, headers: dict, payload: dict, timeout: int) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        raise LLMError(f"HTTP {e.code} from {url}: {body}") from e
    except urllib.error.URLError as e:
        raise LLMError(f"network error calling {url}: {e}") from e


def complete(prompt: str, cfg: LLMConfig, temperature: float = 0.7,
             system: Optional[str] = None) -> str:
    """Send a single user prompt, return the model's text response."""
    provider = resolve_provider(cfg.provider)
    model = cfg.model or os.environ.get("LLM_MODEL") or DEFAULT_MODELS[provider]

    if provider == "anthropic":
        key = os.environ["ANTHROPIC_API_KEY"]
        url = (cfg.base_url or os.environ.get("ANTHROPIC_BASE_URL")
               or "https://api.anthropic.com") + "/v1/messages"
        headers = {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": cfg.max_tokens,
            "temperature": temperature,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            payload["system"] = system
        resp = _post_json(url, headers, payload, cfg.timeout)
        parts = resp.get("content", [])
        return "".join(p.get("text", "") for p in parts if p.get("type") == "text")

    if provider == "openai":
        key = os.environ["OPENAI_API_KEY"]
        base = (cfg.base_url or os.environ.get("OPENAI_BASE_URL")
                or "https://api.openai.com/v1")
        url = base.rstrip("/") + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {key}",
            "content-type": "application/json",
        }
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload = {
            "model": model,
            "temperature": temperature,
            "messages": messages,
        }
        resp = _post_json(url, headers, payload, cfg.timeout)
        return resp["choices"][0]["message"]["content"]

    raise LLMError(f"unknown provider: {provider!r}")


def extract_json(text: str) -> dict:
    """Best-effort: pull the first top-level JSON object out of an LLM reply."""
    text = text.strip()
    if text.startswith("```"):
        # Strip a ```json ... ``` fence.
        text = text.split("```", 2)[1]
        if text.lstrip().lower().startswith("json"):
            text = text.lstrip()[4:]
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise LLMError(f"no JSON object found in model reply:\n{text[:500]}")
    return json.loads(text[start:end + 1])
