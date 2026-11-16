"""OpenAI-compatible chat-completions provider (plain HTTPS via ``requests``)."""
import time
from typing import Any, Dict

import requests

from app.si.providers.base import ProviderError, ProviderResult, scrub


class OpenAIProvider:
    """Calls ``{base_url}/chat/completions``. The API key is never logged or echoed."""

    name = "openai"

    def __init__(self, api_key: str, model: str = "gpt-4o-mini", base_url: str = "https://api.openai.com/v1"):
        self._api_key = api_key
        self.model = model
        # Newer OpenAI models take "max_completion_tokens"; older compatible servers only know
        # "max_tokens". The first rejection flips this, and it is remembered for the process.
        self._token_param = "max_completion_tokens"
        self._token_swapped = False
        self._omit: set = set()
        base = base_url.rstrip("/")
        suffix = "/chat/completions"
        if base.endswith(suffix):
            base = base[: -len(suffix)]  # tolerate the full endpoint being configured
        self._url = base + suffix

    def _payload(self, query: str, context: Dict[str, Any]) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": self.model,
            self._token_param: int(context.get("max_output_tokens", 400)),
            "messages": [
                {"role": "system", "content": context["system_prompt"]},
                {"role": "user", "content": query},
            ],
        }
        if "temperature" not in self._omit:
            payload["temperature"] = 0
        if "response_format" not in self._omit:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def _adapt_to_rejection(self, resp) -> bool:
        """Adjust one parameter the server said it does not accept; True if a retry is worth it."""
        try:
            error = (resp.json() or {}).get("error") or {}
        except (ValueError, AttributeError):
            return False
        param = error.get("param")
        if param in ("max_tokens", "max_completion_tokens") and param == self._token_param:
            if self._token_swapped:
                return False  # both names were refused; report the error
            self._token_param = "max_tokens" if param == "max_completion_tokens" else "max_completion_tokens"
            self._token_swapped = True
            return True
        if param in ("temperature", "response_format") and param not in self._omit:
            self._omit.add(param)
            return True
        return False

    @staticmethod
    def _body(resp) -> str:
        try:
            return resp.text or ""
        except Exception:
            return ""

    def translate(self, query: str, context: Dict[str, Any]) -> ProviderResult:
        if not self._api_key:
            raise ProviderError("no API key configured")
        started = time.monotonic()
        timeout = float(context.get("timeout_s", 8.0))
        resp = None
        # A 400 that names an unsupported parameter is answered before the model runs, so
        # adjusting that one parameter and trying again costs nothing and is remembered.
        for _ in range(4):
            payload = self._payload(query, context)
            remaining = max(0.5, timeout - (time.monotonic() - started))
            try:
                resp = requests.post(
                    self._url,
                    json=payload,
                    headers={"Authorization": "Bearer " + self._api_key},
                    timeout=(min(3.0, remaining), remaining),
                )
            except OSError as exc:  # includes requests exceptions and TLS/CA file problems
                raise ProviderError(
                    "request failed: %s" % type(exc).__name__,
                    detail=scrub("%s: %s" % (type(exc).__name__, exc), [self._api_key]),
                )
            if resp.status_code == 400 and self._adapt_to_rejection(resp):
                continue
            break
        if resp.status_code != 200:
            raise ProviderError(
                "provider returned HTTP %d" % resp.status_code,
                status=resp.status_code,
                detail=scrub(self._body(resp), [self._api_key]),
            )
        try:
            body = resp.json()
            text = body["choices"][0]["message"]["content"] or ""
            usage = body.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError):
            raise ProviderError(
                "unexpected provider response shape",
                status=resp.status_code,
                detail=scrub(self._body(resp), [self._api_key]),
            )
        return ProviderResult(
            text=text,
            tokens_in=int(usage.get("prompt_tokens", 0)),
            tokens_out=int(usage.get("completion_tokens", 0)),
            latency_ms=int((time.monotonic() - started) * 1000),
            provider=self.name,
            model=self.model,
        )
