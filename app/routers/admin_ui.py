"""Serves the admin console (static HTML/CSS/JS) at ``/admin/ui`` (with or without a trailing slash).

The files carry no data: the page asks for the admin key and sends it as
``X-Admin-Key`` to the authenticated ``/admin`` API; the key is held in
memory only. The files are still gated like the rest of the admin surface
(404 when no admin key is configured or the client is outside
``ADMIN_ALLOWED_CIDRS``). Only the three files below are ever served, so there
is no directory traversal surface.
"""
from pathlib import Path

from fastapi import APIRouter, Depends, Response

from app.si.admin_auth import require_admin_surface

UI_DIR = Path(__file__).resolve().parent.parent / "si" / "ui"

_FILES = {
    "index.html": "text/html; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
}
_CONTENT = {name: (UI_DIR / name).read_bytes() for name in _FILES}

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}

router = APIRouter(dependencies=[Depends(require_admin_surface)], include_in_schema=False)
# Mounted at the parent (/admin): when the page is opened without a trailing
# slash, the browser resolves the relative "app.css"/"app.js" there.
parent_router = APIRouter(dependencies=[Depends(require_admin_surface)], include_in_schema=False)


def _file(name: str) -> Response:
    return Response(content=_CONTENT[name], media_type=_FILES[name], headers=SECURITY_HEADERS)


# The bare path serves the page instead of redirecting to "ui/": proxies that
# strip trailing slashes would otherwise turn that redirect into a loop.
@router.get("")
@router.get("/")
def index():
    return _file("index.html")


@router.get("/app.css")
@parent_router.get("/app.css")
def stylesheet():
    return _file("app.css")


@router.get("/app.js")
@parent_router.get("/app.js")
def script():
    return _file("app.js")
