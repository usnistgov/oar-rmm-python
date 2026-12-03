"""MongoDB access for SI's own collections.

SI uses its own client with short timeouts (``SI_MONGO_URI`` if set, else the
read/write user ``MONGO_RW_USER`` from remote config, else the main URI) so that an unreachable database makes the fail-safe
paths (kill switch reads, rate limits, logging) fail in ~2 s rather than the
driver's default 30 s. Tests inject a mongomock database via :func:`set_db`.
"""
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote_plus

from pymongo import ASCENDING, MongoClient
from pymongo.errors import PyMongoError

from app.config import settings

logger = logging.getLogger(__name__)

CONTROL = "si_control"
QUERY_LOG = "si_query_log"
AUDIT = "si_admin_audit"
BLOCKLIST = "si_blocklist"
RATE = "si_rate_limit"
USAGE = "si_usage"
BREAKER = "si_breaker_buckets"
CACHE = "si_translation_cache"

_lock = threading.Lock()
_client: Optional[MongoClient] = None
_db_override: Any = None
_indexes_ready = False


def utcnow() -> datetime:
    """Timezone-aware UTC now (naive datetimes round-trip ambiguously in Mongo)."""
    return datetime.now(timezone.utc)


def iso_utc(value: datetime) -> str:
    """ISO-8601 string that always carries a UTC offset (Mongo returns naive UTC)."""
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value).isoformat()


def set_db(db: Any) -> None:
    """Inject a database (tests); pass ``None`` to restore the real one."""
    global _db_override, _indexes_ready
    _db_override = db
    _indexes_ready = False


def _si_uri() -> str:
    """SI needs write access: explicit override, else the read/write user, else the main URI."""
    if settings.SI_MONGO_URI:
        return settings.SI_MONGO_URI
    if settings.MONGO_RW_USER and settings.MONGO_RW_PASSWORD:
        user = quote_plus(settings.MONGO_RW_USER)
        password = quote_plus(settings.MONGO_RW_PASSWORD)
        return f"mongodb://{user}:{password}@{settings.MONGO_HOST}:{settings.MONGO_PORT}/{settings.DB_NAME}"
    return settings.MONGO_URI


def get_db() -> Any:
    """Return the SI database handle (lazy; creating the client never connects)."""
    global _client
    if _db_override is not None:
        return _db_override
    with _lock:
        if _client is None:
            _client = MongoClient(
                _si_uri(),
                serverSelectionTimeoutMS=2000,
                connectTimeoutMS=2000,
                socketTimeoutMS=5000,
                appname="rmm-si",
            )
    return _client[settings.SI_DB_NAME or settings.DB_NAME]


def col(name: str) -> Any:
    """Return one of SI's collections."""
    return get_db()[name]


def ensure_indexes() -> bool:
    """Create SI indexes (idempotent, best-effort). Returns True when all succeed."""
    global _indexes_ready
    if _indexes_ready:
        return True
    ok = True
    retention = int(settings.SI_LOG_RETENTION_DAYS) * 86400
    specs = [
        (QUERY_LOG, [("timestamp", ASCENDING)], {"expireAfterSeconds": retention}),
        (QUERY_LOG, [("client_ip_hash", ASCENDING)], {}),
        (QUERY_LOG, [("fallback", ASCENDING)], {}),
        (RATE, [("expireAt", ASCENDING)], {"expireAfterSeconds": 0}),
        (USAGE, [("expireAt", ASCENDING)], {"expireAfterSeconds": 0}),
        (BREAKER, [("expireAt", ASCENDING)], {"expireAfterSeconds": 0}),
        (CACHE, [("expireAt", ASCENDING)], {"expireAfterSeconds": 0}),
        (BLOCKLIST, [("client_ip_hash", ASCENDING)], {"unique": True}),
        (BLOCKLIST, [("expires_at", ASCENDING)], {"expireAfterSeconds": 0}),
        (AUDIT, [("timestamp", ASCENDING)], {}),
    ]
    for name, keys, opts in specs:
        try:
            col(name).create_index(keys, **opts)
        except PyMongoError as exc:
            if name == QUERY_LOG and keys[0][0] == "timestamp":
                # Retention changed since the index was created: update it in place.
                try:
                    get_db().command(
                        "collMod", QUERY_LOG,
                        index={"keyPattern": {"timestamp": 1}, "expireAfterSeconds": retention},
                    )
                    continue
                except PyMongoError:
                    pass
            ok = False
            logger.warning("SI index creation failed on %s: %s", name, type(exc).__name__)
        except Exception as exc:  # mongomock gaps must not break startup
            ok = False
            logger.warning("SI index creation failed on %s: %s", name, type(exc).__name__)
    _indexes_ready = ok
    return ok
