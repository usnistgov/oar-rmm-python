"""Orchestrates one natural-language search request.

guards -> LLM translation -> validation -> query build -> execution, with a
transparent full-text fallback at every failure point and a log document
written for every request (including blocked and disabled ones).
"""
import logging
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from app.config import settings
from app.si import (
    breaker, cache, control, executor, guards, interpretation, query_log, schema_config, translator, usage, validator,
    vocabulary,
)
from app.si.models import NL2FilterRequest, NLSearchBody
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


def _obtain_filter(query: str, ip_hash: str, limits: control.Limits,
                   log: Dict[str, Any]) -> Optional[Tuple[NL2FilterRequest, str]]:
    """Return ``(validated filter, filterId)`` from the cache or the LLM.

    Returns ``None`` with ``log['fallback']`` set when SI cannot be used. A cache
    hit makes no LLM call, so it skips the LLM rate limit and the budget.
    """
    if not query:
        log.update(fallback="invalid_json", validation_ok=False, validation_errors=["empty query"])
        return None

    gate = guards.check_gate(ip_hash, limits)
    if not gate.allowed:
        log.update(fallback=gate.fallback, blocked_reason=gate.blocked_reason, error_class=gate.error_class)
        return None

    cached = cache.get(query, settings.SI_PROMPT_VERSION)
    if cached:
        flt, key = cached
        refine_guard = guards.check_refine(ip_hash, limits)
        if not refine_guard.allowed:
            log.update(fallback=refine_guard.fallback, blocked_reason=refine_guard.blocked_reason,
                       error_class=refine_guard.error_class)
            return None
        log.update(cache_hit=True, validation_ok=True, generated_filter=flt.model_dump(mode="json"))
        return flt, key

    guard = guards.check_llm(ip_hash, limits)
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
    errors = _ground(outcome.model)
    if errors:
        log.update(fallback="invalid_json", validation_ok=False, validation_errors=errors)
        return None
    log["generated_filter"] = outcome.model.model_dump(mode="json")
    return outcome.model, cache.put(query, settings.SI_PROMPT_VERSION, outcome.model)


def _ground(flt: NL2FilterRequest) -> List[str]:
    """Check the model's catalogue values against what the catalogue really has.

    Unknown topics/keywords are dropped; collection titles become collection ids,
    and a collection filter naming no known collection is removed. Returns
    errors when nothing usable is left.
    """
    vocab = vocabulary.get()
    kept = []
    for clause in flt.filters:
        if clause.topics or clause.keywords:
            clause.topics, clause.keywords = vocabulary.ground(clause.topics, clause.keywords, vocab)
        if schema_config.fields_for(flt.collection)[clause.field].kind == "collection":
            ids = vocabulary.collection_ids(clause.values(), vocab)
            if not ids:
                continue
            clause.value = ids
        kept.append(clause)
    flt.filters = kept
    if not kept and flt.dateRange is None:
        return ["no known collection was named"]
    return []


def _sanitized_refine(selections: Dict[str, List[str]], sort: Optional[str]) -> Optional[Dict[str, Any]]:
    """What is worth keeping in the log about a refinement (bounded, no raw input)."""
    if not selections and not sort:
        return None
    return {
        "facets": {name: [v[:100] for v in values[:25]] for name, values in selections.items()},
        "sort": sort,
    }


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
    refine = body.refine
    # Route-level validation already rejects unknown fields; filtering again keeps direct callers safe.
    selections = {k: v for k, v in (refine.facets if refine else {}).items() if v and k in schema_config.REFINE_FACET_FIELDS}
    client_sort = refine.sort if refine and refine.sort in schema_config.SORTS else None
    log["cache_hit"] = False
    log["refine"] = _sanitized_refine(selections, client_sort)
    interp: List[Dict[str, Any]] = []
    filter_id: Optional[str] = None
    try:
        try:
            obtained = _obtain_filter(query, ip_hash, limits, log)
        except Exception as exc:  # SI must never be the reason a search fails
            logger.exception("SI unexpected failure, falling back")
            log.update(fallback="llm_unavailable", error_class=type(exc).__name__,
                       error_detail=scrub("%s: %s" % (type(exc).__name__, exc)))
            obtained = None

        outcome = None
        if obtained:
            flt, key = obtained
            try:
                outcome = executor.search_structured(flt, selections, client_sort or flt.sort, body.page, body.size)
                if outcome.result["ResultCount"] == 0 and (not selections or executor.count_structured(flt) == 0):
                    # The interpretation matches nothing on its own. (A refinement that merely
                    # narrows a real match to zero is a legitimate empty result, not a fallback.)
                    log["fallback"] = "no_results"
                    outcome = None
            except Exception as exc:
                log.update(fallback="llm_unavailable", error_class=type(exc).__name__,
                           error_detail=scrub("%s: %s" % (type(exc).__name__, exc)))
                logger.error("SI structured query failed, falling back: %s", type(exc).__name__)
                outcome = None
            if outcome is not None:
                interp = interpretation.render_interpretation(flt)
                filter_id = key
        if outcome is None:
            fallback_sort = client_sort or (obtained[0].sort if obtained else None)
            outcome = executor.search_fulltext(query, selections, fallback_sort, body.page, body.size)

        result = outcome.result
        result["nl2filter"] = {"fallback": log.get("fallback"), "interpretation": interp, "filterId": filter_id}
        log["result_count"] = result.get("ResultCount", 0)
        log["facet_latency_ms"] = outcome.facet_ms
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
            cache_hit=log.get("cache_hit"), facet_latency_ms=log.get("facet_latency_ms"),
            prompt_version=log["prompt_version"], client_ip_hash=ip_hash if collect else None,
        )
