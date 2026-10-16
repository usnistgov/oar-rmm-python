"""OpenAI-compatible chat-completions provider (plain HTTPS via ``requests``)."""
import time
from typing import Any, Dict

import requests

from app.si.providers.base import ProviderError, ProviderResult


class OpenAIProvider:
    """Calls ``{base_url}/chat/completions``. The API key is never logged or echoed."""

    name = "openai"

    def __init__(self, api_key: str, model: str = "gpt-4o-mini", base_url: str = "https://api.openai.com/v1"):
        self._api_key = api_key
        self.model = model
        self._url = base_url.rstrip("/") + "/chat/completions"

    def translate(self, query: str, context: Dict[str, Any]) -> ProviderResult:
        if not self._api_key:
            raise ProviderError("no API key configured")
        started = time.monotonic()
        timeout = float(context.get("timeout_s", 8.0))
        payload = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": int(context.get("max_output_tokens", 400)),
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": context["system_prompt"]},
                {"role": "user", "content": query},
            ],
        }
        try:
            resp = requests.post(
                self._url,
                json=payload,
                headers={"Authorization": "Bearer " + self._api_key},
                timeout=(min(3.0, timeout), timeout),
            )
        except requests.RequestException as exc:
            raise ProviderError("request failed: %s" % type(exc).__name__)
        if resp.status_code != 200:
            raise ProviderError("provider returned HTTP %d" % resp.status_code)
        try:
            body = resp.json()
            text = body["choices"][0]["message"]["content"] or ""
            usage = body.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError):
            raise ProviderError("unexpected provider response shape")
        return ProviderResult(
            text=text,
            tokens_in=int(usage.get("prompt_tokens", 0)),
            tokens_out=int(usage.get("completion_tokens", 0)),
            latency_ms=int((time.monotonic() - started) * 1000),
            provider=self.name,
            model=self.model,
        )
