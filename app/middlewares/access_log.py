"""Access log step of the chain: two lines per request, without bodies or identifiers (RNF-4).

``request_received`` is written on arrival, before the other steps and the APIs the gateway calls
(the gateway used to appear in the logs only after them, because it logged on completion);
``request_completed`` adds status and duration. Both go through the same code, so rejected
requests (rate limit, validation) and the health check (DEBUG) are handled alike.

The route is logged as its catalog template (``/api/v1/consultas/{protocolo}``), never as the
raw path, so protocol and order ids (and anything typed in a wrong URL) stay out of the logs.
The ``trace_id`` (and, once known, ``protocol_id`` and ``request_trace_id``) come from the log
context opened by the trace middleware.
"""

import logging
import time
from typing import Any, Final

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.endpoints import EndpointCatalog

UNMATCHED_ROUTE: Final = "<unmatched>"
HEALTH_PATH: Final = "/health"

_MILLISECONDS_PER_SECOND: Final = 1000
_logger = logging.getLogger("api_gateway.access")


class AccessLogMiddleware:
    """Logs method, route template, status and duration of every HTTP request."""

    def __init__(self, app: ASGIApp, catalog: EndpointCatalog | None = None) -> None:
        """Creates the middleware.

        Args:
            app: The wrapped ASGI application.
            catalog: Endpoints used to turn a path into a route template.
        """

        self._app = app
        self._catalog = catalog if catalog is not None else EndpointCatalog()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Logs the arrival, runs the application and logs the outcome, even when it raises."""

        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        route = self._route_label(scope)
        self._log("request_received", scope, route)
        started_at = time.perf_counter()
        status_code: int | None = None

        async def capturing_send(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        try:
            await self._app(scope, receive, capturing_send)
        finally:
            elapsed_ms = (time.perf_counter() - started_at) * _MILLISECONDS_PER_SECOND
            self._log(
                "request_completed",
                scope,
                route,
                status_code=status_code,
                duration_ms=round(elapsed_ms, 2),
            )

    def _log(self, message: str, scope: Scope, route: str, **outcome: Any) -> None:
        """Writes one access log line (health checks only at DEBUG, to keep the log clean)."""

        level = logging.DEBUG if route == HEALTH_PATH else logging.INFO
        _logger.log(level, message, extra={"method": scope["method"], "route": route, **outcome})

    def _route_label(self, scope: Scope) -> str:
        """Returns the template of the matched endpoint, never the raw path."""

        if scope["path"] == HEALTH_PATH:
            return HEALTH_PATH

        match = self._catalog.match(scope["method"], scope["path"])

        return match.endpoint.template if match is not None else UNMATCHED_ROUTE
