"""Audit trail for admin actions (``si_admin_audit``).

If the audit insert fails the action is NOT rolled back (an emergency disable
must never be blocked by a logging problem), but the full audit record is
emitted as an ERROR JSON log line so it can be recovered.
"""
import json
import logging
from typing import Any, Dict, Optional

from app.si import store

logger = logging.getLogger("app.si.audit")


def record(actor: str, action: str, source_ip: str, old: Any = None, new: Any = None,
           extra: Optional[Dict[str, Any]] = None) -> bool:
    """Write one audit entry; returns False when the database write failed."""
    entry = {
        "timestamp": store.utcnow(), "who": actor, "action": action,
        "source_ip": source_ip, "old": old, "new": new,
    }
    if extra:
        entry["extra"] = extra
    try:
        store.col(store.AUDIT).insert_one(dict(entry))
        logger.info(json.dumps({"event": "si_admin_action", "who": actor, "action": action}, default=str))
        return True
    except Exception as exc:
        logger.error(json.dumps(
            {"event": "si_admin_audit_write_failed", "error_class": type(exc).__name__, "entry": entry},
            default=str,
        ))
        return False
