"""Client blocklist keyed by salted IP hash, optional expiry."""
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.si import store


def is_blocked(client_ip_hash: str) -> Optional[Dict[str, Any]]:
    """Return the blocklist entry if active, else ``None``. Raises on Mongo errors."""
    now = store.utcnow()
    return store.col(store.BLOCKLIST).find_one({
        "client_ip_hash": client_ip_hash,
        "$or": [{"expires_at": {"$exists": False}}, {"expires_at": None}, {"expires_at": {"$gt": now}}],
    })


def add(client_ip_hash: str, reason: str, created_by: str, expires_at: Optional[datetime] = None) -> Dict[str, Any]:
    """Insert or replace an entry; returns the stored document (without ``_id``)."""
    doc: Dict[str, Any] = {
        "client_ip_hash": client_ip_hash, "reason": reason,
        "created_by": created_by, "created_at": store.utcnow(),
    }
    if expires_at is not None:
        doc["expires_at"] = expires_at
    store.col(store.BLOCKLIST).replace_one({"client_ip_hash": client_ip_hash}, doc, upsert=True)
    return doc


def remove(client_ip_hash: str) -> Optional[Dict[str, Any]]:
    """Delete an entry; returns the removed document or ``None``."""
    return store.col(store.BLOCKLIST).find_one_and_delete({"client_ip_hash": client_ip_hash})


def list_entries(limit: int = 200) -> List[Dict[str, Any]]:
    """List active entries, newest first."""
    now = store.utcnow()
    cur = store.col(store.BLOCKLIST).find(
        {"$or": [{"expires_at": {"$exists": False}}, {"expires_at": None}, {"expires_at": {"$gt": now}}]},
        {"_id": 0},
    ).sort("created_at", -1).limit(limit)
    return list(cur)
