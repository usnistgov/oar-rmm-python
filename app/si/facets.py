"""Facet counts over the FULL matched set, with "exclude-self" semantics.

For every facet field the count is computed with every OTHER selected facet
applied but that field's own selection ignored, so a user can widen a
selection. One pass counts all fields with every selection applied; then one
extra pass per selected field recomputes just that field. The extra passes
share a time budget: past it, the remaining selected fields keep the
selection-applied counts and the response is flagged ``facetsDegraded``.

Nothing here touches user text: selections arrive as ready-made conditions
from :mod:`app.si.query_builder`.
"""
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.crud.record import RECORD_KEY
from app.si import schema_config as cfg
from app.topic_schemes import official_scheme_condition

logger = logging.getLogger(__name__)

_TAIL: List[Dict[str, Any]] = [
    {"$sort": {"count": -1, "_id": 1}},
    {"$project": {"_id": 0, "value": "$_id", "count": 1}},
]
_PRESENT = {"$nin": [None, ""]}


def _strip_namespace(path: str) -> Dict[str, Any]:
    """``nrdp:DataFile`` -> ``DataFile`` (the last ':' segment)."""
    return {"$arrayElemAt": [{"$split": [path, ":"]}, -1]}


def _distinct_per_record(stages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Count each value once per record.

    A record may be stored more than once and its copies can differ; it counts
    when any copy carries the value, which is also how a selection matches.
    """
    return stages + [
        {"$match": {"_v": _PRESENT}},
        {"$group": {"_id": {"v": "$_v", "r": RECORD_KEY}}},
        {"$group": {"_id": "$_id.v", "count": {"$sum": 1}}},
    ] + _TAIL


PIPELINES: Dict[str, List[Dict[str, Any]]] = {
    # Research topics are level 1 only (the part before the first ':'), official taxonomy only.
    "topic.tag": _distinct_per_record([
        {"$unwind": "$topic"},
        {"$match": {"topic.scheme": official_scheme_condition()}},
        {"$addFields": {"_v": {"$arrayElemAt": [{"$split": ["$topic.tag", ":"]}, 0]}}},
    ]),
    "@type": _distinct_per_record([
        {"$unwind": "$@type"},
        {"$addFields": {"_v": _strip_namespace("$@type")}},
    ]),
    # "Record has": only the nrdp component types are presented to users.
    "components.@type": _distinct_per_record([
        {"$unwind": "$components"},
        {"$unwind": "$components.@type"},
        {"$match": {"components.@type": {"$regex": "^nrdp:"}}},
        {"$addFields": {"_v": _strip_namespace("$components.@type")}},
    ]),
    "contactPoint.fn": _distinct_per_record([
        {"$addFields": {"_v": "$contactPoint.fn"}},
    ]),
    "keyword": _distinct_per_record([
        {"$unwind": "$keyword"},
        {"$addFields": {"_v": "$keyword"}},
    ]),
    # Collections: the value is the collection id; "label" carries its title.
    "isPartOf.@id": [
        {"$unwind": "$isPartOf"},
        {"$match": {"isPartOf.@id": _PRESENT}},
        {"$group": {"_id": {"v": "$isPartOf.@id", "r": RECORD_KEY}, "label": {"$first": "$isPartOf.title"}}},
        {"$group": {"_id": "$_id.v", "count": {"$sum": 1}, "label": {"$first": "$label"}}},
        {"$sort": {"count": -1, "_id": 1}},
        {"$project": {"_id": 0, "value": "$_id", "label": {"$ifNull": ["$label", "$_id"]}, "count": 1}},
    ],
}
_KEYS = {name: "f%d" % i for i, name in enumerate(cfg.REFINE_FACET_FIELDS)}


def and_(*parts: Dict[str, Any]) -> Dict[str, Any]:
    """Combine non-empty conditions with ``$and`` (``{}`` when there are none)."""
    kept = [p for p in parts if p]
    if not kept:
        return {}
    return kept[0] if len(kept) == 1 else {"$and": kept}


@dataclass
class FacetResult:
    facets: Dict[str, List[Dict[str, Any]]] = field(default_factory=lambda: {n: [] for n in cfg.REFINE_FACET_FIELDS})
    total: Optional[int] = None
    degraded: bool = False


def count(collection: Any, query: Dict[str, Any], dedup: List[Dict[str, Any]]) -> int:
    """Distinct-record count for ``query``."""
    rows = list(collection.aggregate([{"$match": query}] + dedup + [{"$count": "n"}]))
    return int(rows[0]["n"]) if rows else 0


def compute(
    collection: Any,
    base_query: Dict[str, Any],
    conditions: Dict[str, Dict[str, Any]],
    dedup: List[Dict[str, Any]],
    budget_s: float,
) -> FacetResult:
    """Return facet counts and the total match count. Never raises."""
    result = FacetResult()
    started = time.monotonic()
    full = and_(base_query, *conditions.values())
    try:
        stage = {"$facet": {
            "total": [{"$group": {"_id": RECORD_KEY}}, {"$count": "n"}],
            **{_KEYS[n]: PIPELINES[n] for n in cfg.REFINE_FACET_FIELDS},
        }}
        rows = list(collection.aggregate(
            [{"$match": full}, stage], maxTimeMS=max(1, int(budget_s * 1000)),
        ))
    except Exception as exc:
        logger.error("SI facet pass failed: %s", type(exc).__name__)
        result.degraded = True
        try:
            result.total = count(collection, full, dedup)
        except Exception:
            result.total = None
        return result
    if rows:
        row = rows[0]
        result.total = int(row["total"][0]["n"]) if row.get("total") else 0
        for name in cfg.REFINE_FACET_FIELDS:
            result.facets[name] = row.get(_KEYS[name], [])
    else:
        result.total = 0

    for name in conditions:
        remaining = budget_s - (time.monotonic() - started)
        if remaining <= 0:
            result.degraded = True
            break
        others = and_(base_query, *[cond for other, cond in conditions.items() if other != name])
        try:
            rows = list(collection.aggregate(
                [{"$match": others}, {"$facet": {"v": PIPELINES[name]}}],
                maxTimeMS=max(1, int(remaining * 1000)),
            ))
        except Exception as exc:
            logger.error("SI exclude-self facet pass failed: %s", type(exc).__name__)
            result.degraded = True
            break
        result.facets[name] = rows[0]["v"] if rows else []
    return result
