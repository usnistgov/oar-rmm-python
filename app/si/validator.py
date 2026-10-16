"""Turn raw LLM text into a validated :class:`NL2FilterRequest` (or errors)."""
import json
import re
from dataclasses import dataclass, field
from typing import List, Optional

from pydantic import ValidationError

from app.si.models import NL2FilterRequest

MAX_RAW_CHARS = 8000
_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)
MAX_ERRORS = 10
MAX_ERROR_LEN = 200


@dataclass
class ValidationOutcome:
    """Result of validating raw model output."""

    ok: bool
    model: Optional[NL2FilterRequest] = None
    errors: List[str] = field(default_factory=list)
    kind: Optional[str] = None  # "invalid_json" | "schema"


def _fail(kind: str, errors: List[str]) -> ValidationOutcome:
    return ValidationOutcome(ok=False, errors=[e[:MAX_ERROR_LEN] for e in errors[:MAX_ERRORS]], kind=kind)


def validate_llm_output(text: str) -> ValidationOutcome:
    """Parse ``text`` as JSON and validate it against the filter schema.

    Never raises; every failure becomes a :class:`ValidationOutcome` with
    ``ok=False`` so the caller can fall back to full-text search.
    """
    if not isinstance(text, str) or not text.strip():
        return _fail("invalid_json", ["empty output"])
    if len(text) > MAX_RAW_CHARS:
        return _fail("invalid_json", ["output too large"])
    body = text.strip()
    fenced = _FENCE_RE.match(body)
    if fenced:
        body = fenced.group(1)
    try:
        data = json.loads(body)
    except ValueError:
        return _fail("invalid_json", ["output is not valid JSON"])
    if not isinstance(data, dict):
        return _fail("invalid_json", ["output must be a JSON object"])
    try:
        model = NL2FilterRequest.model_validate(data)
    except ValidationError as exc:
        errors = [
            "%s: %s" % (".".join(str(p) for p in e["loc"]) or "root", e["msg"])
            for e in exc.errors()
        ]
        return _fail("schema", errors)
    return ValidationOutcome(ok=True, model=model)
