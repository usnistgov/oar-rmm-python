"""Daily/monthly token and cost budgets (MongoDB-backed, shared across workers)."""
import logging
from datetime import timedelta
from typing import Any, Dict, Optional

from pymongo import ReturnDocument

from app.config import settings
from app.si import store
from app.si.control import Limits

logger = logging.getLogger(__name__)

WARN_FRACTION = 0.8


def estimate_cost_usd(tokens_in: int, tokens_out: int) -> float:
    """Estimate spend from per-million-token prices in settings."""
    return round(
        tokens_in * settings.SI_PRICE_IN_PER_MTOK / 1e6
        + tokens_out * settings.SI_PRICE_OUT_PER_MTOK / 1e6,
        8,
    )


def _keys(now=None):
    now = now or store.utcnow()
    return (
        "day:%s" % now.strftime("%Y-%m-%d"), now + timedelta(days=3),
        "month:%s" % now.strftime("%Y-%m"), now + timedelta(days=40),
    )


def usage_snapshot() -> Dict[str, Dict[str, float]]:
    """Return ``{"day": {...}, "month": {...}}`` of tokens/cost used. Raises on Mongo errors."""
    day_id, _, month_id, _ = _keys()
    out = {}
    for label, _id in (("day", day_id), ("month", month_id)):
        doc = store.col(store.USAGE).find_one({"_id": _id}) or {}
        out[label] = {"tokens": int(doc.get("tokens", 0)), "cost_usd": float(doc.get("cost_usd", 0.0))}
    return out


def exceeded(limits: Limits) -> Optional[str]:
    """Return a reason string when any budget is exhausted, else ``None``."""
    snap = usage_snapshot()
    checks = (
        ("daily_tokens", snap["day"]["tokens"], limits.daily_token_budget),
        ("daily_cost", snap["day"]["cost_usd"], limits.daily_cost_budget_usd),
        ("monthly_tokens", snap["month"]["tokens"], limits.monthly_token_budget),
        ("monthly_cost", snap["month"]["cost_usd"], limits.monthly_cost_budget_usd),
    )
    for name, used, cap in checks:
        if used >= cap:
            return "%s budget exceeded (%.4g/%.4g)" % (name, used, cap)
    return None


def record_usage(tokens: int, cost_usd: float, limits: Limits) -> None:
    """Add spend and emit a one-time warning per period at 80% of any budget."""
    day_id, day_exp, month_id, month_exp = _keys()
    for _id, exp, tok_cap, cost_cap in (
        (day_id, day_exp, limits.daily_token_budget, limits.daily_cost_budget_usd),
        (month_id, month_exp, limits.monthly_token_budget, limits.monthly_cost_budget_usd),
    ):
        doc = store.col(store.USAGE).find_one_and_update(
            {"_id": _id},
            {"$inc": {"tokens": int(tokens), "cost_usd": float(cost_usd)}, "$setOnInsert": {"expireAt": exp}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if doc["tokens"] >= WARN_FRACTION * tok_cap or doc["cost_usd"] >= WARN_FRACTION * cost_cap:
            first = store.col(store.USAGE).update_one(
                {"_id": _id, "warned_80": {"$ne": True}}, {"$set": {"warned_80": True}}
            )
            if first.modified_count:
                logger.warning(
                    "SI budget at >=80%%: period=%s tokens=%d/%d cost_usd=%.4f/%.4f",
                    _id, doc["tokens"], tok_cap, doc["cost_usd"], cost_cap,
                )
