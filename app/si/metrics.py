"""Prometheus metrics for SI.

Uses a dedicated registry (not the global default) and is exposed only through
the admin router. Counters are per worker process; for cross-worker truth use
``/admin/si/stats``, which aggregates the shared MongoDB log.
"""
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest, CONTENT_TYPE_LATEST

registry = CollectorRegistry()

requests_total = Counter(
    "si_requests_total", "SI search requests", ["outcome", "fallback"], registry=registry
)
llm_latency = Histogram(
    "si_llm_latency_seconds", "LLM call latency", registry=registry,
    buckets=(0.1, 0.25, 0.5, 1, 2, 4, 8, 16),
)
llm_errors_total = Counter("si_llm_errors_total", "LLM call failures", ["error_class"], registry=registry)
tokens_total = Counter("si_tokens_total", "LLM tokens", ["direction"], registry=registry)
cost_usd_total = Counter("si_cost_usd_total", "Estimated LLM spend (USD)", registry=registry)
rate_limit_hits_total = Counter("si_rate_limit_hits_total", "Rate-limit rejections", ["scope"], registry=registry)
blocklist_hits_total = Counter("si_blocklist_hits_total", "Blocklisted requests", registry=registry)
breaker_trips_total = Counter("si_breaker_trips_total", "Circuit-breaker trips", ["reason"], registry=registry)
kill_switch_enabled = Gauge(
    "si_kill_switch_enabled", "1 if SI is enabled, 0 if disabled", registry=registry
)


def render() -> tuple:
    """Return ``(payload_bytes, content_type)`` with the kill-switch gauge refreshed."""
    from app.si import control

    kill_switch_enabled.set(1 if control.is_enabled() else 0)
    return generate_latest(registry), CONTENT_TYPE_LATEST
