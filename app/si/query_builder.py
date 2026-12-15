"""Build a MongoDB query from a validated filter.

This is the ONLY place Mongo operators are created. Inputs are already
allow-listed by :mod:`app.si.models`; user-derived strings are additionally
escaped with ``re.escape`` before they enter a ``$regex``, and the finished
query is checked against an operator allow-list as defence in depth.
"""
import re
from datetime import date
from typing import Any, Dict, List, Optional

from app.si import schema_config as cfg
from app.topic_schemes import official_scheme_condition
from app.si.models import FilterClause, NL2FilterRequest

SAFE_OPERATORS = frozenset(
    ["$and", "$or", "$elemMatch", "$regex", "$options", "$in", "$gte", "$lte", "$text", "$search"]
)
_UNSAFE_PHRASE = re.compile(r"\.\./|\.\.%2f|%00", re.IGNORECASE)
_END_OF_DAY = "T23:59:59.999999"


class UnsafeQueryError(ValueError):
    """Raised if a built query contains anything outside the allow-list."""


def _regex(value: str) -> Dict[str, str]:
    return {"$regex": re.escape(value), "$options": "i"}


def _singular(word: str) -> str:
    """Rough English singular, so a prefix match also finds the singular form
    ("semiconductors" -> "semiconductor", "batteries" -> "batter", "boxes" -> "box")."""
    lower = word.lower()
    if len(lower) < 4:
        return word
    if lower.endswith("ies") and len(lower) > 4:
        return word[:-3]
    if lower.endswith(("sses", "shes", "ches", "xes", "zes")):
        return word[:-2]
    if lower.endswith("s") and not lower.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


_ACRONYM = re.compile(r"([A-Z][A-Z0-9]{1,4})(?:e?s)?")


def _whole_word_base(word: str) -> Optional[str]:
    """The base form when ``word`` must match as a whole word, else ``None``.

    Very short words and acronyms ("ai", "AI", "DNA", "SRDs") would otherwise
    prefix-match unrelated words ("air", "aims", "DNase"); longer words keep
    prefix matching so "bio" still finds "bioscience" and "cyber" "cybersecurity".
    Acronyms are recognised by their capitals, as written by the user.
    """
    acronym = _ACRONYM.fullmatch(word)
    if acronym:
        return acronym.group(1)
    return word if len(word) <= 2 else None


_SEPARATORS = re.compile(r"[\s\-_]+")
_FLEX_SEP = r"[\s\-_]*"
_FLEX_JOIN = r"[\s\-_]?"


def _flex(text: str) -> str:
    """Escape ``text`` for a regex in which word separators are interchangeable.

    Hyphens, spaces and underscores match each other or nothing, and a
    letter/digit boundary may carry one: "polyamide-12" also matches
    "polyamide 12" and "polyamide12", "x-ray" matches "x ray" and "xray".
    """
    out: List[str] = []
    prev = ""
    for chunk in re.findall(r"[^\W\d_]+|\d+|[\s\-_]+|.", text):
        if _SEPARATORS.fullmatch(chunk):
            out.append(_FLEX_SEP)
            prev = ""
            continue
        kind = "a" if chunk[0].isalpha() else "d" if chunk[0].isdigit() else ""
        if prev and kind and kind != prev:
            out.append(_FLEX_JOIN)
        out.append(re.escape(chunk))
        prev = kind
    return "".join(out)


def _word_pattern(value: str) -> str:
    """Regex source for one phrase, anchored at a word start ("ai" does not match "said").

    The last word is reduced to its singular and matched as a prefix, so both
    forms match. Short words and acronyms instead match as a whole word with an
    optional plural ending, so "AI" finds "AI" and "AIs" but not "air".
    """
    head, last = re.match(r"(.*?)(\w*)$", value, re.DOTALL).groups()
    boundary = r"\b" if re.match(r"\w", value) else ""
    base = _whole_word_base(last) if last else None
    if base is not None:
        return boundary + _flex(head + base) + r"(?:e?s)?\b"
    return boundary + _flex(head + _singular(last))


def _word_regex(*values: str) -> Dict[str, str]:
    """Match any of ``values`` (the user's words and their alternatives), see :func:`_word_pattern`."""
    patterns = [_word_pattern(v) for v in values]
    source = patterns[0] if len(patterns) == 1 else "(?:%s)" % "|".join(patterns)
    return {"$regex": source, "$options": "i"}


def _topic_regex(topics: List[str]) -> Dict[str, str]:
    """Exact topic labels and their subtopics, tolerant of the stored spacing around ':' ("Physics:Atomic")."""
    labels = [r"\s*:\s*".join(re.escape(part.strip()) for part in t.split(":")) for t in topics]
    return {"$regex": r"^(?:%s)(?:\s*:.*)?$" % "|".join(labels), "$options": "i"}


def _keyword_regex(keywords: List[str]) -> Dict[str, str]:
    """Whole keywords, ignoring case; one stored value may hold several joined by ';'."""
    return {"$regex": r"(?:^|;)\s*(?:%s)\s*(?:;|$)" % "|".join(re.escape(k) for k in keywords), "$options": "i"}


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
        # so closed-vocabulary fields match the whole value, with or without one.
        pattern = "^(?:[^:]*:)?(?:%s)$" % "|".join(re.escape(v) for v in values)
        return {"$regex": pattern, "$options": "i"}
    return {"$in": values}


def _at_path(name: str, spec: cfg.FieldSpec, expr: Any) -> Dict[str, Any]:
    if spec.kind == "subarray":
        return {spec.parent: {"$elemMatch": {spec.child: expr}}}
    return {name: expr}


def _field_condition(name: str, clause: FilterClause, spec: cfg.FieldSpec) -> Dict[str, Any]:
    return _at_path(name, spec, _value_expr(clause, spec))


def _clause_query(clause: FilterClause, spec: cfg.FieldSpec, fields: Dict[str, cfg.FieldSpec]) -> Dict[str, Any]:
    if spec.kind == "any":
        # The user's words (and other names for the same thing) against each listed
        # field, OR any catalogue topic/keyword the model matched them to.
        words = _word_regex(clause.values()[0], *clause.alternatives)
        branches = [_at_path(name, fields[name], words) for name in spec.paths]
        if clause.topics:
            topic_expr = _topic_regex(clause.topics)
            branches += [_at_path(name, fields[name], topic_expr) for name in ("topic.tag", "theme")]
        if clause.keywords:
            branches.append({"keyword": _keyword_regex(clause.keywords)})
        return {"$or": branches}
    if spec.kind == "collection":
        # Values were mapped to collection ids (isPartOf.@id) when the filter was grounded.
        return {"isPartOf": {"$elemMatch": {"@id": {"$in": clause.values()}}}}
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
    """Return ``{"$and": [...]}`` for a validated filter (``{}`` if it has no conditions).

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
    if not parts:
        return {}
    query = {"$and": parts}
    assert_safe_query(query)
    return query


def _refine_condition(name: str, values: List[str]) -> Dict[str, Any]:
    """One facet field's selection: values are ORed, every value is escaped."""
    alternation = "|".join(re.escape(v) for v in values)
    if name == "topic.tag":
        # Facet values are the part before the first ':' ("Physics" covers "Physics: Optics"),
        # and, like the facet counts, only official-taxonomy topics are considered.
        return {"topic": {"$elemMatch": {"tag": {"$regex": "^(?:%s)(?::|$)" % alternation, "$options": "i"},
                                         "scheme": official_scheme_condition()}}}
    if name in ("@type", "components.@type"):
        # Namespace prefixes ("nrdp:DataFile") are hidden from clients, so match with or without one.
        return {name: {"$regex": "^(?:[^:]*:)?(?:%s)$" % alternation, "$options": "i"}}
    if name == "keyword":
        # Stored keywords differ in case and one value may hold several keywords joined by ';',
        # while clients send single, lower-cased keywords: match a whole keyword, ignoring case.
        return {name: {"$regex": r"(?:^|;)\s*(?:%s)\s*(?:;|$)" % alternation, "$options": "i"}}
    if name in ("contactPoint.fn", "isPartOf.@id"):
        return {name: {"$in": list(values)}}
    raise ValueError("facet field '%s' is not allowed" % name)


def build_refine_conditions(facets: Dict[str, List[str]]) -> Dict[str, Dict[str, Any]]:
    """Map each selected facet field to its Mongo condition (allow-listed fields only)."""
    conditions: Dict[str, Dict[str, Any]] = {}
    for name, values in facets.items():
        if name not in cfg.REFINE_FACET_FIELDS:
            raise ValueError("facet field '%s' is not allowed" % name)
        if values:
            conditions[name] = _refine_condition(name, values)
    assert_safe_query(list(conditions.values()))
    return conditions


def fulltext_query(phrase: str) -> Dict[str, Any]:
    """``$text`` query for the full-text fallback (``{}`` for an empty phrase)."""
    cleaned = _UNSAFE_PHRASE.sub(" ", phrase or "").strip()
    return {"$text": {"$search": cleaned}} if cleaned else {}
