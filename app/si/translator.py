"""One bounded LLM call: versioned prompt, hard timeout, concurrency cap, no retry."""
import re
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date
from pathlib import Path
from typing import Optional

from app.config import settings
from app.si import schema_config, vocabulary
from app.si.providers.base import LLMProvider, ProviderError, ProviderResult, scrub

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

_executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="si-llm")
_slots: Optional[threading.BoundedSemaphore] = None
_slots_size = 0
_slots_lock = threading.Lock()


class TranslationError(Exception):
    """The LLM could not produce text (maps to fallback ``llm_unavailable``)."""

    def __init__(self, error_class: str, detail: Optional[str] = None):
        super().__init__(error_class)
        self.error_class = error_class
        self.detail = detail  # scrubbed, for admins and logs only


def load_system_prompt(version: str, query: str = "") -> str:
    """Render ``prompts/<version>.txt`` with the schema allow-list, today's date and the catalogue vocabulary."""
    if not re.fullmatch(r"[A-Za-z0-9_]+", version):
        raise TranslationError("PromptVersionInvalid")
    path = PROMPT_DIR / (version + ".txt")
    try:
        template = path.read_text(encoding="utf-8")
    except OSError:
        raise TranslationError("PromptMissing")
    rendered = template.replace("{schema}", schema_config.describe_schema()).replace(
        "{today}", date.today().isoformat()
    )
    if any(p in rendered for p in ("{topics}", "{keywords}", "{types}", "{collections}")):
        vocab = vocabulary.get()
        # Substituted last: catalogue text must not be able to fill the other placeholders.
        rendered = (
            rendered.replace("{types}", vocabulary.render_types(vocab))
            .replace("{keywords}", "\n".join(vocabulary.keyword_candidates(query, vocab)) or "(none)")
            .replace("{collections}", vocabulary.render_collections(vocab))
            .replace("{topics}", vocabulary.render_topics(vocab))
        )
    return rendered


def sanitize_query(text: str, max_len: int) -> str:
    """Strip control characters, collapse whitespace and cap the length."""
    cleaned = _CONTROL.sub(" ", text or "")
    return re.sub(r"\s+", " ", cleaned).strip()[:max_len]


def _get_slots() -> threading.BoundedSemaphore:
    global _slots, _slots_size
    size = max(1, int(settings.SI_LLM_MAX_CONCURRENCY))
    with _slots_lock:
        if _slots is None or _slots_size != size:
            _slots, _slots_size = threading.BoundedSemaphore(size), size
        return _slots


def translate(query: str, provider: LLMProvider, prompt_version: Optional[str] = None) -> ProviderResult:
    """Call ``provider`` once. Raises :class:`TranslationError` on any failure.

    The concurrency slot is held by the worker until the provider call really
    ends, so a timed-out call still counts against the cap.
    """
    version = prompt_version or settings.SI_PROMPT_VERSION
    context = {
        "system_prompt": load_system_prompt(version, query),
        "max_output_tokens": settings.SI_LLM_MAX_OUTPUT_TOKENS,
        "timeout_s": settings.SI_LLM_TIMEOUT_S,
    }
    slots = _get_slots()
    if not slots.acquire(blocking=False):
        raise TranslationError("ConcurrencyLimit", "too many model calls already in flight on this server")

    def _call() -> ProviderResult:
        try:
            return provider.translate(query, context)
        finally:
            slots.release()

    try:
        future = _executor.submit(_call)
    except Exception:
        slots.release()
        raise TranslationError("ExecutorUnavailable")
    try:
        return future.result(timeout=settings.SI_LLM_TIMEOUT_S)
    except FutureTimeout:
        raise TranslationError("Timeout", "no answer within %s s" % settings.SI_LLM_TIMEOUT_S)
    except ProviderError as exc:
        raise TranslationError("ProviderError", exc.describe())
    except Exception as exc:
        raise TranslationError(type(exc).__name__, scrub("%s: %s" % (type(exc).__name__, exc)))
