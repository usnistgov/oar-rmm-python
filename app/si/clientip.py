"""Client identification: trusted-proxy aware IP extraction and salted hashing.

Raw IPs are never stored in SI collections or logs; only the keyed hash is.
"""
import hashlib
import hmac
from typing import Optional

from fastapi import Request

from app.config import settings


def client_ip(request: Request) -> str:
    """Return the client IP.

    ``X-Forwarded-For`` is honoured only for ``SI_TRUSTED_PROXY_HOPS`` hops,
    taking the entry that many positions from the RIGHT (the part our own
    proxies appended); anything further left is client-controlled and ignored.
    """
    hops = int(settings.SI_TRUSTED_PROXY_HOPS)
    if hops > 0:
        forwarded = request.headers.get("x-forwarded-for", "")
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if len(parts) >= hops:
            return parts[-hops]
    return request.client.host if request.client else "unknown"


def hash_ip(ip: str, salt: Optional[str] = None) -> str:
    """HMAC-SHA256 of ``ip`` keyed by ``IP_HASH_SALT`` (truncated to 32 hex chars)."""
    key = (salt if salt is not None else settings.IP_HASH_SALT.get_secret_value()).encode("utf-8")
    return hmac.new(key, ip.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
