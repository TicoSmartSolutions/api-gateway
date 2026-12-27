"""api-gateway application factory.

The routes (``app/routes.py``) sit on top of the middleware chain built here; see
``app/middlewares/__init__.py`` for the order of the steps.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from redis.asyncio import Redis
from vehicle_debts_common.http import build_http_client
from vehicle_debts_common.logging import configure_logging

from app.errors import register_exception_handlers
from app.middlewares import build_middleware_chain
from app.middlewares.rate_limit import RedisFixedWindowCounter, build_redis_client
from app.proxy import CONNECT_TIMEOUT_SECONDS, ORDER_WRITE_TIMEOUT_SECONDS
from app.routes import build_router, build_services
from app.settings import Settings

SERVICE_NAME = "api-gateway"
# Safety net of the HTTP client only: the hard limit of each call is the ``with_timeout`` of the
# proxy, so this one is just above the longest of them.
CLIENT_SAFETY_TIMEOUT_SECONDS = ORDER_WRITE_TIMEOUT_SECONDS + 1.0
_logger = logging.getLogger("api_gateway")


def create_app(
    settings: Settings | None = None,
    redis_client: Redis | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Builds the gateway application.

    Args:
        settings: Settings; read from the environment when omitted.
        redis_client: Redis client for the rate limit; created from ``REDIS_URL`` when omitted
            (inject a fake in tests). The application closes it on shutdown.
        http_transport: Transport of the upstream HTTP client (inject ``httpx.MockTransport`` or
            an ASGI transport in tests). The client itself is created in the lifespan.

    Raises:
        SettingsError: If the environment is invalid (the service must not start).
    """

    configure_logging(SERVICE_NAME)
    resolved_settings = settings if settings is not None else Settings.from_environ()
    redis = (
        redis_client
        if redis_client is not None
        else build_redis_client(resolved_settings.redis_url)
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        client = build_http_client(
            timeout=httpx.Timeout(CLIENT_SAFETY_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
            transport=http_transport,
            propagate_protocol=True,  # every upstream is one of our internal APIs
        )
        app.state.services = build_services(client, resolved_settings)
        _logger.info("gateway_started")
        try:
            yield
        finally:
            await client.aclose()
            await redis.aclose()

    app = FastAPI(
        title="api-gateway",
        lifespan=lifespan,
        middleware=build_middleware_chain(resolved_settings, RedisFixedWindowCounter(redis)),
        # The public edge exposes only the routes of the catalog: no generated docs.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # A trailing slash is an unknown route (404), not a redirect to a listed one.
        redirect_slashes=False,
    )
    app.state.settings = resolved_settings
    register_exception_handlers(app)

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Liveness probe used by Docker and the compose healthcheck."""

        return {"status": "ok"}

    app.include_router(build_router())

    return app


app = create_app()
