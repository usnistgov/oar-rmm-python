"""Client identification: trusted-proxy aware IP extraction and salted hashing.

Raw IPs are never stored in SI collections or logs; only the keyed hash is.
"""
import hashlib
import hmac
import ipaddress
from typing import Optional

from fastapi import Request

from app.config import settings


def client_ip(request: Request) -> str:
    """Return the client IP.

    ``X-Forwarded-For`` is honoured only for ``SI_TRUSTED_PROXY_HOPS`` hops,
    taking the entry that many positions from the RIGHT (the part our own
    proxies appended); anything further left is client-controlled and ignored.
    Proxies may add their entry as a separate header line, so all lines are
    joined in order before counting from the right.
    """
    hops = int(settings.SI_TRUSTED_PROXY_HOPS)
    if hops > 0:
        forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if len(parts) >= hops:
            return parts[-hops]
    return request.client.host if request.client else "unknown"


def client_key(ip: str) -> str:
    """Identity used for rate limits, lockouts and blocklists.

    IPv4 is used as is. IPv6 collapses to its /64 (the normal per-subscriber
    allocation) so rotating addresses inside one allocation does not create
    new clients; IPv4-mapped IPv6 collapses to the IPv4 address.
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network("%s/64" % addr, strict=False).network_address)
    return str(addr)


def hash_ip(ip: str, salt: Optional[str] = None) -> str:
    """HMAC-SHA256 of ``ip`` keyed by ``IP_HASH_SALT`` (truncated to 32 hex chars).

    Raises ``ValueError`` when no salt is configured: an unkeyed hash of an IP
    can be reversed from a table of all addresses, so it is never produced.
    """
    key = (salt if salt is not None else settings.IP_HASH_SALT.get_secret_value()).encode("utf-8")
    if not key:
        raise ValueError("IP hash salt is not configured")
    return hmac.new(key, ip.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
