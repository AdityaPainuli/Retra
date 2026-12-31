"""
Which model runs which job, and the client for OpenAI-compatible endpoints.

A job ("summary", "commitments", "wiki") runs on the provider named for it
under [ai.tasks], else on [ai].provider:

  claude   Anthropic's API (summary, wiki) or headless Claude Code (commitments)
  ollama   a local Ollama model (summary only)
  openai   any server that speaks /v1/chat/completions: vLLM, LM Studio,
           a self-hosted Qwen. Set openai_base_url and openai_model, and put
           the key in the env var named by openai_api_key_env (.env works).
"""

import json
import os
import ssl
import urllib.request
from typing import Optional

try:
    import certifi
    _ssl_context = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    _ssl_context = None

from config.settings import get_settings
from export.claude_retry import call_with_retries


class Truncated(Exception):
    """The reply hit max_tokens, so it is cut off and must not be saved."""


def provider_for(task: str) -> str:
    ai = get_settings().ai
    return (ai.tasks or {}).get(task) or ai.provider


def openai_chat(prompt: str, *, max_tokens: int, json_schema: Optional[dict] = None,
                timeout: int = 300, label: str = "Model call") -> str:
    """One chat completion from the configured OpenAI-compatible endpoint.
    With `json_schema`, the reply is JSON of that shape. Raises on an API
    error, an empty reply, or one cut off by max_tokens (thinking models
    spend the same budget on their reasoning, so leave room for it)."""
    ai = get_settings().ai
    if not ai.openai_base_url or not ai.openai_model:
        raise RuntimeError("set openai_base_url and openai_model under [ai]")
    payload = {
        "model": ai.openai_model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if json_schema:
        payload["response_format"] = {"type": "json_schema",
                                      "json_schema": {"name": "reply", "schema": json_schema}}
    headers = {"Content-Type": "application/json"}
    if key := os.environ.get(ai.openai_api_key_env or ""):
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(ai.openai_base_url.rstrip("/") + "/chat/completions",
                                 data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")

    def attempt() -> dict:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context) as resp:
            return json.loads(resp.read().decode())

    choice = (call_with_retries(attempt, label).get("choices") or [{}])[0]
    if choice.get("finish_reason") == "length":
        raise Truncated(f"{ai.openai_model}: reply cut off at max_tokens={max_tokens}")
    text = ((choice.get("message") or {}).get("content") or "").strip()
    if not text:
        raise RuntimeError(f"{ai.openai_model}: empty reply (finish_reason={choice.get('finish_reason')})")
    return text
