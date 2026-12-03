"""Execution engine: one place that runs a base query plus client refinements.

Both the structured (interpreted) search and the full-text fallback go
through :func:`search`, so they return the same ``Facets`` and honour the same
refinements and sort. Matching records are de-duplicated by ``ediid`` exactly
like ``/records``.
"""
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from app.config import settings
from app.crud.record import _dedup_by_ediid_stages, record_crud
from app.si import facets as facet_engine
from app.si.models import NL2FilterRequest
from app.si.query_builder import build_mongo_query, build_refine_conditions, fulltext_query

_TITLE_COLLATION = {"locale": "en", "strength": 2}


@dataclass
class SearchOutcome:
    """Normal search response body plus how long the facet counting took."""

    result: Dict[str, Any]
    facet_ms: int = 0


def _collection() -> Any:
    return record_crud.collection


def sort_stage(sort: Optional[str], has_text: bool) -> Optional[Dict[str, Any]]:
    """Allow-listed ``$sort`` for a client/sentence sort value (never raw field names)."""
    if sort == "newest":
        return {"$sort": {"modified": -1, "ediid": 1}}
    if sort == "oldest":
        return {"$sort": {"modified": 1, "ediid": 1}}
    if sort == "title":
        return {"$sort": {"title": 1, "ediid": 1}}
    if has_text:  # relevance (also the default) for full-text results
        return {"$sort": {"_si_score": -1, "ediid": 1}}
    return None


def page_pipeline(query: Dict[str, Any], sort: Optional[str], skip: int, size: int) -> List[Dict[str, Any]]:
    """Pipeline for one page of distinct records, in the requested order."""
    has_text = "$text" in query
    pipeline: List[Dict[str, Any]] = [{"$match": query}]
    if has_text:
        pipeline.append({"$addFields": {"_si_score": {"$meta": "textScore"}}})
    pipeline += _dedup_by_ediid_stages()
    stage = sort_stage(sort, has_text)
    if stage:
        pipeline.append(stage)
    if skip:
        pipeline.append({"$skip": skip})
    pipeline += [{"$limit": size}, {"$project": {"_id": 0, "_si_score": 0}}]
    return pipeline


def search(
    base_query: Dict[str, Any],
    selections: Dict[str, List[str]],
    sort: Optional[str],
    page: int,
    size: int,
) -> SearchOutcome:
    """Run ``base_query`` AND the refinements; return the results page, total and facets."""
    started = time.monotonic()
    collection = _collection()
    conditions = build_refine_conditions(selections)
    full = facet_engine.and_(base_query, *conditions.values())
    kwargs = {"collation": _TITLE_COLLATION} if sort == "title" else {}
    docs = list(collection.aggregate(page_pipeline(full, sort, (page - 1) * size, size), **kwargs))

    facet_started = time.monotonic()
    counted = facet_engine.compute(
        collection, base_query, conditions, _dedup_by_ediid_stages(), float(settings.SI_FACET_TIME_BUDGET_S)
    )
    facet_ms = int((time.monotonic() - facet_started) * 1000)
    total = counted.total if counted.total is not None else len(docs)
    return SearchOutcome(
        result={
            "ResultCount": total,
            "ResultData": docs,
            "PageSize": size,
            "Facets": counted.facets,
            "facetsDegraded": counted.degraded,
            "Metrics": {"ElapsedTime": time.monotonic() - started},
        },
        facet_ms=facet_ms,
    )


def search_structured(
    flt: NL2FilterRequest, selections: Dict[str, List[str]], sort: Optional[str], page: int, size: int
) -> SearchOutcome:
    """Interpreted filter ANDed with the refinements (a selection can only narrow the result)."""
    return search(build_mongo_query(flt), selections, sort, page, size)


def count_structured(flt: NL2FilterRequest) -> int:
    """How many records the interpreted filter matches on its own (no refinements)."""
    return facet_engine.count(_collection(), build_mongo_query(flt), _dedup_by_ediid_stages())


def search_fulltext(
    phrase: str, selections: Dict[str, List[str]], sort: Optional[str], page: int, size: int
) -> SearchOutcome:
    """The normal full-text search for ``phrase``, with refinements and sort still honoured."""
    return search(fulltext_query(phrase), selections, sort, page, size)
