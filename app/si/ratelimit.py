"""Cross-worker fixed-window counters backed by MongoDB.

One document per (scope, key, window) with an atomic ``$inc`` and a TTL
(``expireAt``) so old windows disappear on their own. Fixed windows allow a
burst of up to 2x the limit across a window boundary; that is acceptable for
abuse protection and keeps the implementation to a single atomic upsert.
"""
import time
from datetime import datetime, timedelta, timezone

from pymongo import ReturnDocument

from app.si import store


def _window(window_s: int):
    now = time.time()
    start = int(now // window_s) * window_s
    expire = datetime.fromtimestamp(start + 2 * window_s, tz=timezone.utc)
    return start, expire


def hit(scope: str, key: str, window_s: int = 60) -> int:
    """Increment and return this window's count. Raises on Mongo errors (callers decide the failure mode)."""
    start, expire = _window(window_s)
    doc = store.col(store.RATE).find_one_and_update(
        {"_id": "%s:%s:%d" % (scope, key, start)},
        {"$inc": {"count": 1}, "$setOnInsert": {"expireAt": expire}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int(doc["count"])


def count(scope: str, key: str, window_s: int = 60) -> int:
    """Return this window's count without incrementing."""
    start, _ = _window(window_s)
    doc = store.col(store.RATE).find_one({"_id": "%s:%s:%d" % (scope, key, start)})
    return int(doc["count"]) if doc else 0
