"""Circuit breaker: trips the shared kill switch automatically.

Triggers (thresholds from :class:`~app.si.control.Limits`):

- LLM error rate over a sliding window (provider errors/timeouts only. Invalid
  model output is excluded so hostile input cannot trip the breaker).
- Daily/monthly budget exhaustion (optional, ``breaker_trip_on_budget``).
- Request-rate anomaly (global requests/minute above a ceiling).

A trip sets ``tripped_by: "auto"`` and needs a manual admin re-enable.
"""
import logging
import time
from datetime import datetime, timezone

from app.si import control, metrics, store
from app.si.control import Limits

logger = logging.getLogger(__name__)


def _minute() -> int:
    return int(time.time() // 60)


def record_llm_call(ok: bool, limits: Limits) -> None:
    """Record one LLM outcome and evaluate the error-rate rule when it was a failure."""
    minute = _minute()
    expire = datetime.fromtimestamp((minute + 2 * 60) * 60, tz=timezone.utc)
    inc = {"calls": 1}
    if not ok:
        inc["errors"] = 1
    store.col(store.BREAKER).update_one(
        {"_id": minute}, {"$inc": inc, "$setOnInsert": {"expireAt": expire}}, upsert=True
    )
    if not ok:
        evaluate_error_rate(limits)


def window_totals(limits: Limits) -> tuple:
    """Return ``(calls, errors)`` over the configured window."""
    start = _minute() - limits.breaker_window_minutes + 1
    calls = errors = 0
    for doc in store.col(store.BREAKER).find({"_id": {"$gte": start}}):
        calls += int(doc.get("calls", 0))
        errors += int(doc.get("errors", 0))
    return calls, errors


def evaluate_error_rate(limits: Limits) -> bool:
    """Trip the switch if the windowed error rate is over the threshold."""
    calls, errors = window_totals(limits)
    if calls < limits.breaker_min_samples:
        return False
    rate = 100.0 * errors / calls
    if rate >= limits.breaker_error_rate_pct:
        return _trip(
            "llm_error_rate %.0f%% (%d/%d) over %d min" % (rate, errors, calls, limits.breaker_window_minutes),
            "llm_error_rate",
        )
    return False


def check_request_rate(global_count: int, limits: Limits) -> bool:
    """Trip when this minute's global request count exceeds the anomaly ceiling."""
    if global_count > limits.breaker_rate_anomaly_rpm:
        return _trip(
            "request_rate_anomaly %d req/min > %d" % (global_count, limits.breaker_rate_anomaly_rpm),
            "request_rate_anomaly",
        )
    return False


def trip_on_budget(reason: str, limits: Limits) -> bool:
    """Trip for budget exhaustion when configured to."""
    if not limits.breaker_trip_on_budget:
        return False
    return _trip(reason, "budget")


def _trip(reason: str, label: str) -> bool:
    tripped = control.trip(reason)
    if tripped:
        metrics.breaker_trips_total.labels(label).inc()
    return tripped
