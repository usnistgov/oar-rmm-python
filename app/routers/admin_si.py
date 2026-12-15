"""Private admin API for SI, mounted at ``/admin`` and hidden from OpenAPI.

Every route requires :func:`app.si.admin_auth.require_admin`. Write actions are
recorded in ``si_admin_audit`` (who, what, when, source IP, old/new values).
In production this prefix must ALSO be blocked at the reverse proxy.
"""
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.config import settings
from app.si import audit, blocklist, breaker, control, stats, store, usage
from app.si.admin_auth import AdminIdentity, require_admin

router = APIRouter(dependencies=[Depends(require_admin)], include_in_schema=False)


class DisableBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=3, max_length=500)


class BlockBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_ip_hash: str = Field(..., pattern=r"^[0-9a-f]{32}$")
    reason: str = Field(..., min_length=1, max_length=300)
    expires_at: Optional[datetime] = None


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    """Treat naive datetimes in query strings as UTC."""
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _iso(value: Any) -> Any:
    return store.iso_utc(value) if isinstance(value, datetime) else value


def _public_state(entry: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if entry is None:
        return None
    return {k: _iso(v) for k, v in entry.items()}


def portal_search_url() -> Optional[str]:
    """The portal search URL template for "Open in portal" links, if configured and well formed."""
    url = (settings.SI_PORTAL_SEARCH_URL or "").strip()
    if url.startswith(("https://", "http://")) and "{q}" in url and len(url) <= 500:
        return url
    return None


def _status_payload() -> Dict[str, Any]:
    state = control.get_state(force=True)
    limits = control.get_limits()
    try:
        used = usage.usage_snapshot()
    except Exception:
        used = None
    try:
        calls, errors = breaker.window_totals(limits)
    except Exception:
        calls = errors = None
    return {
        "enabled": control.is_enabled(),
        "disabled_reason": control.disabled_reason(),
        "env_enabled": settings.SI_ENABLED,
        "db_enabled": state.db_enabled,
        "reason": state.reason,
        "changed_by": state.changed_by,
        "changed_at": _iso(state.changed_at),
        "tripped_by": state.tripped_by,
        "prompt_version": settings.SI_PROMPT_VERSION,
        "portal_search_url": portal_search_url(),
        "budget": {
            "used": used,
            "daily_token_budget": limits.daily_token_budget,
            "daily_cost_budget_usd": limits.daily_cost_budget_usd,
            "monthly_token_budget": limits.monthly_token_budget,
            "monthly_cost_budget_usd": limits.monthly_cost_budget_usd,
        },
        "breaker": {
            "tripped": state.tripped_by == "auto" and not state.db_enabled,
            "window_minutes": limits.breaker_window_minutes,
            "calls": calls,
            "errors": errors,
            "error_rate_threshold_pct": limits.breaker_error_rate_pct,
        },
    }


@router.get("/status")
def get_status():
    """Current switch state, who/when, budget used and breaker state."""
    return _status_payload()


@router.post("/disable")
def disable(body: DisableBody, admin: AdminIdentity = Depends(require_admin)):
    """Turn SI off for every worker (takes effect within the cache TTL)."""
    change = control.set_enabled(False, body.reason, admin.name, tripped_by="admin")
    audit.record(admin.name, "disable", admin.source_ip, _public_state(change["old"]), _public_state(change["new"]))
    return _status_payload()


@router.post("/enable")
def enable(admin: AdminIdentity = Depends(require_admin)):
    """Turn SI back on (also required after an automatic breaker trip)."""
    change = control.set_enabled(True, None, admin.name)
    audit.record(admin.name, "enable", admin.source_ip, _public_state(change["old"]), _public_state(change["new"]))
    payload = _status_payload()
    if not settings.SI_ENABLED:
        payload["note"] = "SI_ENABLED=false in the environment still overrides the database switch"
    return payload


@router.get("/stats")
def get_stats(window: str = Query("24h", pattern="^(1h|24h|7d)$")):
    """Volume, fallbacks, latency percentiles, tokens, cost and top blocked clients."""
    return stats.compute_stats(window)


@router.get("/timeseries")
def get_timeseries(window: str = Query("24h", pattern="^(1h|24h|7d)$")):
    """Request and fallback counts per bucket, for charts."""
    return stats.compute_timeseries(window)


@router.get("/audit")
def get_audit(limit: int = Query(50, ge=1, le=stats.MAX_PAGE_SIZE)):
    """Recent admin actions (who, what, when, old/new values)."""
    return stats.list_audit(limit)


@router.get("/logs")
def get_logs(
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    fallback: Optional[str] = Query(None, pattern="^(none|disabled|rate_limited|budget_exceeded|llm_unavailable|invalid_json|no_results)$"),
    client_ip_hash: Optional[str] = Query(None, pattern="^[0-9a-f]{32}$"),
    q: Optional[str] = Query(None, max_length=200, description="query text contains"),
    cursor: Optional[str] = Query(None, max_length=200),
    limit: int = Query(stats.DEFAULT_PAGE_SIZE, ge=1, le=stats.MAX_PAGE_SIZE),
    prompt_version: Optional[str] = Query(None, pattern="^[A-Za-z0-9_]{1,40}$"),
    zero_results: Optional[bool] = None,
    cache_hit: Optional[bool] = None,
):
    """Query log, newest first, cursor-paginated."""
    since, until = _aware(since), _aware(until)
    try:
        return stats.query_logs(since, until, fallback, client_ip_hash, q, cursor, limit,
                                prompt_version=prompt_version, zero_results=zero_results, cache_hit=cache_hit)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid cursor")


@router.get("/blocklist")
def get_blocklist():
    """Active blocklist entries."""
    return {"items": [{k: _iso(v) for k, v in e.items()} for e in blocklist.list_entries()]}


@router.post("/blocklist")
def add_block(body: BlockBody, admin: AdminIdentity = Depends(require_admin)):
    """Block a client (by salted IP hash), optionally until ``expires_at``."""
    expires = body.expires_at
    if expires is not None:
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="expires_at must be in the future")
    entry = blocklist.add(body.client_ip_hash, body.reason, admin.name, expires)
    public = {k: _iso(v) for k, v in entry.items()}
    audit.record(admin.name, "blocklist_add", admin.source_ip, None, public)
    return public


@router.delete("/blocklist")
def remove_block(client_ip_hash: str = Query(..., pattern="^[0-9a-f]{32}$"),
                 admin: AdminIdentity = Depends(require_admin)):
    """Remove a blocklist entry."""
    removed = blocklist.remove(client_ip_hash)
    if removed is None:
        raise HTTPException(status_code=404, detail="Not Found")
    removed.pop("_id", None)
    audit.record(admin.name, "blocklist_remove", admin.source_ip, {k: _iso(v) for k, v in removed.items()}, None)
    return {"removed": client_ip_hash}


@router.get("/limits")
def get_limits():
    """Effective runtime limits."""
    return control.get_limits().model_dump()


@router.patch("/limits")
def patch_limits(patch: control.LimitsPatch, admin: AdminIdentity = Depends(require_admin)):
    """Update runtime limits (validated bounds); only the given fields change."""
    if not patch.model_dump(exclude_none=True):
        raise HTTPException(status_code=400, detail="No limits provided")
    change = control.update_limits(patch, admin.name)
    audit.record(admin.name, "limits_update", admin.source_ip, change["old"], change["new"])
    return change["new"]

