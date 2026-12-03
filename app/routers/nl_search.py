"""Router for the public natural-language search endpoints.

``POST /search/nl`` always answers like the normal search: any SI problem is
reported in ``nl2filter.fallback`` and results come from full-text search.
``GET /search/nl/status`` lets the frontend hide the SI toggle; it exposes only
``{"enabled": bool}``.
"""
from fastapi import APIRouter, HTTPException, Request, Response

from app.si import clientip, control, schema_config, service
from app.si.models import NLSearchBody

router = APIRouter(tags=["Natural-language search"])


def _check_refine(body: NLSearchBody) -> None:
    """Reject refinements outside the allow-lists with 422 (nothing is ever passed through raw)."""
    refine = body.refine
    if refine is None:
        return
    unknown = sorted(name for name in refine.facets if name not in schema_config.REFINE_FACET_FIELDS)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail="Unsupported refine.facets field(s): %s. Allowed: %s"
            % (", ".join(n[:60] for n in unknown[:5]), ", ".join(schema_config.REFINE_FACET_FIELDS)),
        )
    if refine.sort is not None and refine.sort not in schema_config.SORTS:
        raise HTTPException(
            status_code=422,
            detail="Unsupported refine.sort. Allowed: %s" % ", ".join(schema_config.SORTS),
        )


@router.post("/search/nl/")
@router.post("/search/nl")
def search_nl(request: Request, body: NLSearchBody):
    """Translate a plain-English query into a validated filter and search records.

    The response is the standard record search response with server-computed
    ``Facets`` (full matched set, exclude-self) plus
    ``nl2filter: {fallback, interpretation, filterId}``. ``refine`` applies facet
    selections and a sort on top of the interpretation without re-asking the model.
    """
    _check_refine(body)
    try:
        ip_hash = clientip.hash_ip(clientip.client_key(clientip.client_ip(request)))
    except ValueError:
        ip_hash = ""  # no salt configured: SI is off and nothing client-identifying is kept
    return service.handle(body, ip_hash, request.headers.get("user-agent", ""))


@router.get("/search/nl/status")
def search_nl_status(response: Response):
    """Report whether natural-language search is currently available."""
    response.headers["Cache-Control"] = "public, max-age=30"
    return {"enabled": control.is_enabled()}
