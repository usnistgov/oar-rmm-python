"""Shared cache of validated translations.

Paging, sorting and facet clicks resend the same sentence. Caching the
validated filter (never the raw model text) lets those requests skip the LLM
entirely. The cache lives in MongoDB so every worker sees it, entries expire
by TTL, and every read is re-validated, so a damaged or hand-edited entry can
only ever be rejected, never trusted.
"""
import hashlib
import logging
from datetime import timedelta, timezone
from typing import Optional, Tuple

from pydantic import ValidationError

from app.config import settings
from app.si import store
from app.si.models import NL2FilterRequest

logger = logging.getLogger(__name__)

KEY_LENGTH = 24


def normalize(text: str) -> str:
    """Case- and whitespace-insensitive form of a query."""
    return " ".join((text or "").lower().split())


def key_for(query: str, prompt_version: str) -> str:
    """Short deterministic id for (normalised query, prompt version)."""
    raw = "%s\x00%s" % (prompt_version, normalize(query))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:KEY_LENGTH]


def get(query: str, prompt_version: str) -> Optional[Tuple[NL2FilterRequest, str]]:
    """Return ``(filter, key)`` for a live cache entry, or ``None``. Never raises."""
    key = key_for(query, prompt_version)
    try:
        doc = store.col(store.CACHE).find_one({"_id": key})
    except Exception as exc:
        logger.error("SI translation cache read failed: %s", type(exc).__name__)
        return None
    if not doc:
        return None
    expires = doc.get("expireAt")
    if expires is not None:
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= store.utcnow():
            return None  # the TTL monitor can lag by up to a minute
    try:
        return NL2FilterRequest.model_validate(doc["filter"]), key
    except (ValidationError, KeyError, TypeError):
        return None


def put(query: str, prompt_version: str, flt: NL2FilterRequest) -> str:
    """Store a validated filter and return its key. Best effort: failures are logged."""
    key = key_for(query, prompt_version)
    try:
        store.ensure_indexes()
        now = store.utcnow()
        store.col(store.CACHE).replace_one(
            {"_id": key},
            {
                "_id": key,
                "prompt_version": prompt_version,
                "filter": flt.model_dump(mode="json"),
                "created_at": now,
                "expireAt": now + timedelta(seconds=int(settings.SI_TRANSLATION_CACHE_TTL_S)),
            },
            upsert=True,
        )
    except Exception as exc:
        logger.error("SI translation cache write failed: %s", type(exc).__name__)
    return key
