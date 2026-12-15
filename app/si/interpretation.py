"""Human-readable rendering of a VALIDATED filter (never raw LLM text)."""
from typing import Any, Dict, List, Optional

from app.si import schema_config as cfg
from app.si import vocabulary
from app.si.models import NL2FilterRequest

EN_DASH = "\u2013"


def _years(flt: NL2FilterRequest) -> Dict[str, str]:
    start, end = flt.dateRange.start, flt.dateRange.end
    year_aligned = (start is None or (start.month, start.day) == (1, 1)) and (
        end is None or (end.month, end.day) == (12, 31)
    )
    if year_aligned:
        if start and end:
            value = str(start.year) if start.year == end.year else "%d %s %d" % (start.year, EN_DASH, end.year)
        elif start:
            value = "%d %s present" % (start.year, EN_DASH)
        else:
            value = "up to %d" % end.year
        return {"label": "Years", "value": value}
    return {
        "label": "Dates",
        "value": "%s %s %s" % (start.isoformat() if start else "…", EN_DASH, end.isoformat() if end else "…"),
    }


def render_interpretation(flt: NL2FilterRequest, ignored: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Return ``[{"label", "value"}, ...]`` describing how the query was understood.

    ``ignored`` lists subjects that were dropped because no record matches them.
    """
    fields = cfg.fields_for(flt.collection)
    out: List[Dict[str, Any]] = []
    for clause in flt.filters:
        spec = fields[clause.field]
        if spec.kind == "collection":
            vocab = vocabulary.get()
            names = [vocabulary.collection_title(v, vocab) for v in clause.values()]
        else:
            names = [spec.values.get(v, v) if spec.values else v for v in clause.values()]
        out.append({"label": spec.label, "value": ", ".join(names)})
        if clause.topics:
            out.append({"label": "Also matching topics", "value": ", ".join(clause.topics)})
        if clause.keywords:
            out.append({"label": "Also matching keywords", "value": ", ".join(clause.keywords)})
        if clause.alternatives:
            out.append({"label": "Also searched as", "value": ", ".join(clause.alternatives)})
    if flt.logic == "OR" and len(flt.filters) > 1:
        out.append({"label": "Match", "value": "any of the above"})
    if flt.dateRange is not None:
        out.append(_years(flt))
    if ignored:
        out.append({"label": "Ignored (no matching records)", "value": ", ".join(ignored)})
    if flt.sort in cfg.SORT_LABELS:
        out.append({"label": "Sorted by", "value": cfg.SORT_LABELS[flt.sort]})
    return out
