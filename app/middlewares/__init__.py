"""The request chain (Chain of Responsibility): one ASGI middleware per step.

Outermost to innermost::

    Trace -> AccessLog -> CORS -> ErrorBoundary -> RateLimit -> Validation -> Journey -> routes

* ``Trace`` first, so every step (and every error) has a ``trace_id``.
* ``AccessLog`` outside the rest: it logs ``request_received`` before anything else runs (so before
  the logs of the APIs the gateway calls), also for requests rejected by the next steps, and then
  ``request_completed`` with the final status.
* ``CORS`` outside the steps that can reject, so 400/429/500 responses are readable by the browser
  (it exposes ``X-Trace-Id`` and ``Retry-After``). Preflight requests are answered here and are
  not rate limited.
* ``ErrorBoundary`` turns ``ApiError`` raised by ``RateLimit``, ``Validation`` and the routes into
  the standard error body.
* ``RateLimit`` before ``Validation``: cheap rejection first, and abusive clients never make the
  gateway parse their bodies.
* ``Journey`` after ``Validation``: binds to the logs only a protocol that was already validated.

Adding a step is one entry in ``build_middleware_chain``.
"""

from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware

from app.endpoints import EndpointCatalog
from app.errors import ErrorBoundaryMiddleware
from app.middlewares.access_log import AccessLogMiddleware
from app.middlewares.journey import JourneyMiddleware
from app.middlewares.rate_limit import RateLimitCounter, RateLimitMiddleware
from app.middlewares.trace import trace_middleware
from app.middlewares.validation import ValidationMiddleware
from app.settings import Settings

CORS_ALLOWED_METHODS = ["GET", "POST", "OPTIONS"]
CORS_ALLOWED_HEADERS = ["Content-Type", "Idempotency-Key"]
CORS_EXPOSED_HEADERS = ["X-Trace-Id", "Retry-After"]
CORS_PREFLIGHT_MAX_AGE_SECONDS = 600


def build_middleware_chain(
    settings: Settings,
    counter: RateLimitCounter,
    catalog: EndpointCatalog | None = None,
) -> list[Middleware]:
    """Builds the middleware chain, outermost first.

    Args:
        settings: Gateway settings (CORS origin and rate limits).
        counter: Rate limit counter store.
        catalog: Public endpoints; defaults to ``PUBLIC_ENDPOINTS``.
    """

    endpoints = catalog if catalog is not None else EndpointCatalog()

    return [
        trace_middleware(),
        Middleware(AccessLogMiddleware, catalog=endpoints),
        Middleware(
            CORSMiddleware,
            allow_origins=[settings.frontend_origin],
            allow_methods=CORS_ALLOWED_METHODS,
            allow_headers=CORS_ALLOWED_HEADERS,
            expose_headers=CORS_EXPOSED_HEADERS,
            max_age=CORS_PREFLIGHT_MAX_AGE_SECONDS,
        ),
        Middleware(ErrorBoundaryMiddleware),
        Middleware(
            RateLimitMiddleware,
            counter=counter,
            api_limit_per_minute=settings.rate_limit_per_minute,
            webhook_limit_per_minute=settings.webhook_rate_limit_per_minute,
        ),
        Middleware(ValidationMiddleware, catalog=endpoints),
        Middleware(JourneyMiddleware, catalog=endpoints),
    ]
