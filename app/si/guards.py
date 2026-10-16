"""Pre-LLM guards: kill switch, blocklist, rate limit, budget.

Order (cheapest first; each short-circuits):

1. kill switch (in-process cache, no I/O on the hot path)
2. blocklist (first database lookup)
3. per-client then global rate limit (also feeds the request-rate anomaly breaker)
4. budget (enforced before any LLM spend)

Any guard that cannot reach its backing store fails SAFE: SI is skipped and
the caller serves full-text results (reported as ``disabled``).
"""
import logging
from dataclasses import dataclass
from typing import Optional

from app.si import blocklist, breaker, control, metrics, ratelimit, usage

logger = logging.getLogger(__name__)


@dataclass
class GuardOutcome:
    """``fallback`` is ``None`` when the request may proceed to the LLM."""

    fallback: Optional[str] = None
    blocked_reason: Optional[str] = None
    error_class: Optional[str] = None

    @property
    def allowed(self) -> bool:
        return self.fallback is None


def check(client_ip_hash: str, limits: control.Limits) -> GuardOutcome:
    """Run all guards for one request."""
    if not control.is_enabled():
        return GuardOutcome("disabled", control.disabled_reason())

    try:
        if blocklist.is_blocked(client_ip_hash):
            metrics.blocklist_hits_total.inc()
            return GuardOutcome("rate_limited", "blocklist")
    except Exception as exc:
        logger.error("SI blocklist check failed: %s", type(exc).__name__)
        return GuardOutcome("disabled", "blocklist_unavailable", type(exc).__name__)

    try:
        if ratelimit.hit("client", client_ip_hash) > limits.rate_limit_per_min:
            metrics.rate_limit_hits_total.labels("client").inc()
            return GuardOutcome("rate_limited", "rate_limit_client")
        global_count = ratelimit.hit("global", "*")
        if breaker.check_request_rate(global_count, limits):
            return GuardOutcome("disabled", "breaker_request_rate")
        if global_count > limits.global_rate_limit_per_min:
            metrics.rate_limit_hits_total.labels("global").inc()
            return GuardOutcome("rate_limited", "rate_limit_global")
    except Exception as exc:
        logger.error("SI rate limit check failed: %s", type(exc).__name__)
        return GuardOutcome("disabled", "rate_limit_unavailable", type(exc).__name__)

    try:
        reason = usage.exceeded(limits)
        if reason:
            breaker.trip_on_budget(reason, limits)
            return GuardOutcome("budget_exceeded", "budget")
    except Exception as exc:
        logger.error("SI budget check failed: %s", type(exc).__name__)
        return GuardOutcome("disabled", "budget_unavailable", type(exc).__name__)

    return GuardOutcome()
