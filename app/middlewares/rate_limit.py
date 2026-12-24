"""Rate limit step of the chain: per-IP fixed window counter in Redis (RNF-3).

* One counter per IP and policy: the API routes share ``RATE_LIMIT_PER_MINUTE`` and ``/webhooks``
  has its own ``WEBHOOK_RATE_LIMIT_PER_MINUTE``.
* The IP is the socket peer address. ``X-Forwarded-For`` is never read (it is client-controlled).
* Over the limit: 429 with ``Retry-After``. Redis down: the request passes and a warning is logged
  (fail-open), because the limit must never take the product down.
"""

import logging
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import Final, Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.types import ASGIApp, Receive, Scope, Send

from app.endpoints import WEBHOOK_PREFIX
from app.errors import ApiError, ErrorCode

WINDOW_SECONDS: Final = 60
DEFAULT_EXEMPT_PATHS: Final = frozenset({"/health"})
UNKNOWN_CLIENT: Final = "unknown"
REDIS_SOCKET_TIMEOUT_SECONDS: Final = 0.25
KEY_PREFIX: Final = "ratelimit"
WARNING_INTERVAL_SECONDS: Final = 30.0

_RATE_LIMITED_MESSAGE = "Muitas tentativas em pouco tempo. Aguarde um instante e tente de novo."
_RETRY_AFTER_HEADER = "Retry-After"
_logger = logging.getLogger("api_gateway.rate_limit")


class RateLimitBackendError(Exception):
    """Raised when the counter store is unavailable (the middleware then fails open)."""


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """Result of counting one request."""

    allowed: bool
    retry_after_seconds: int = 0


class RateLimitCounter(Protocol):
    """Port of the counter store, so the middleware can be tested with a fake."""

    async def hit(self, identity: str, limit: int, window_seconds: int) -> RateLimitDecision:
        """Counts one request of ``identity`` in the current window.

        Raises:
            RateLimitBackendError: If the store cannot be reached.
        """


class RedisFixedWindowCounter:
    """Fixed window counter: atomic ``INCR`` and ``EXPIRE NX`` in one Redis transaction."""

    def __init__(self, client: Redis, key_prefix: str = KEY_PREFIX) -> None:
        """Creates the counter.

        Args:
            client: Async Redis client (owned and closed by the caller).
            key_prefix: Prefix of the counter keys.
        """

        self._client = client
        self._key_prefix = key_prefix

    async def hit(self, identity: str, limit: int, window_seconds: int) -> RateLimitDecision:
        """Counts the request. The window starts at the first request and ends by TTL."""

        key = f"{self._key_prefix}:{identity}"
        try:
            async with self._client.pipeline(transaction=True) as pipeline:
                pipeline.incr(key)
                # NX: only the first hit of a window sets the TTL, so the window never slides.
                pipeline.expire(key, window_seconds, nx=True)
                pipeline.ttl(key)
                count, _, ttl = await pipeline.execute()
        except (RedisError, OSError, TimeoutError) as exc:
            raise RateLimitBackendError(type(exc).__name__) from exc

        if count <= limit:
            return RateLimitDecision(allowed=True)

        return RateLimitDecision(allowed=False, retry_after_seconds=max(int(ttl), 1))


def build_redis_client(redis_url: str) -> Redis:
    """Creates the Redis client with short timeouts, so an outage costs little per request."""

    return Redis.from_url(
        redis_url,
        socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
    )


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    """A named limit per minute."""

    name: str
    limit_per_minute: int


class RateLimitMiddleware:
    """Pure ASGI middleware that answers 429 to clients over their limit."""

    def __init__(
        self,
        app: ASGIApp,
        counter: RateLimitCounter,
        api_limit_per_minute: int,
        webhook_limit_per_minute: int,
        exempt_paths: frozenset[str] = DEFAULT_EXEMPT_PATHS,
    ) -> None:
        """Creates the middleware.

        Args:
            app: The wrapped ASGI application.
            counter: Counter store (Redis in production).
            api_limit_per_minute: Limit per IP for the API routes.
            webhook_limit_per_minute: Limit per IP for ``/webhooks``.
            exempt_paths: Exact paths that are never limited (the health check).
        """

        self._app = app
        self._counter = counter
        self._api_policy = RateLimitPolicy("api", api_limit_per_minute)
        self._webhook_policy = RateLimitPolicy("webhooks", webhook_limit_per_minute)
        self._exempt_paths = exempt_paths
        self._last_warning_at: float | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Counts the request and rejects it when the limit is exceeded."""

        if scope["type"] == "http" and scope["path"] not in self._exempt_paths:
            await self._enforce(scope)

        await self._app(scope, receive, send)

    async def _enforce(self, scope: Scope) -> None:
        """Raises ``ApiError`` (429) when over the limit; lets the request pass if Redis is down."""

        policy = self._policy_for(scope["path"])
        identity = f"{policy.name}:{_client_ip(scope)}"
        try:
            decision = await self._counter.hit(identity, policy.limit_per_minute, WINDOW_SECONDS)
        except RateLimitBackendError as exc:
            self._warn_backend_down(exc)
            return

        if not decision.allowed:
            raise ApiError(
                HTTPStatus.TOO_MANY_REQUESTS,
                ErrorCode.RATE_LIMITED,
                _RATE_LIMITED_MESSAGE,
                headers={_RETRY_AFTER_HEADER: str(decision.retry_after_seconds)},
            )

    def _policy_for(self, path: str) -> RateLimitPolicy:
        """Picks the webhook policy for ``/webhooks/*`` and the API policy otherwise."""

        return self._webhook_policy if path.startswith(WEBHOOK_PREFIX) else self._api_policy

    def _warn_backend_down(self, exc: RateLimitBackendError) -> None:
        """Logs that the limit is not being enforced, at most once per interval."""

        now = time.monotonic()
        last = self._last_warning_at
        if last is not None and now - last < WARNING_INTERVAL_SECONDS:
            return

        self._last_warning_at = now
        _logger.warning("rate_limit_unavailable_failing_open", extra={"error_type": str(exc)})


def _client_ip(scope: Scope) -> str:
    """Returns the socket peer address (never a forwarded header)."""

    client = scope.get("client")

    return client[0] if client else UNKNOWN_CLIENT
