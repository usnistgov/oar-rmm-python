"""Catalogue vocabulary (topics, keywords, resource types) used to ground the LLM prompt.

Built from the records collection itself, so the model only ever sees values
that actually occur. It is cached in-process and refreshed in a background
thread: a request never waits for (or fails because of) a vocabulary load; an
empty vocabulary just means the prompt carries no lists.
"""
import logging
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

REFRESH_INTERVAL_S = 3600.0
RETRY_INTERVAL_S = 60.0
MAX_TERM_LENGTH = 100
MAX_KEYWORD_CANDIDATES = 40
MAX_SUBJECT_TOPICS = 5
MAX_SUBJECT_KEYWORDS = 10

_TOKEN = re.compile(r"[a-z0-9]+")
_COLON = re.compile(r"\s*:\s*")
_SPACES = re.compile(r"\s+")
_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f{}<>]")
_STOPWORDS = frozenset("""
a about all an and any are as at be by data dataset datasets find for from get give has have i in into is it
its latest me most my new newest of on or our records record recent related resources show some than that the
their them these this those to using want was were what which with without
""".split())


@dataclass
class Vocabulary:
    """What the catalogue contains. ``topics`` maps a lower-cased key to its display form."""

    topics: Dict[str, str] = field(default_factory=dict)
    topic_counts: Dict[str, int] = field(default_factory=dict)
    keywords: Dict[str, int] = field(default_factory=dict)
    types: Dict[str, int] = field(default_factory=dict)
    # Collection id -> {"title": ..., "count": ...}
    collections: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    _keyword_tokens: Dict[str, List[str]] = field(default_factory=dict, repr=False)
    _topic_prefixes: Dict[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._keyword_tokens = {k: tokens(k) for k in self.keywords}
        # Every level of a topic path ("Physics", "Physics: Optics") is selectable on its own.
        for display in self.topics.values():
            parts = display.split(": ")
            for depth in range(1, len(parts) + 1):
                prefix = ": ".join(parts[:depth])
                self._topic_prefixes.setdefault(prefix.lower(), prefix)


def tokens(text: str) -> List[str]:
    return _TOKEN.findall((text or "").lower())


def _clean(term: Any) -> Optional[str]:
    if not isinstance(term, str):
        return None
    value = _SPACES.sub(" ", term).strip()
    if not value or len(value) > MAX_TERM_LENGTH or _UNSAFE.search(value):
        return None
    return value


def normalize_topic(tag: Any) -> Optional[str]:
    """``"Physics:Atomic"`` and ``"Physics : Atomic"`` both become ``"Physics: Atomic"``."""
    value = _clean(tag)
    return _COLON.sub(": ", value) if value else None


def split_keywords(raw: Any) -> List[str]:
    """One stored keyword value may hold several keywords joined by ``;``."""
    out = []
    for part in str(raw or "").split(";"):
        value = _clean(part)
        if value:
            out.append(value.lower())
    return out


def _strip_namespace(value: str) -> str:
    return value.split(":", 1)[-1]


def build(docs: Iterable[Dict[str, Any]]) -> Vocabulary:
    """Count each record's distinct topics (``topic.tag`` and ``theme``), keywords and types."""
    topics: Dict[str, str] = {}
    topic_counts: Counter = Counter()
    keywords: Counter = Counter()
    types: Counter = Counter()
    collections: Dict[str, Dict[str, Any]] = {}
    for doc in docs:
        tags = [t.get("tag") for t in doc.get("topic") or [] if isinstance(t, dict)]
        tags += list(doc.get("theme") or [])
        seen = set()
        for tag in tags:
            display = normalize_topic(tag)
            if display:
                key = display.lower()
                topics.setdefault(key, display)
                seen.add(key)
        topic_counts.update(seen)
        keywords.update({k for raw in doc.get("keyword") or [] for k in split_keywords(raw)})
        types.update({_strip_namespace(t) for t in doc.get("@type") or [] if isinstance(t, str)})
        # A collection can appear under several titles across records ("CHIPS METIS Data",
        # "CHIPS Metrology Data"); every one of them must lead to the same id.
        counted = set()
        for parent in doc.get("isPartOf") or []:
            if not isinstance(parent, dict):
                continue
            cid, title = _clean(parent.get("@id")), _clean(parent.get("title"))
            if not cid:
                continue
            entry = collections.setdefault(cid, {"title": title or cid, "titles": [], "count": 0})
            if title and title not in entry["titles"]:
                entry["titles"].append(title)
            if cid not in counted:
                counted.add(cid)
                entry["count"] += 1
    return Vocabulary(topics=topics, topic_counts=dict(topic_counts), keywords=dict(keywords), types=dict(types),
                      collections=collections)


# --- cached instance -------------------------------------------------------

_lock = threading.Lock()
_current = Vocabulary()
_loaded_at = 0.0
_failed_at = 0.0
_refreshing = False
_override: Optional[Vocabulary] = None


def set_vocabulary(vocab: Optional[Vocabulary]) -> None:
    """Pin a vocabulary (tests); ``None`` returns to loading from the database."""
    global _override
    _override = vocab


def _load_from_db() -> Vocabulary:
    from app.crud.record import record_crud

    projection = {"_id": 0, "keyword": 1, "topic.tag": 1, "theme": 1, "@type": 1, "isPartOf.@id": 1, "isPartOf.title": 1}
    return build(record_crud.collection.find({}, projection))


def refresh() -> bool:
    """Reload from the database now. Returns False (keeping the old copy) on failure."""
    global _current, _loaded_at, _failed_at, _refreshing
    try:
        vocab = _load_from_db()
    except Exception as exc:
        logger.warning("SI vocabulary load failed: %s", type(exc).__name__)
        with _lock:
            _failed_at, _refreshing = time.monotonic(), False
        return False
    with _lock:
        _current, _loaded_at, _refreshing = vocab, time.monotonic(), False
    logger.info("SI vocabulary loaded: %d topics, %d keywords", len(vocab.topics), len(vocab.keywords))
    return True


def refresh_in_background() -> None:
    global _refreshing
    with _lock:
        if _refreshing:
            return
        _refreshing = True
    threading.Thread(target=refresh, name="si-vocabulary", daemon=True).start()


def get() -> Vocabulary:
    """Current vocabulary, never blocking; schedules a refresh when stale."""
    if _override is not None:
        return _override
    now = time.monotonic()
    stale = (now - _loaded_at > REFRESH_INTERVAL_S) if _loaded_at else True
    if stale and now - _failed_at > RETRY_INTERVAL_S:
        refresh_in_background()
    return _current


# --- prompt helpers ----------------------------------------------------------

def _related(word: str, other: str) -> bool:
    """Same token, or one a prefix of the other for longer words (plurals, stems)."""
    if word == other:
        return True
    return len(word) >= 4 and len(other) >= 4 and (other.startswith(word) or word.startswith(other))


def keyword_candidates(query: str, vocab: Vocabulary, limit: int = MAX_KEYWORD_CANDIDATES) -> List[str]:
    """Catalogue keywords sharing a word with ``query``: most shared words first, then most used."""
    words = [w for w in tokens(query) if w not in _STOPWORDS and not w.isdigit()]
    if not words:
        return []
    scored = []
    for keyword, kw_tokens in vocab._keyword_tokens.items():
        score = sum(1 for w in words if any(_related(w, t) for t in kw_tokens))
        if score:
            scored.append((-score, -vocab.keywords[keyword], keyword))
    scored.sort()
    return [k for _, _, k in scored[:limit]]


def render_topics(vocab: Vocabulary) -> str:
    """One line per top-level topic: ``Materials: Metals | Polymers | ...``."""
    groups: Dict[str, List[str]] = {}
    for display in sorted(vocab.topics.values(), key=str.lower):
        parent, _, child = display.partition(": ")
        children = groups.setdefault(parent, [])
        if child:
            children.append(child)
    lines = []
    for parent, children in groups.items():
        lines.append("%s: %s" % (parent, " | ".join(children)) if children else parent)
    return "\n".join(lines) or "(not available)"


def render_types(vocab: Vocabulary) -> str:
    if not vocab.types:
        return "(not available)"
    return ", ".join("%s (%d)" % (t, n) for t, n in sorted(vocab.types.items(), key=lambda i: -i[1]))


MAX_PROMPT_COLLECTIONS = 100


def render_collections(vocab: Vocabulary) -> str:
    """One collection per line, largest first: ``"Title" (N records)``."""
    ranked = sorted(vocab.collections.values(), key=lambda e: (-e["count"], e["title"].lower()))
    lines = []
    for e in ranked[:MAX_PROMPT_COLLECTIONS]:
        others = [t for t in e.get("titles", []) if t != e["title"]]
        also = " (also titled %s)" % ", ".join('"%s"' % t for t in others) if others else ""
        lines.append('"%s" (%d records)%s' % (e["title"], e["count"], also))
    return "\n".join(lines) or "(none)"


_GENERIC_COLLECTION_WORDS = frozenset("data dataset datasets collection collections science program the of and nist".split())


def _distinctive(text: str) -> set:
    return {t for t in tokens(text) if t not in _GENERIC_COLLECTION_WORDS and len(t) > 2}


def collection_ids(names: List[str], vocab: Vocabulary) -> List[str]:
    """Map collection names the model gave to the ids the catalogue really has.

    Exact (case-insensitive) id or title first, any of a collection's titles.
    Otherwise a collection is chosen only if it is the ONLY one sharing a
    distinctive word with the name ("CHIPS Metrology Data" -> the CHIPS
    collection); ambiguous or unknown names map to nothing.
    """
    by_key: Dict[str, str] = {}
    words: Dict[str, set] = {}
    for cid, entry in vocab.collections.items():
        by_key.setdefault(cid.lower(), cid)
        for title in [entry["title"]] + entry.get("titles", []):
            by_key.setdefault(title.lower(), cid)
            words.setdefault(cid, set()).update(_distinctive(title))
    out: List[str] = []
    for name in names:
        clean = (_clean(name) or "").lower()
        cid = by_key.get(clean)
        if cid is None:
            wanted = _distinctive(clean)
            hits = [c for c, w in words.items() if wanted & w]
            cid = hits[0] if len(hits) == 1 else None
        if cid and cid not in out:
            out.append(cid)
    return out


def collection_title(cid: str, vocab: Vocabulary) -> str:
    entry = vocab.collections.get(cid)
    return entry["title"] if entry else cid


def ground(topics: List[str], keywords: List[str], vocab: Vocabulary):
    """Keep only values the catalogue really has, in their canonical form (deduplicated, capped)."""
    kept_topics: List[str] = []
    for raw in topics:
        display = vocab._topic_prefixes.get((normalize_topic(raw) or "").lower())
        if display and display not in kept_topics:
            kept_topics.append(display)
    kept_keywords: List[str] = []
    for raw in keywords:
        value = (_clean(raw) or "").lower()
        if value in vocab.keywords and value not in kept_keywords:
            kept_keywords.append(value)
    return kept_topics[:MAX_SUBJECT_TOPICS], kept_keywords[:MAX_SUBJECT_KEYWORDS]
