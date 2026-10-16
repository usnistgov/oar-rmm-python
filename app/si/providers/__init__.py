"""Provider selection from settings."""
from app.config import settings
from app.si.providers.base import LLMProvider, ProviderError

_cached = None


def build_provider() -> LLMProvider:
    """Construct the provider named by ``SI_PROVIDER`` (unknown names raise ProviderError)."""
    name = (settings.SI_PROVIDER or "").lower()
    if name == "fake":
        from app.si.providers.fake_provider import FakeProvider
        return FakeProvider()
    if name == "openai":
        from app.si.providers.openai_provider import OpenAIProvider
        return OpenAIProvider(
            settings.SI_API_KEY.get_secret_value(), settings.SI_MODEL, settings.SI_BASE_URL
        )
    raise ProviderError("unknown provider")


def get_provider() -> LLMProvider:
    """Return the process-wide provider, building it on first use."""
    global _cached
    if _cached is None:
        _cached = build_provider()
    return _cached


def set_provider(provider) -> None:
    """Override (or reset with ``None``) the cached provider; used by tests."""
    global _cached
    _cached = provider
