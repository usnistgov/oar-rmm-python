"""LLM provider abstraction.

Nothing outside this package imports an LLM SDK. A provider turns a user query
plus context into raw model text and token usage; it never sees the database.
"""
from dataclasses import dataclass
from typing import Any, Dict, Protocol, runtime_checkable


@dataclass
class ProviderResult:
    """Raw model output plus usage/latency accounting."""

    text: str
    tokens_in: int
    tokens_out: int
    latency_ms: int
    provider: str
    model: str


class ProviderError(Exception):
    """Provider-side failure. The message never contains secrets or raw payloads."""


@runtime_checkable
class LLMProvider(Protocol):
    """Contract every provider implements."""

    name: str
    model: str

    def translate(self, query: str, context: Dict[str, Any]) -> ProviderResult:
        """Return the model's JSON text for ``query``.

        ``context`` carries ``system_prompt`` (str), ``max_output_tokens`` (int)
        and ``timeout_s`` (float).
        """
        ...
