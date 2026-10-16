"""Execution layer: run a validated structured query, or the normal full-text search."""
import re
import time
from typing import Any, Dict

from app.crud.record import record_crud
from app.middleware.exceptions import IllegalArgumentException
from app.si.models import NL2FilterRequest
from app.si.query_builder import build_mongo_query

_UNSAFE_FOR_SEARCHPHRASE = re.compile(r"\.\./|\.\.%2f|%00", re.IGNORECASE)


def run_structured(flt: NL2FilterRequest, page: int, size: int) -> Dict[str, Any]:
    """Run ``flt`` with the same paging, dedup and response shape as ``/records``.

    External-product (code/papers/patents) facet counts are suppressed: the
    structured filter has no free-text phrase to scope them with.
    """
    query = build_mongo_query(flt)
    return record_crud.run_query(
        query, {"_id": 0}, skip=(page - 1) * size, limit=size, sort_spec=[], external="false"
    )


def run_fulltext(phrase: str, page: int, size: int) -> Dict[str, Any]:
    """Run the existing ``/records`` search for ``phrase``.

    A phrase the standard validator rejects (e.g. containing ``../``) yields an
    empty result instead of an error: SI must never be the reason a user sees one.
    """
    cleaned = _UNSAFE_FOR_SEARCHPHRASE.sub(" ", phrase).strip()
    params = {"page": str(page), "size": str(size)}
    if cleaned:
        params = {"searchphrase": cleaned, **params}
    started = time.time()
    try:
        return record_crud.search(**params)
    except IllegalArgumentException:
        return {
            "ResultCount": 0, "ResultData": [], "PageSize": size,
            "Facets": {"topics": [], "resourceTypes": [], "components": [], "authors": [], "keywords": []},
            "Metrics": {"ElapsedTime": time.time() - started},
        }
