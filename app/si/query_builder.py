"""Build a MongoDB query from a validated filter.

This is the ONLY place Mongo operators are created. Inputs are already
allow-listed by :mod:`app.si.models`; user-derived strings are additionally
escaped with ``re.escape`` before they enter a ``$regex``, and the finished
query is checked against an operator allow-list as defence in depth.
"""
import re
from datetime import date
from typing import Any, Dict, List

from app.si import schema_config as cfg
from app.si.models import FilterClause, NL2FilterRequest

SAFE_OPERATORS = frozenset(
    ["$and", "$or", "$elemMatch", "$regex", "$options", "$in", "$gte", "$lte"]
)
_END_OF_DAY = "T23:59:59.999999"


class UnsafeQueryError(ValueError):
    """Raised if a built query contains anything outside the allow-list."""


def _regex(value: str) -> Dict[str, str]:
    return {"$regex": re.escape(value), "$options": "i"}


def _value_expr(clause: FilterClause, spec: cfg.FieldSpec) -> Any:
    """Compile ``op``/``value`` into the right-hand side of a Mongo condition."""
    values = clause.values()
    if clause.op == "contains":
        return _regex(values[0])
    if clause.op == "equals":
        return values[0]
    # op == "in"
    if spec.values:
        # Stored values may carry a namespace prefix (e.g. "nrdp:DataPublication"),
        # so closed-vocabulary fields match by escaped alternation, not exact $in.
        pattern = "(?:%s)" % "|".join(re.escape(v) for v in values)
        return {"$regex": pattern, "$options": "i"}
    return {"$in": values}


def _field_condition(name: str, clause: FilterClause, spec: cfg.FieldSpec) -> Dict[str, Any]:
    expr = _value_expr(clause, spec)
    if spec.kind == "subarray":
        return {spec.parent: {"$elemMatch": {spec.child: expr}}}
    return {name: expr}


def _clause_query(clause: FilterClause, spec: cfg.FieldSpec, fields: Dict[str, cfg.FieldSpec]) -> Dict[str, Any]:
    if spec.kind == "any":
        # Same value against each listed field; any one matching is enough.
        return {"$or": [_field_condition(name, clause, fields[name]) for name in spec.paths]}
    return _field_condition(clause.field, clause, spec)


def _date_query(collection: str, start: date, end: date) -> Dict[str, Any]:
    bounds: Dict[str, str] = {}
    if start:
        bounds["$gte"] = start.isoformat()
    if end:
        # Stored dates may carry a time part; include the whole end day.
        bounds["$lte"] = end.isoformat() + _END_OF_DAY
    return {cfg.DATE_FIELDS[collection]: bounds}


def assert_safe_query(node: Any) -> None:
    """Raise :class:`UnsafeQueryError` if any ``$`` key is not allow-listed."""
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str) and key.startswith("$") and key not in SAFE_OPERATORS:
                raise UnsafeQueryError("operator %s is not allowed" % key)
            assert_safe_query(value)
    elif isinstance(node, list):
        for item in node:
            assert_safe_query(item)


def build_mongo_query(flt: NL2FilterRequest) -> Dict[str, Any]:
    """Return ``{"$and": [...]}`` for a validated filter.

    Filter clauses are combined by ``flt.logic`` into one sub-condition; the
    date window (if any) is always ANDed with it.
    """
    fields = cfg.fields_for(flt.collection)
    clauses: List[Dict[str, Any]] = [_clause_query(c, fields[c.field], fields) for c in flt.filters]
    parts: List[Dict[str, Any]] = []
    if len(clauses) == 1:
        parts.append(clauses[0])
    elif clauses:
        parts.append({("$or" if flt.logic == "OR" else "$and"): clauses})
    if flt.dateRange is not None:
        parts.append(_date_query(flt.collection, flt.dateRange.start, flt.dateRange.end))
    query = {"$and": parts}
    assert_safe_query(query)
    return query
