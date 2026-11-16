"""Orchestrates one natural-language search request.

guards -> LLM translation -> validation -> query build -> execution, with a
transparent full-text fallback at every failure point and a log document
written for every request (including blocked and disabled ones).
"""
import logging
import time
import uuid
from typing import Any, Dict, List, Optional

from app.config import settings
from app.si import breaker, control, executor, guards, interpretation, query_log, translator, usage, validator
from app.si.models import NLSearchBody
from app.si.providers import get_provider
from app.si.providers.base import ProviderError, scrub

logger = logging.getLogger(__name__)


def _record_llm_success(res, limits: control.Limits, log: Dict[str, Any]) -> None:
    """Spend and breaker accounting for a completed LLM call."""
    cost = usage.estimate_cost_usd(res.tokens_in, res.tokens_out)
    log.update(tokens_in=res.tokens_in, tokens_out=res.tokens_out, est_cost_usd=cost,
               provider=res.provider, model=res.model)
    try:
        usage.record_usage(res.tokens_in + res.tokens_out, cost, limits)
        breaker.record_llm_call(True, limits)
    except Exception as exc:
        logger.error("SI usage accounting failed: %s", type(exc).__name__)


def _record_llm_failure(error_class: str, limits: control.Limits) -> None:
    if error_class == "ConcurrencyLimit":
        return  # our own cap, not evidence that the provider is unhealthy
    try:
        breaker.record_llm_call(False, limits)
    except Exception as exc:
        logger.error("SI breaker accounting failed: %s", type(exc).__name__)


def _structured(query: str, body: NLSearchBody, ip_hash: str, limits: control.Limits,
                log: Dict[str, Any]) -> Optional[tuple]:
    """Try the SI path. Returns ``(result, interpretation)`` or ``None`` with ``log['fallback']`` set."""
    if not query:
        log.update(fallback="invalid_json", validation_ok=False, validation_errors=["empty query"])
        return None

    guard = guards.check(ip_hash, limits)
    if not guard.allowed:
        log.update(fallback=guard.fallback, blocked_reason=guard.blocked_reason, error_class=guard.error_class)
        return None

    llm_started = time.monotonic()
    try:
        res = translator.translate(query, get_provider())
    except (translator.TranslationError, ProviderError) as exc:
        error_class = getattr(exc, "error_class", type(exc).__name__)
        detail = getattr(exc, "detail", None)
        log.update(fallback="llm_unavailable", error_class=error_class, error_detail=detail,
                   llm_latency_ms=int((time.monotonic() - llm_started) * 1000))
        _record_llm_failure(error_class, limits)
        return None
    log["llm_latency_ms"] = res.latency_ms
    log["raw_llm_output"] = res.text
    _record_llm_success(res, limits, log)

    outcome = validator.validate_llm_output(res.text)
    log.update(validation_ok=outcome.ok, validation_errors=outcome.errors)
    if not outcome.ok:
        log["fallback"] = "invalid_json"
        return None
    log["generated_filter"] = outcome.model.model_dump(mode="json")

    try:
        result = executor.run_structured(outcome.model, body.page, body.size)
    except Exception as exc:
        log.update(fallback="llm_unavailable", error_class=type(exc).__name__,
                   error_detail=scrub("%s: %s" % (type(exc).__name__, exc)))
        logger.error("SI structured query failed, falling back: %s", type(exc).__name__)
        return None
    if not result.get("ResultCount"):
        log["fallback"] = "no_results"
        return None
    return result, interpretation.render_interpretation(outcome.model)


def handle(body: NLSearchBody, ip_hash: str, user_agent: str = "") -> Dict[str, Any]:
    """Serve one ``POST /search/nl`` request. Only a failure of the normal search itself can raise."""
    started = time.monotonic()
    request_id = uuid.uuid4().hex
    limits = control.get_limits()
    # When SI is not opted in (env) or has no salt, keep nothing about the request:
    # no query text, user agent or client hash is stored.
    collect = bool(ip_hash) and control.disabled_reason() not in ("env_disabled", "ip_hash_salt_missing")
    query = translator.sanitize_query(body.query, limits.max_query_length)
    log: Dict[str, Any] = {
        "request_id": request_id, "client_ip_hash": ip_hash, "user_agent": user_agent,
        "query_text": query, "prompt_version": settings.SI_PROMPT_VERSION,
        "provider": settings.SI_PROVIDER, "model": settings.SI_MODEL,
    }
    result: Optional[Dict[str, Any]] = None
    interp: List[Dict[str, str]] = []
    try:
        try:
            attempt = _structured(query, body, ip_hash, limits, log)
        except Exception as exc:  # SI must never be the reason a search fails
            logger.exception("SI unexpected failure, falling back")
            log.update(fallback="llm_unavailable", error_class=type(exc).__name__,
                       error_detail=scrub("%s: %s" % (type(exc).__name__, exc)))
            attempt = None
        if attempt:
            result, interp = attempt
        else:
            result = executor.run_fulltext(query, body.page, body.size)
        result["nl2filter"] = {"fallback": log.get("fallback"), "interpretation": interp}
        log["result_count"] = result.get("ResultCount", 0)
        return result
    except Exception as exc:
        log["error_class"] = log.get("error_class") or type(exc).__name__
        raise
    finally:
        if log.get("error_detail"):
            # Defence in depth: whatever a provider wrote, remove our configured secrets again.
            log["error_detail"] = scrub(log["error_detail"], [
                settings.SI_API_KEY.get_secret_value(), settings.IP_HASH_SALT.get_secret_value(),
            ])
        log["total_latency_ms"] = int((time.monotonic() - started) * 1000)
        if collect:
            query_log.write(query_log.build_doc(limits.max_query_length, **log))
        fallback = log.get("fallback")
        query_log.log_event(
            "si_request", request_id, fallback=fallback, blocked_reason=log.get("blocked_reason"),
            error_class=log.get("error_class"), error_detail=log.get("error_detail"),
            result_count=log.get("result_count"),
            total_latency_ms=log["total_latency_ms"], llm_latency_ms=log.get("llm_latency_ms"),
            tokens_in=log.get("tokens_in"), tokens_out=log.get("tokens_out"),
            prompt_version=log["prompt_version"], client_ip_hash=ip_hash if collect else None,
        )
