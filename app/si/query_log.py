"""Per-request audit document (``si_query_log``) and structured JSON app logs.

Privacy: the client IP is only ever stored as a salted hash, free text is
truncated and redacted of obvious emails/phone numbers, and no secret (API
key, salt, admin key) is ever passed to a logger from here.
"""
import json
import logging
import re
from typing import Any, Dict, List, Optional

from app.si import store

app_logger = logging.getLogger("app.si")

_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<![\d.])(?:\+?\d{1,3}[\s.\-]?)?(?:\(\d{3}\)|\d{3})[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)")

USER_AGENT_MAX = 200
RAW_OUTPUT_MAX = 2000
ERROR_MAX = 10
ERROR_DETAIL_MAX = 600

FIELDS = (
    "timestamp", "request_id", "client_ip_hash", "user_agent", "query_text",
    "prompt_version", "provider", "model", "tokens_in", "tokens_out", "est_cost_usd",
    "llm_latency_ms", "total_latency_ms", "raw_llm_output", "validation_ok",
    "validation_errors", "generated_filter", "result_count", "fallback",
    "error_class", "blocked_reason", "error_detail", "cache_hit", "refine", "facet_latency_ms",
    "relaxed", "suggestions",
)


def redact(text: Optional[str]) -> Optional[str]:
    """Replace obvious emails and phone numbers."""
    if text is None:
        return None
    return _PHONE.sub("[phone]", _EMAIL.sub("[email]", text))


def truncate(text: Optional[str], limit: int) -> Optional[str]:
    """Cut ``text`` to ``limit`` characters."""
    return None if text is None else text[:limit]


def redact_deep(value: Any) -> Any:
    """Apply :func:`redact` to every string inside nested dicts/lists."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_deep(v) for v in value]
    if isinstance(value, dict):
        return {k: redact_deep(v) for k, v in value.items()}
    return value


def build_doc(max_query_length: int, **fields: Any) -> Dict[str, Any]:
    """Assemble a log document: all spec fields present, text fields redacted and truncated."""
    unknown = set(fields) - set(FIELDS)
    if unknown:
        raise ValueError("unknown log fields: %s" % sorted(unknown))
    doc: Dict[str, Any] = {name: fields.get(name) for name in FIELDS}
    doc["timestamp"] = doc["timestamp"] or store.utcnow()
    doc["user_agent"] = truncate(doc["user_agent"], USER_AGENT_MAX)
    doc["query_text"] = truncate(redact(doc["query_text"]), max_query_length)
    doc["raw_llm_output"] = truncate(redact(doc["raw_llm_output"]), RAW_OUTPUT_MAX)
    doc["generated_filter"] = redact_deep(doc["generated_filter"])
    doc["error_detail"] = truncate(redact(doc["error_detail"]), ERROR_DETAIL_MAX)
    doc["cache_hit"] = bool(doc["cache_hit"])
    doc["refine"] = redact_deep(doc["refine"])
    doc["relaxed"] = redact_deep(doc["relaxed"])
    doc["suggestions"] = redact_deep(doc["suggestions"])
    errors: List[str] = doc["validation_errors"] or []
    doc["validation_errors"] = [redact(e)[:200] for e in errors[:ERROR_MAX]]
    for counter in ("tokens_in", "tokens_out", "result_count"):
        doc[counter] = doc[counter] if doc[counter] is not None else 0
    return doc


def write(doc: Dict[str, Any]) -> bool:
    """Insert the document. Best effort: logging must never break a search."""
    try:
        store.ensure_indexes()
        store.col(store.QUERY_LOG).insert_one(dict(doc))
        return True
    except Exception as exc:
        app_logger.error(
            json.dumps({"event": "si_query_log_write_failed", "request_id": doc.get("request_id"),
                        "error_class": type(exc).__name__})
        )
        return False


def log_event(event: str, request_id: Optional[str], level: int = logging.INFO, **fields: Any) -> None:
    """Emit one structured JSON log line correlated by ``request_id``."""
    payload = {"event": event, "request_id": request_id}
    payload.update({k: v for k, v in fields.items() if v is not None})
    app_logger.log(level, json.dumps(payload, default=str, sort_keys=True))
