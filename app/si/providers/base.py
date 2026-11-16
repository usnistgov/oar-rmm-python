"""LLM provider abstraction.

Nothing outside this package imports an LLM SDK. A provider turns a user query
plus context into raw model text and token usage; it never sees the database.
"""
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Optional, Protocol, runtime_checkable


@dataclass
class ProviderResult:
    """Raw model output plus usage/latency accounting."""

    text: str
    tokens_in: int
    tokens_out: int
    latency_ms: int
    provider: str
    model: str


DETAIL_MAX = 600

_SECRET_PATTERNS = (
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [redacted]"),
    (re.compile(r"\bABSK[A-Za-z0-9+/=_-]{10,}"), "[redacted]"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[redacted]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[redacted]"),
    (re.compile(r"(?i)(api[_-]?key|token|secret|authorization|password)([\"'\s:=]+)[^\s\",}]{8,}"), r"\1\2[redacted]"),
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def scrub(text: Optional[str], secrets: Iterable[str] = (), limit: int = DETAIL_MAX) -> str:
    """Make provider error text safe to store and show to admins.

    Removes the configured secrets and common credential shapes, collapses
    control characters and truncates. Never used for anything sent to clients.
    """
    out = text if isinstance(text, str) else str(text or "")
    for secret in secrets:
        if secret and len(secret) >= 6:
            out = out.replace(secret, "[redacted]")
    for pattern, replacement in _SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    out = _CONTROL.sub(" ", out).strip()
    return out[:limit]


class ProviderError(Exception):
    """Provider-side failure.

    ``str(exc)`` is a short, safe summary. ``status`` is the HTTP status when
    there was one and ``detail`` is the scrubbed provider message (for admins
    only; it is never returned to API clients).
    """

    def __init__(self, message: str, status: Optional[int] = None, detail: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.detail = detail

    def describe(self) -> str:
        """One line combining the summary and the scrubbed detail."""
        return "%s: %s" % (self, self.detail) if self.detail else str(self)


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
