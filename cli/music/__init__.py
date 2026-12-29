from ..errors import CliError, EXIT_USAGE
from .netease import NetEaseProvider

_PROVIDERS = {}


def register_provider(provider):
    _PROVIDERS[provider.name] = provider
    return provider


def get_provider(name):
    key = (name or "").strip().lower()
    provider = _PROVIDERS.get(key)
    if provider is None:
        raise CliError(
            "INVALID_INPUT", f"不支持的音源: {name}", EXIT_USAGE,
            hint=f"可用音源: {', '.join(sorted(_PROVIDERS))}",
        )
    return provider


def available_providers():
    return sorted(_PROVIDERS)


register_provider(NetEaseProvider())
