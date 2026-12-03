"""Deterministic provider for tests and local development (no network).

A small rule-based parser covers the common phrasings. Marker tokens let tests
force failure modes: ``FAKE_ERROR``, ``FAKE_TIMEOUT``, ``FAKE_BADJSON``,
``FAKE_INJECT`` (off-schema operator), ``FAKE_EMPTY`` (zero-result filter).
"""
import json
import re
import time
from typing import Any, Dict, List

from app.si.providers.base import ProviderError, ProviderResult

_YEAR_RANGE = re.compile(r"\b(?:from|between)\s+(\d{4})\s+(?:to|and|-)\s+(\d{4})\b", re.I)
_SINCE = re.compile(r"\b(?:since|after)\s+(\d{4})\b", re.I)
_BEFORE = re.compile(r"\bbefore\s+(\d{4})\b", re.I)
_ABOUT = re.compile(r"\babout\s+([a-z][a-z \-]*?)(?=\s+(?:from|since|before|after|between|by|written)\b|$)", re.I)
_BY = re.compile(r"\bby\s+(?:either\s+)?(.+?)(?=\s+(?:from|since|before|after|between)\b|$)", re.I)


class FakeProvider:
    name = "fake"
    model = "fake-1"

    def __init__(self, sleep_s: float = 0.0):
        self.calls: List[str] = []
        self._sleep_s = sleep_s

    def translate(self, query: str, context: Dict[str, Any]) -> ProviderResult:
        started = time.monotonic()
        self.calls.append(query)
        if self._sleep_s:
            time.sleep(self._sleep_s)
        if "FAKE_ERROR" in query:
            raise ProviderError("simulated provider failure")
        if "FAKE_TIMEOUT" in query:
            time.sleep(float(context.get("timeout_s", 8.0)) + 1)
        if "FAKE_BADJSON" in query:
            text = "Sure! here is your filter: {not json"
        elif "FAKE_INJECT" in query:
            text = json.dumps({"collection": "records", "filters": [{"title": {"$where": "sleep(1000)"}}]})
        elif "FAKE_EMPTY" in query:
            text = json.dumps({"collection": "records", "filters": [{"title": {"contains": "zzzqqqxnomatch"}}]})
        else:
            text = json.dumps(self._parse(query))
        return ProviderResult(
            text=text,
            tokens_in=max(1, len(context.get("system_prompt", "")) // 4 + len(query) // 4),
            tokens_out=max(1, len(text) // 4),
            latency_ms=int((time.monotonic() - started) * 1000),
            provider=self.name,
            model=self.model,
        )

    @staticmethod
    def _parse(query: str) -> Dict[str, Any]:
        filters: List[Dict[str, Any]] = []
        lowered = query.lower()
        about = _ABOUT.search(query)
        if about:
            filters.append({"subject": {"contains": about.group(1).strip()}})
        types = []
        if re.search(r"\b(datasets?|data)\b", lowered):
            types.append("DataPublication")
        if re.search(r"\b(code|software)\b", lowered):
            types.append("SoftwarePublication")
        if types:
            filters.append({"@type": {"in": types}})
        by = _BY.search(query)
        if by:
            names = [n.strip() for n in re.split(r"\s+or\s+|,\s*|\s+and\s+", by.group(1)) if n.strip()]
            if names:
                filters.append({"contactPoint.fn": {"in": names}})
        if not filters:
            filters.append({"title": {"contains": query.strip()[:100]}})
        out: Dict[str, Any] = {"collection": "records", "filters": filters, "logic": "AND"}
        if re.search(r"\b(most recent|newest|latest)\b", lowered):
            out["sort"] = "newest"
        elif re.search(r"\b(oldest|earliest)\b", lowered):
            out["sort"] = "oldest"
        elif re.search(r"\b(alphabetical|alphabetically|by title)\b", lowered):
            out["sort"] = "title"
        rng = _YEAR_RANGE.search(query)
        if rng:
            out["dateRange"] = {"start": "%s-01-01" % rng.group(1), "end": "%s-12-31" % rng.group(2)}
        elif _SINCE.search(query):
            out["dateRange"] = {"start": "%s-01-01" % _SINCE.search(query).group(1)}
        elif _BEFORE.search(query):
            out["dateRange"] = {"end": "%d-12-31" % (int(_BEFORE.search(query).group(1)) - 1)}
        return out
