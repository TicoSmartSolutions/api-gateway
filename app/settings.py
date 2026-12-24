"""Environment-driven settings of the api-gateway (plan section 9.1)."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

DEFAULT_REDIS_URL = "redis://localhost:6379/0"
DEFAULT_DEBTS_SEARCH_URL = "http://localhost:8001"
DEFAULT_PAYMENTS_URL = "http://localhost:8002"
DEFAULT_CHECKOUT_URL = "http://localhost:8004"
DEFAULT_FRONTEND_ORIGIN = "http://localhost:5173"
DEFAULT_RATE_LIMIT_PER_MINUTE = 120
DEFAULT_WEBHOOK_RATE_LIMIT_PER_MINUTE = 600

_REDIS_SCHEMES = frozenset({"redis", "rediss", "unix"})
_HTTP_SCHEMES = frozenset({"http", "https"})


class SettingsError(ValueError):
    """Raised when an environment variable is malformed or out of range."""


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated settings. Build them with ``Settings.from_environ``."""

    redis_url: str
    debts_search_url: str
    payments_url: str
    checkout_url: str
    frontend_origin: str
    rate_limit_per_minute: int
    webhook_rate_limit_per_minute: int

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        """Reads and validates the settings.

        Args:
            environ: Variables to read. Defaults to ``os.environ``.

        Raises:
            SettingsError: If a value is invalid. The service must not start in that case.
        """

        env = os.environ if environ is None else environ

        return cls(
            redis_url=_read_url(env, "REDIS_URL", DEFAULT_REDIS_URL, _REDIS_SCHEMES),
            debts_search_url=_read_url(
                env, "DEBTS_SEARCH_URL", DEFAULT_DEBTS_SEARCH_URL, _HTTP_SCHEMES
            ),
            payments_url=_read_url(env, "PAYMENTS_URL", DEFAULT_PAYMENTS_URL, _HTTP_SCHEMES),
            checkout_url=_read_url(env, "CHECKOUT_URL", DEFAULT_CHECKOUT_URL, _HTTP_SCHEMES),
            frontend_origin=_read_origin(env, "FRONTEND_ORIGIN", DEFAULT_FRONTEND_ORIGIN),
            rate_limit_per_minute=_read_positive_int(
                env, "RATE_LIMIT_PER_MINUTE", DEFAULT_RATE_LIMIT_PER_MINUTE
            ),
            webhook_rate_limit_per_minute=_read_positive_int(
                env, "WEBHOOK_RATE_LIMIT_PER_MINUTE", DEFAULT_WEBHOOK_RATE_LIMIT_PER_MINUTE
            ),
        )


def _read_text(env: Mapping[str, str], name: str, default: str) -> str:
    """Returns the trimmed variable, or the default when it is unset or blank."""

    value = env.get(name, "").strip()

    return value or default


def _read_url(env: Mapping[str, str], name: str, default: str, schemes: frozenset[str]) -> str:
    """Reads a URL whose scheme must be one of ``schemes`` (the value is never echoed)."""

    value = _read_text(env, name, default)
    if urlsplit(value).scheme not in schemes:
        raise SettingsError(f"{name} must be a URL with one of the schemes {sorted(schemes)}.")

    return value.rstrip("/")


def _read_origin(env: Mapping[str, str], name: str, default: str) -> str:
    """Reads a browser origin (``scheme://host[:port]``); wildcards are never accepted."""

    value = _read_text(env, name, default).rstrip("/")
    parts = urlsplit(value)
    has_extra_parts = bool(parts.path or parts.query or parts.fragment)
    if parts.scheme not in _HTTP_SCHEMES or not parts.netloc or has_extra_parts:
        raise SettingsError(f"{name} must be a single origin such as http://localhost:5173.")

    return value


def _read_positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    """Reads an integer greater than zero."""

    raw_value = _read_text(env, name, str(default))
    try:
        value = int(raw_value)
    except ValueError:
        raise SettingsError(f"{name} must be an integer.") from None

    if value < 1:
        raise SettingsError(f"{name} must be greater than zero.")

    return value
