"""Kill switch and runtime limits.

State lives in one MongoDB document (``si_control``, ``_id: "state"``) so every
worker/instance sees the same switch, cached in-process for a few seconds.

Effective enablement (:func:`is_enabled`), strictest rule wins:

1. ``SI_ENABLED`` env must be true (default false: opt-in per environment).
   ``SI_ENABLED=false`` is a hard override that beats the database.
2. ``IP_HASH_SALT`` must be set (raw/unsalted IP hashing is never done).
3. The DB flag must not be disabled. A missing document means "never
   switched off". If the document cannot be read, SI is treated as DISABLED
   (fail safe) and the failure is cached for one TTL.
"""
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pymongo import ReturnDocument

from app.config import settings
from app.si import store

logger = logging.getLogger(__name__)

STATE_ID = "state"


class Limits(BaseModel):
    """Runtime-tunable limits, with validated bounds (also used by PATCH /limits)."""

    model_config = ConfigDict(extra="forbid")

    rate_limit_per_min: int = Field(10, ge=1, le=600)
    refine_rate_limit_per_min: int = Field(60, ge=1, le=6000)
    global_rate_limit_per_min: int = Field(120, ge=1, le=100000)
    max_query_length: int = Field(300, ge=20, le=1000)
    daily_token_budget: int = Field(1_000_000, ge=1000, le=1_000_000_000)
    daily_cost_budget_usd: float = Field(5.0, ge=0.01, le=100000)
    monthly_token_budget: int = Field(20_000_000, ge=1000, le=10_000_000_000)
    monthly_cost_budget_usd: float = Field(100.0, ge=0.01, le=1_000_000)
    breaker_error_rate_pct: float = Field(50.0, ge=1, le=100)
    breaker_window_minutes: int = Field(5, ge=1, le=60)
    breaker_min_samples: int = Field(20, ge=1, le=10000)
    breaker_rate_anomaly_rpm: int = Field(600, ge=10, le=1_000_000)
    breaker_trip_on_budget: bool = True


class LimitsPatch(BaseModel):
    """Partial update; every field optional, same bounds as :class:`Limits`."""

    model_config = ConfigDict(extra="forbid")

    rate_limit_per_min: Optional[int] = Field(None, ge=1, le=600)
    refine_rate_limit_per_min: Optional[int] = Field(None, ge=1, le=6000)
    global_rate_limit_per_min: Optional[int] = Field(None, ge=1, le=100000)
    max_query_length: Optional[int] = Field(None, ge=20, le=1000)
    daily_token_budget: Optional[int] = Field(None, ge=1000, le=1_000_000_000)
    daily_cost_budget_usd: Optional[float] = Field(None, ge=0.01, le=100000)
    monthly_token_budget: Optional[int] = Field(None, ge=1000, le=10_000_000_000)
    monthly_cost_budget_usd: Optional[float] = Field(None, ge=0.01, le=1_000_000)
    breaker_error_rate_pct: Optional[float] = Field(None, ge=1, le=100)
    breaker_window_minutes: Optional[int] = Field(None, ge=1, le=60)
    breaker_min_samples: Optional[int] = Field(None, ge=1, le=10000)
    breaker_rate_anomaly_rpm: Optional[int] = Field(None, ge=10, le=1_000_000)
    breaker_trip_on_budget: Optional[bool] = None


def default_limits() -> Dict[str, Any]:
    """Limits derived from settings (used until an admin overrides them)."""
    s = settings
    return {
        "rate_limit_per_min": s.SI_RATE_LIMIT_PER_MIN,
        "refine_rate_limit_per_min": s.SI_REFINE_RATE_LIMIT_PER_MIN,
        "global_rate_limit_per_min": s.SI_GLOBAL_RATE_LIMIT_PER_MIN,
        "max_query_length": s.SI_MAX_QUERY_LENGTH,
        "daily_token_budget": s.SI_DAILY_TOKEN_BUDGET,
        "daily_cost_budget_usd": s.SI_DAILY_COST_BUDGET_USD,
        "monthly_token_budget": s.SI_MONTHLY_TOKEN_BUDGET,
        "monthly_cost_budget_usd": s.SI_MONTHLY_COST_BUDGET_USD,
        "breaker_error_rate_pct": s.SI_BREAKER_ERROR_RATE_PCT,
        "breaker_window_minutes": s.SI_BREAKER_WINDOW_MINUTES,
        "breaker_min_samples": s.SI_BREAKER_MIN_SAMPLES,
        "breaker_rate_anomaly_rpm": s.SI_BREAKER_RATE_ANOMALY_RPM,
        "breaker_trip_on_budget": s.SI_BREAKER_TRIP_ON_BUDGET,
    }


@dataclass
class ControlState:
    """Snapshot of the control document."""

    db_enabled: bool = True
    reason: Optional[str] = None
    changed_by: Optional[str] = None
    changed_at: Any = None
    tripped_by: Optional[str] = None
    overrides: Dict[str, Any] = field(default_factory=dict)
    unreadable: bool = False


_lock = threading.Lock()
_cache: Optional[ControlState] = None
_cache_expiry = 0.0


def invalidate() -> None:
    """Drop the in-process cache so the next read hits MongoDB."""
    global _cache, _cache_expiry
    with _lock:
        _cache, _cache_expiry = None, 0.0


def _from_doc(doc: Optional[Dict[str, Any]]) -> ControlState:
    if not doc:
        return ControlState()
    return ControlState(
        db_enabled=bool(doc.get("enabled", True)),
        reason=doc.get("reason"),
        changed_by=doc.get("changed_by"),
        changed_at=doc.get("changed_at"),
        tripped_by=doc.get("tripped_by"),
        overrides=dict(doc.get("limits") or {}),
    )


def get_state(force: bool = False) -> ControlState:
    """Return the (cached) control state; never raises."""
    global _cache, _cache_expiry
    now = time.monotonic()
    with _lock:
        if not force and _cache is not None and now < _cache_expiry:
            return _cache
    try:
        state = _from_doc(store.col(store.CONTROL).find_one({"_id": STATE_ID}))
    except Exception as exc:
        logger.error("SI control state unreadable, treating SI as disabled: %s", type(exc).__name__)
        state = ControlState(db_enabled=False, reason="control_state_unreadable", unreadable=True)
    with _lock:
        _cache, _cache_expiry = state, now + max(0.0, float(settings.SI_CONTROL_CACHE_TTL_S))
    return state


def disabled_reason() -> Optional[str]:
    """Return why SI is off (``None`` when enabled). Internal use only."""
    if not settings.SI_ENABLED:
        return "env_disabled"
    if not settings.IP_HASH_SALT.get_secret_value():
        return "ip_hash_salt_missing"
    state = get_state()
    if state.unreadable:
        return "control_state_unreadable"
    if not state.db_enabled:
        return "db_disabled"
    return None


def is_enabled() -> bool:
    """Hot-path check; never raises."""
    try:
        return disabled_reason() is None
    except Exception:
        return False


def get_limits() -> Limits:
    """Defaults from settings overlaid with admin overrides (bad overrides are ignored)."""
    merged = default_limits()
    overrides = get_state().overrides
    try:
        return Limits(**{**merged, **overrides})
    except ValidationError:
        logger.error("SI limit overrides are invalid; using defaults")
        return Limits(**merged)


def set_enabled(enabled: bool, reason: Optional[str], changed_by: str, tripped_by: Optional[str] = None) -> Dict[str, Any]:
    """Persist the switch and return ``{"old": ..., "new": ...}``. Raises on Mongo errors."""
    store.ensure_indexes()
    new = {
        "enabled": enabled, "reason": reason, "changed_by": changed_by,
        "changed_at": store.utcnow(), "tripped_by": tripped_by,
    }
    old = store.col(store.CONTROL).find_one_and_update(
        {"_id": STATE_ID}, {"$set": new}, upsert=True, return_document=ReturnDocument.BEFORE
    )
    invalidate()
    return {"old": _public(old), "new": _public(new)}


def trip(reason: str) -> bool:
    """Circuit-breaker trip: disable SI as ``tripped_by: auto``.

    Atomic across workers: only the call that flips enabled->disabled returns
    True (so metrics/logs record one trip, not one per worker).
    """
    try:
        res = store.col(store.CONTROL).update_one(
            {"_id": STATE_ID, "enabled": {"$ne": False}},
            {"$set": {
                "enabled": False, "reason": reason, "changed_by": "auto",
                "changed_at": store.utcnow(), "tripped_by": "auto",
            }},
        )
        if not res.matched_count:
            upsert = store.col(store.CONTROL).update_one(
                {"_id": STATE_ID},
                {"$setOnInsert": {
                    "enabled": False, "reason": reason, "changed_by": "auto",
                    "changed_at": store.utcnow(), "tripped_by": "auto",
                }},
                upsert=True,
            )
            tripped = upsert.upserted_id is not None
        else:
            tripped = True
        invalidate()
        if tripped:
            logger.error("SI circuit breaker tripped: %s", reason)
        return tripped
    except Exception as exc:
        logger.error("SI breaker trip could not be persisted: %s", type(exc).__name__)
        return False


def update_limits(patch: LimitsPatch, changed_by: str) -> Dict[str, Any]:
    """Apply a validated partial update; returns ``{"old": limits, "new": limits}``."""
    changes = patch.model_dump(exclude_none=True)
    old = get_limits().model_dump()
    if changes:
        store.col(store.CONTROL).update_one(
            {"_id": STATE_ID},
            {"$set": {("limits.%s" % k): v for k, v in changes.items()}},
            upsert=True,
        )
        invalidate()
    return {"old": old, "new": get_limits().model_dump()}


def _public(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not doc:
        return None
    return {k: doc.get(k) for k in ("enabled", "reason", "changed_by", "changed_at", "tripped_by")}
