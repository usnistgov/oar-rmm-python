"""Read-side queries over ``si_query_log`` for the admin API."""
import base64
import calendar
import math
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from bson import ObjectId

from app.si import store

WINDOWS = {"1h": timedelta(hours=1), "24h": timedelta(hours=24), "7d": timedelta(days=7)}
# window -> (bucket seconds, bucket count)
BUCKETS = {"1h": (300, 12), "24h": (3600, 24), "7d": (86400, 7)}
STATS_SCAN_CAP = 50000
MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 50


def _percentile(values: List[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    return float(ordered[max(0, math.ceil(pct / 100.0 * len(ordered)) - 1)])


def compute_stats(window: str) -> Dict[str, Any]:
    """Aggregate volume, fallbacks, latency, tokens, cost and top blocked clients."""
    since = store.utcnow() - WINDOWS[window]
    cursor = store.col(store.QUERY_LOG).find(
        {"timestamp": {"$gte": since}},
        {"fallback": 1, "total_latency_ms": 1, "llm_latency_ms": 1, "tokens_in": 1,
         "tokens_out": 1, "est_cost_usd": 1, "blocked_reason": 1, "client_ip_hash": 1},
    ).limit(STATS_SCAN_CAP + 1)
    total = tokens_in = tokens_out = 0
    cost = 0.0
    fallbacks: Dict[str, int] = {}
    total_lat: List[float] = []
    llm_lat: List[float] = []
    blocked: Dict[str, int] = {}
    truncated = False
    for doc in cursor:
        if total >= STATS_SCAN_CAP:
            truncated = True
            break
        total += 1
        fallbacks[doc.get("fallback") or "none"] = fallbacks.get(doc.get("fallback") or "none", 0) + 1
        tokens_in += int(doc.get("tokens_in") or 0)
        tokens_out += int(doc.get("tokens_out") or 0)
        cost += float(doc.get("est_cost_usd") or 0.0)
        if doc.get("total_latency_ms") is not None:
            total_lat.append(doc["total_latency_ms"])
        if doc.get("llm_latency_ms"):
            llm_lat.append(doc["llm_latency_ms"])
        if doc.get("blocked_reason") and doc.get("client_ip_hash"):
            blocked[doc["client_ip_hash"]] = blocked.get(doc["client_ip_hash"], 0) + 1
    top = sorted(blocked.items(), key=lambda kv: kv[1], reverse=True)[:10]
    return {
        "window": window,
        "since": store.iso_utc(since),
        "requests": total,
        "truncated": truncated,
        "fallbacks": fallbacks,
        "latency_ms": {
            "total_p50": _percentile(total_lat, 50), "total_p95": _percentile(total_lat, 95),
            "llm_p50": _percentile(llm_lat, 50), "llm_p95": _percentile(llm_lat, 95),
        },
        "tokens": {"in": tokens_in, "out": tokens_out},
        "est_cost_usd": round(cost, 6),
        "top_blocked_clients": [{"client_ip_hash": h, "count": n} for h, n in top],
    }


def _encode_cursor(ts: datetime, oid: Any) -> str:
    millis = int(ts.replace(tzinfo=timezone.utc).timestamp() * 1000) if ts.tzinfo is None else int(ts.timestamp() * 1000)
    return base64.urlsafe_b64encode(("%d|%s" % (millis, oid)).encode()).decode()


def _decode_cursor(cursor: str) -> Tuple[datetime, ObjectId]:
    try:
        millis, oid = base64.urlsafe_b64decode(cursor.encode()).decode().split("|", 1)
        return datetime.fromtimestamp(int(millis) / 1000.0, tz=timezone.utc), ObjectId(oid)
    except Exception:
        raise ValueError("invalid cursor")


def query_logs(since: Optional[datetime] = None, until: Optional[datetime] = None,
               fallback: Optional[str] = None, client_ip_hash: Optional[str] = None,
               contains: Optional[str] = None, cursor: Optional[str] = None,
               limit: int = DEFAULT_PAGE_SIZE, prompt_version: Optional[str] = None,
               zero_results: Optional[bool] = None, cache_hit: Optional[bool] = None) -> Dict[str, Any]:
    """Return one page of log documents, newest first, with an opaque ``next_cursor``."""
    limit = max(1, min(int(limit), MAX_PAGE_SIZE))
    clauses: List[Dict[str, Any]] = []
    window: Dict[str, Any] = {}
    if since:
        window["$gte"] = since
    if until:
        window["$lte"] = until
    if window:
        clauses.append({"timestamp": window})
    if fallback:
        clauses.append({"fallback": None if fallback == "none" else fallback})
    if client_ip_hash:
        clauses.append({"client_ip_hash": client_ip_hash})
    if contains:
        clauses.append({"query_text": {"$regex": re.escape(contains), "$options": "i"}})
    if prompt_version:
        clauses.append({"prompt_version": prompt_version})
    if zero_results is not None:
        clauses.append({"result_count": 0} if zero_results else {"result_count": {"$gt": 0}})
    if cache_hit is not None:
        clauses.append({"cache_hit": cache_hit})
    if cursor:
        ts, oid = _decode_cursor(cursor)
        clauses.append({"$or": [{"timestamp": {"$lt": ts}}, {"timestamp": ts, "_id": {"$lt": oid}}]})
    flt = {"$and": clauses} if clauses else {}
    docs = list(
        store.col(store.QUERY_LOG).find(flt).sort([("timestamp", -1), ("_id", -1)]).limit(limit + 1)
    )
    has_more = len(docs) > limit
    docs = docs[:limit]
    next_cursor = _encode_cursor(docs[-1]["timestamp"], docs[-1]["_id"]) if has_more and docs else None
    items = []
    for doc in docs:
        doc.pop("_id", None)
        ts = doc.get("timestamp")
        if isinstance(ts, datetime):
            doc["timestamp"] = store.iso_utc(ts)
        items.append(doc)
    return {"items": items, "next_cursor": next_cursor, "limit": limit}


def _epoch(ts: datetime) -> float:
    """Epoch seconds for naive (UTC) or aware datetimes."""
    if ts.tzinfo is None:
        return calendar.timegm(ts.timetuple()) + ts.microsecond / 1e6
    return ts.timestamp()


def compute_timeseries(window: str) -> Dict[str, Any]:
    """Request and fallback counts per time bucket, oldest first, for charting."""
    step, count = BUCKETS[window]
    first = int(time.time() // step) * step - (count - 1) * step
    cursor = store.col(store.QUERY_LOG).find(
        {"timestamp": {"$gte": datetime.fromtimestamp(first, tz=timezone.utc)}},
        {"timestamp": 1, "fallback": 1},
    ).limit(STATS_SCAN_CAP)
    buckets = [
        {"t": datetime.fromtimestamp(first + i * step, tz=timezone.utc).isoformat(), "requests": 0, "fallbacks": 0}
        for i in range(count)
    ]
    for doc in cursor:
        ts = doc.get("timestamp")
        if not isinstance(ts, datetime):
            continue
        index = int((_epoch(ts) - first) // step)
        if 0 <= index < count:
            buckets[index]["requests"] += 1
            if doc.get("fallback"):
                buckets[index]["fallbacks"] += 1
    return {"window": window, "step_seconds": step, "buckets": buckets}


def list_audit(limit: int = 50) -> Dict[str, Any]:
    """Most recent admin actions, newest first."""
    limit = max(1, min(int(limit), MAX_PAGE_SIZE))
    items = []
    for doc in store.col(store.AUDIT).find().sort([("timestamp", -1), ("_id", -1)]).limit(limit):
        doc.pop("_id", None)
        if isinstance(doc.get("timestamp"), datetime):
            doc["timestamp"] = store.iso_utc(doc["timestamp"])
        items.append(doc)
    return {"items": items, "limit": limit}
