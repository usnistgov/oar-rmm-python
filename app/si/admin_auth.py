"""Authentication for the private ``/admin/si`` API.

Every admin route depends on :func:`require_admin` and receives an
:class:`AdminIdentity`. To move to JWT/NIST SSO later, replace the body of
:func:`require_admin` (and nothing else): routes only consume the identity.

Behaviour, fail closed throughout:

- No admin keys configured  -> every admin route answers 404 (looks absent).
- Client outside ``ADMIN_ALLOWED_CIDRS`` (when set) -> 404.
- Missing key, wrong key and locked-out client all return the same 401.
- Keys are configured as ``name=<sha256 hex of the key>`` pairs, compared with
  ``secrets.compare_digest`` against every configured key (no early exit).
- Past ``ADMIN_MAX_FAILED_AUTH`` failures within ``ADMIN_LOCKOUT_MINUTES`` the
  source (IPv4 address or IPv6 /64) is locked out. There is deliberately no
  sleep on failure: sleeping would tie up worker threads shared with the
  public API.
- If the counters cannot be read (MongoDB down) the request is refused (503).
"""
import hashlib
import ipaddress
import logging
import re
import secrets
from dataclasses import dataclass
from typing import Dict, List

from fastapi import HTTPException, Request, Response, Security
from fastapi.security import APIKeyHeader

from app.config import settings
from app.si import clientip, ratelimit

logger = logging.getLogger("app.si.admin")

api_key_header = APIKeyHeader(name="X-Admin-Key", auto_error=False)

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class AdminIdentity:
    """Who is calling and from where (used for the audit trail)."""

    name: str
    source_ip: str


def hash_key(key: str) -> str:
    """SHA-256 hex digest used to store admin keys (``echo -n KEY | shasum -a 256``)."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def configured_keys() -> Dict[str, str]:
    """Parse ``ADMIN_KEYS`` into ``{name: sha256hex}``; malformed entries are skipped."""
    keys: Dict[str, str] = {}
    for item in settings.ADMIN_KEYS.get_secret_value().split(","):
        name, sep, digest = item.strip().partition("=")
        name, digest = name.strip(), digest.strip().lower()
        if sep and name and _HEX64.match(digest):
            keys[name] = digest
    return keys


def _allowed_networks() -> List:
    nets = []
    for part in settings.ADMIN_ALLOWED_CIDRS.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.error("Ignoring invalid ADMIN_ALLOWED_CIDRS entry")
    return nets


def _ip_allowed(ip: str) -> bool:
    if not settings.ADMIN_ALLOWED_CIDRS.strip():
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in _allowed_networks())


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=401, detail="Unauthorized", headers={"Cache-Control": "no-store"})


def _match_key(provided: str, keys: Dict[str, str]):
    """Return the matching key name or ``None``, comparing against every key."""
    digest = hash_key(provided or "")
    matched = None
    for name, stored in keys.items():
        if secrets.compare_digest(digest, stored):
            matched = name
    return matched


def _gate(request: Request):
    """Fail-closed checks shared by the API and the UI shell.

    Returns ``(keys, client_ip)``; raises 404 when no admin key is configured
    or the client is outside ``ADMIN_ALLOWED_CIDRS``.
    """
    keys = configured_keys()
    if not keys:
        raise HTTPException(status_code=404, detail="Not Found")
    ip = clientip.client_ip(request)
    if not _ip_allowed(ip):
        raise HTTPException(status_code=404, detail="Not Found")
    return keys, ip


def require_admin_surface(request: Request) -> None:
    """Gate for the static admin UI files (no key: they carry no data).

    The key is entered in the page and sent as ``X-Admin-Key`` on API calls.
    """
    _gate(request)


def require_admin(request: Request, response: Response, api_key: str = Security(api_key_header)) -> AdminIdentity:
    """FastAPI dependency: authenticate an admin request or raise."""
    keys, ip = _gate(request)
    response.headers["Cache-Control"] = "no-store"

    window = int(settings.ADMIN_LOCKOUT_MINUTES) * 60
    ip_key = clientip.hash_ip(clientip.client_key(ip), salt="admin")
    try:
        failures = ratelimit.count("admin_fail", ip_key, window)
        if failures >= int(settings.ADMIN_MAX_FAILED_AUTH):
            raise _unauthorized()

        name = _match_key(api_key, keys)
        if name is None:
            ratelimit.hit("admin_fail", ip_key, window)
            logger.warning("admin auth failed")
            raise _unauthorized()

        if ratelimit.hit("admin_calls", name, 60) > int(settings.ADMIN_RATE_LIMIT_PER_MIN):
            raise HTTPException(status_code=429, detail="Too Many Requests")
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("admin auth backend unavailable: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Service Unavailable")
    return AdminIdentity(name=name, source_ip=ip)
