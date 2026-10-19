"""Router for the public natural-language search endpoints.

``POST /search/nl`` always answers like the normal search: any SI problem is
reported in ``nl2filter.fallback`` and results come from full-text search.
``GET /search/nl/status`` lets the frontend hide the SI toggle; it exposes only
``{"enabled": bool}``.
"""
from fastapi import APIRouter, Request, Response

from app.si import clientip, control, service
from app.si.models import NLSearchBody

router = APIRouter(tags=["Natural-language search"])


@router.post("/search/nl/")
@router.post("/search/nl")
def search_nl(request: Request, body: NLSearchBody):
    """Translate a plain-English query into a validated filter and search records.

    The response is the standard record search response plus
    ``nl2filter: {fallback, interpretation}``.
    """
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
