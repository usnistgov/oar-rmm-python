"""Pydantic schema for the structured filter an LLM may produce.

Everything the model returns is validated against this schema and the
allow-list in :mod:`app.si.schema_config`. Anything off-schema is rejected;
the LLM can never introduce a Mongo operator, field or collection.
"""
import re
from datetime import date
from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.si import schema_config as cfg

Operator = Literal["contains", "equals", "in"]
Logic = Literal["AND", "OR"]

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MARKUP_CHARS = ("<", ">")


def _clean_value(raw: Any) -> str:
    """Validate and normalise one user/LLM-derived string value."""
    if not isinstance(raw, str):
        raise ValueError("values must be strings")
    value = raw.strip()
    if not value:
        raise ValueError("values must not be empty")
    if len(value) > cfg.MAX_VALUE_LENGTH:
        raise ValueError("value longer than %d characters" % cfg.MAX_VALUE_LENGTH)
    if _CONTROL_CHARS.search(value):
        raise ValueError("control characters are not allowed")
    if any(ch in value for ch in _MARKUP_CHARS):
        raise ValueError("markup characters are not allowed")
    return value


_RELATED_KEYS = ("topics", "keywords", "alternatives", "broader")
MAX_RELATED_VALUES = 10
MAX_ALTERNATIVES = 5
MAX_BROADER = 3


class FilterClause(BaseModel):
    """One condition: ``field`` <``op``> ``value`` (``value`` is a list for ``in``).

    Accepts either the normalised form ``{"field", "op", "value"}`` or the
    wire form emitted by the LLM: ``{"topic.tag": {"contains": "entropy"}}``.
    A ``subject`` clause may also name catalogue ``topics`` and ``keywords``
    that mean the same thing, and ``alternatives`` (other names or spellings,
    matched like the user's words); a record matching any of them also matches.
    ``broader`` terms are never matched: they are only offered as suggestions
    when nothing matches.
    """

    model_config = ConfigDict(extra="forbid")

    field: str
    op: Operator
    value: Union[str, List[str]]
    topics: List[str] = Field(default_factory=list)
    keywords: List[str] = Field(default_factory=list)
    alternatives: List[str] = Field(default_factory=list)
    broader: List[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _from_wire_format(cls, data: Any) -> Any:
        if not isinstance(data, dict) or "field" in data:
            return data
        if len(data) != 1:
            raise ValueError("a filter must contain exactly one field")
        name, cond = next(iter(data.items()))
        if not isinstance(cond, dict):
            raise ValueError("a filter field must have exactly one operator")
        related = {k: cond[k] for k in _RELATED_KEYS if k in cond}
        ops = {k: v for k, v in cond.items() if k not in _RELATED_KEYS}
        if len(ops) != 1:
            raise ValueError("a filter field must have exactly one operator")
        op, value = next(iter(ops.items()))
        return {"field": name, "op": op, "value": value, **related}

    @field_validator("topics", "keywords", "alternatives", "broader", mode="before")
    @classmethod
    def _clean_related(cls, values: Any, info: Any) -> List[str]:
        if values is None:
            return []
        if not isinstance(values, list):
            raise ValueError("must be a list of strings")
        cap = {"alternatives": MAX_ALTERNATIVES, "broader": MAX_BROADER}.get(info.field_name, MAX_RELATED_VALUES)
        return [_clean_value(v) for v in values[:cap]]

    @model_validator(mode="after")
    def _check_value_shape(self) -> "FilterClause":
        if self.op == "in":
            if not isinstance(self.value, list):
                raise ValueError("'in' requires a list of values")
            if not 1 <= len(self.value) <= cfg.MAX_IN_VALUES:
                raise ValueError("'in' requires 1 to %d values" % cfg.MAX_IN_VALUES)
            self.value = [_clean_value(v) for v in self.value]
        else:
            if isinstance(self.value, list):
                raise ValueError("'%s' requires a single string value" % self.op)
            self.value = _clean_value(self.value)
        return self

    def values(self) -> List[str]:
        """Return the value(s) as a list regardless of operator."""
        return list(self.value) if isinstance(self.value, list) else [self.value]


class DateRange(BaseModel):
    """Inclusive date window, ``YYYY-MM-DD`` strings; either bound may be omitted."""

    model_config = ConfigDict(extra="forbid")

    start: Optional[date] = None
    end: Optional[date] = None

    @field_validator("start", "end", mode="before")
    @classmethod
    def _strict_iso(cls, value: Any) -> Any:
        if value is None:
            return None
        if not isinstance(value, str) or not _DATE_RE.match(value):
            raise ValueError("dates must be YYYY-MM-DD strings")
        return value

    @model_validator(mode="after")
    def _sanity(self) -> "DateRange":
        if self.start is None and self.end is None:
            raise ValueError("dateRange needs a start or an end")
        max_year = date.today().year + cfg.MAX_YEARS_AHEAD
        for name in ("start", "end"):
            bound = getattr(self, name)
            if bound is not None and not cfg.MIN_YEAR <= bound.year <= max_year:
                raise ValueError("%s year must be between %d and %d" % (name, cfg.MIN_YEAR, max_year))
        if self.start and self.end and self.start > self.end:
            raise ValueError("start must not be after end")
        return self


Sort = Literal["relevance", "newest", "oldest", "title"]


class NL2FilterRequest(BaseModel):
    """The validated structured filter produced from a natural-language query."""

    model_config = ConfigDict(extra="forbid")

    collection: str = cfg.DEFAULT_COLLECTION
    filters: List[FilterClause] = Field(default_factory=list)
    logic: Logic = "AND"
    dateRange: Optional[DateRange] = None
    sort: Optional[Sort] = None
    # Set by our own grounding step (whatever the model sends is overwritten):
    # names the user gave that match nothing in the catalogue, shown as "Ignored".
    ignored: List[str] = Field(default_factory=list, max_length=MAX_RELATED_VALUES)

    @model_validator(mode="after")
    def _check_against_allow_list(self) -> "NL2FilterRequest":
        fields = cfg.fields_for(self.collection)
        if not fields:
            raise ValueError("collection '%s' is not allowed" % self.collection[:40])
        if len(self.filters) > cfg.MAX_FILTERS:
            raise ValueError("at most %d filters are allowed" % cfg.MAX_FILTERS)
        if not self.filters and self.dateRange is None:
            raise ValueError("no usable filter was produced")
        for clause in self.filters:
            spec = fields.get(clause.field)
            if spec is None or spec.internal:
                raise ValueError("field '%s' is not allowed" % clause.field[:60])
            if clause.op not in spec.ops:
                raise ValueError("operator '%s' is not allowed on '%s'" % (clause.op, clause.field))
            if (clause.topics or clause.keywords or clause.alternatives or clause.broader) and spec.kind != "any":
                raise ValueError("topics/keywords/alternatives/broader are not allowed on '%s'" % clause.field)
            if spec.values:
                canonical = {k.lower(): k for k in spec.values}
                normalised = []
                for v in clause.values():
                    key = canonical.get(v.lower())
                    if key is None:
                        raise ValueError("value '%s' is not allowed on '%s'" % (v[:40], clause.field))
                    normalised.append(key)
                clause.value = normalised if clause.op == "in" else normalised[0]
        return self


class Refine(BaseModel):
    """Client-side refinements applied on top of the interpreted filter.

    Field names and the sort value are checked against the allow-lists in
    :mod:`app.si.schema_config` by the route (unknown ones answer 422); values
    are cleaned here like any other user-derived string.
    """

    model_config = ConfigDict(extra="forbid")

    facets: Dict[str, List[str]] = Field(default_factory=dict)
    sort: Optional[str] = Field(None, max_length=20, description="relevance | newest | oldest | title")

    @field_validator("facets")
    @classmethod
    def _clean_facets(cls, facets: Dict[str, List[str]]) -> Dict[str, List[str]]:
        if len(facets) > 20:
            raise ValueError("too many facet fields")
        cleaned: Dict[str, List[str]] = {}
        for name, values in facets.items():
            if not isinstance(values, list):
                raise ValueError("facet values must be a list of strings")
            if len(values) > cfg.MAX_REFINE_VALUES:
                raise ValueError("at most %d values per facet field" % cfg.MAX_REFINE_VALUES)
            unique: List[str] = []
            for raw in values:
                value = _clean_value(raw)
                if value not in unique:
                    unique.append(value)
            if unique:
                cleaned[name] = unique
        return cleaned


class NLSearchBody(BaseModel):
    """Public request body for ``POST /search/nl``."""

    query: str = Field(..., min_length=1, max_length=10000)
    page: int = Field(1, ge=1, le=100000)
    size: int = Field(10, ge=1, le=100)
    refine: Optional[Refine] = None
