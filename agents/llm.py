"""One small client for several AI providers. Returns parsed JSON or None.

provider: anthropic | openai | ollama | lemonade | none
Keys come from .env: ANTHROPIC_API_KEY / OPENAI_API_KEY
If the provider is 'none' or a call fails, agents fall back to their rule-based logic.
"""
from __future__ import annotations

import json
import logging
import os
import re

import requests

log = logging.getLogger("llm")

DEFAULTS = {
    "anthropic": ("claude-sonnet-5-5", "https://api.anthropic.com/v1"),
    "openai": ("gpt-5-mini", "https://api.openai.com/v1"),
    "ollama": ("llama3.1", "http://localhost:11434/v1"),
    "lemonade": ("Qwen3-8B-GGUF", "http://localhost:8000/api/v1"),
}
# Current Claude and GPT-5 models think before answering, and that counts against the token limit.
THINKING_ROOM = 8000


class LLM:
    def __init__(self, cfg: dict):
        c = cfg.get("llm", {})
        self.provider = (c.get("provider") or "none").lower()
        dm, du = DEFAULTS.get(self.provider, ("", ""))
        self.model = c.get("model") or dm
        self.base = (c.get("base_url") or du).rstrip("/")
        self.temp = float(c.get("temperature", 0.2))
        self.enabled = self.provider != "none"

    def _call(self, system, user, max_tokens) -> str:
        return (self._anthropic if self.provider == "anthropic" else self._openai_compat)(system, user, max_tokens)

    def ask_text(self, system: str, user: str, max_tokens: int = 4000) -> str | None:
        if not self.enabled:
            return None
        try:
            return re.sub(r"<think>.*?</think>", "", self._call(system, user, max_tokens), flags=re.S).strip()
        except Exception as e:
            log.warning("LLM call failed (%s): %s", self.provider, e)
            return None

    def ask_json(self, system: str, user: str, max_tokens: int = 800) -> dict | None:
        if not self.enabled:
            return None
        system += "\nRespond with ONE valid JSON object only. No markdown, no extra text."
        try:
            return _parse_json(self._call(system, user, max_tokens))
        except Exception as e:
            log.warning("LLM call failed (%s): %s -> using rule-based fallback", self.provider, e)
            return None

    def _anthropic(self, system, user, max_tokens):
        r = requests.post(f"{self.base}/messages", timeout=90, headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
            "content-type": "application/json"},
            # no temperature: current Claude models reject it with a 400
            json={"model": self.model, "max_tokens": max_tokens + THINKING_ROOM,
                  "system": system, "messages": [{"role": "user", "content": user}]})
        r.raise_for_status()
        reply = r.json()
        text = "".join(b.get("text", "") for b in reply["content"])
        if not text:
            raise RuntimeError(f"no answer text (stop_reason: {reply.get('stop_reason')})")
        return text

    def _openai_compat(self, system, user, max_tokens):
        key = os.environ.get("OPENAI_API_KEY", "local") if self.provider == "openai" else "local"
        # OpenAI's GPT-5 models reject max_tokens and a custom temperature; local servers expect both
        limits = {"max_completion_tokens": max_tokens + THINKING_ROOM} if self.provider == "openai" \
            else {"temperature": self.temp, "max_tokens": max_tokens}
        r = requests.post(f"{self.base}/chat/completions", timeout=180,
                          headers={"Authorization": f"Bearer {key}"},
                          json={"model": self.model, **limits,
                                "messages": [{"role": "system", "content": system},
                                             {"role": "user", "content": user}]})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]


def _parse_json(text: str) -> dict | None:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    m = re.search(r"\{.*\}", text, flags=re.S)
    if not m:
        return None

    def refuse(name):       # Python accepts NaN and Infinity, JSON does not
        raise ValueError(f"{name} is not a valid number")
    return json.loads(m.group(0), parse_constant=refuse)
