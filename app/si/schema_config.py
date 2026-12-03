"""Single source of truth for what natural-language filters may reference.

Adding a searchable field is a one-line change to ``COLLECTIONS`` below: the
validator, query builder, interpretation renderer and LLM prompt are all
driven from it.

Field ``kind`` selects how a condition is compiled:

- ``scalar``   plain/array-of-scalar field        -> ``{path: ...}``
- ``subarray`` array of sub-documents (``topic``) -> ``{parent: {$elemMatch: {child: ...}}}``
- ``any``      virtual field: matches if ANY of ``paths`` (other fields of the same
               collection) matches -> ``{$or: [...]}``
"""
from typing import Dict, List, Optional

MAX_FILTERS = 8            # conditions per request
MAX_IN_VALUES = 10         # values per ``in``
MAX_VALUE_LENGTH = 200     # characters per value
MIN_YEAR = 1900
MAX_YEARS_AHEAD = 1        # dateRange.end may be at most this many years in the future

OPERATORS = ("contains", "equals", "in")
LOGIC = ("AND", "OR")

# Allow-lists for refinement (facet clicks) and sorting. Clients never name raw fields.
REFINE_FACET_FIELDS = ("topic.tag", "@type", "components.@type", "contactPoint.fn", "keyword")
MAX_REFINE_VALUES = 50          # selected values per facet field
SORTS = ("relevance", "newest", "oldest", "title")
SORT_LABELS = {"newest": "Most recent", "oldest": "Oldest first", "title": "Title (A\u2013Z)"}


class FieldSpec:
    """Describes one queryable field."""

    def __init__(
        self,
        label: str,
        ops: List[str],
        kind: str = "scalar",
        parent: Optional[str] = None,
        child: Optional[str] = None,
        values: Optional[Dict[str, str]] = None,
        description: str = "",
        paths: Optional[List[str]] = None,
    ):
        self.label = label
        self.ops = tuple(ops)
        self.kind = kind
        self.parent = parent
        self.child = child
        # Closed vocabulary: stored value -> friendly name. None means free text.
        self.values = values
        self.description = description
        self.paths = tuple(paths or ())


_ALL_OPS = ["contains", "equals", "in"]

COLLECTIONS: Dict[str, Dict[str, FieldSpec]] = {
    "records": {
        "subject": FieldSpec(
            "Topic", ["contains"], kind="any",
            paths=["title", "description", "keyword", "topic.tag"],
            description="what the record is about: matches its title, description, keywords or research topics",
        ),
        "topic.tag": FieldSpec(
            "Topic", _ALL_OPS, kind="subarray", parent="topic", child="tag",
            description="official NIST research-topic label (a fixed vocabulary; use only when the user asks for a topic or theme by name)",
        ),
        "keyword": FieldSpec("Keyword", _ALL_OPS, description="author-supplied keyword"),
        "title": FieldSpec("Title", ["contains", "equals"], description="words in the title"),
        "description": FieldSpec(
            "Description", ["contains"], description="words in the abstract/description"
        ),
        "@type": FieldSpec(
            "Type", ["contains", "in"],
            values={
                "DataPublication": "Datasets",
                "SoftwarePublication": "Software",
                "SRD": "Standard Reference Data",
                "PublicDataResource": "Public data resources",
            },
            description="kind of resource",
        ),
        "contactPoint.fn": FieldSpec(
            "Author", ["equals", "in", "contains"],
            description="full name of the author / contact person",
        ),
    },
}

# Which stored field a dateRange applies to, per collection. ``modified`` is the
# only date every record carries; values are ISO-8601 strings.
DATE_FIELDS: Dict[str, str] = {"records": "modified"}

DEFAULT_COLLECTION = "records"


def collection_names() -> List[str]:
    """Return the allowed collection names."""
    return list(COLLECTIONS)


def fields_for(collection: str) -> Dict[str, FieldSpec]:
    """Return the field allow-list for a collection (empty if unknown)."""
    return COLLECTIONS.get(collection, {})


def describe_schema() -> str:
    """Render the allow-list as plain text for the LLM system prompt."""
    lines: List[str] = []
    for collection, fields in COLLECTIONS.items():
        lines.append("collection: %s" % collection)
        for name, spec in fields.items():
            extra = ""
            if spec.values:
                extra = " Allowed values: %s." % ", ".join(spec.values)
            lines.append(
                "- %s (%s): operators %s.%s" % (
                    name, spec.description or spec.label, "/".join(spec.ops), extra,
                )
            )
    return "\n".join(lines)
