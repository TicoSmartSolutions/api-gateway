"""Journey step of the chain: binds the protocol of the request to the logs (RF-3, RNF-6).

It runs after ``Validation``, so only a protocol already checked (UUID v4) is bound: an invalid one
is a 400 with the request's own ``trace_id`` and no ``protocol_id`` in the logs. It binds the
protocol only; the ``trace_id`` of the journey is learned later, from the answer of the owner API
(see ``ProxyService``). Binding it here means the logs carry the ``protocol_id`` even when that API
is down.

Where the protocol is read from comes from the catalog (``Endpoint.protocol_source``: path
parameter or body field), so there is no code per route. Requests without one pass untouched. The
public ``traceparent`` and ``X-Protocol-Id`` stay ignored: only the validated protocol of the
request itself is used.
"""

import json
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send
from vehicle_debts_common.tracing import join_journey

from app.endpoints import PROTOCOL_PARAMETER, EndpointCatalog, ProtocolSource
from app.middlewares.body import MAX_BODY_BYTES, read_body, replay_body


class JourneyMiddleware:
    """Pure ASGI middleware that binds the validated protocol of the request to the logs."""

    def __init__(
        self,
        app: ASGIApp,
        catalog: EndpointCatalog | None = None,
        max_body_bytes: int = MAX_BODY_BYTES,
    ) -> None:
        """Creates the middleware.

        Args:
            app: The wrapped ASGI application.
            catalog: Endpoints that say where their protocol is; defaults to the public ones.
            max_body_bytes: Maximum body size (the same of the validation step).
        """

        self._app = app
        self._catalog = catalog if catalog is not None else EndpointCatalog()
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Binds the protocol, when the endpoint has one, and runs the application."""

        match = self._catalog.match(scope["method"], scope["path"]) if _is_http(scope) else None
        if match is None or match.endpoint.protocol_source is None:
            await self._app(scope, receive, send)
            return

        if match.endpoint.protocol_source is ProtocolSource.BODY:
            body = await read_body(receive, self._max_body_bytes)
            if body is None:  # The client went away before sending the whole body.
                return

            receive = replay_body(body, receive)
            join_journey(None, _protocol_from_body(body))
        else:
            join_journey(None, match.path_params.get(PROTOCOL_PARAMETER))

        await self._app(scope, receive, send)


def _is_http(scope: Scope) -> bool:
    """Tells whether the scope is an HTTP request (not a lifespan or websocket one)."""

    return scope["type"] == "http"


def _protocol_from_body(body: bytes) -> str | None:
    """Returns the ``protocolo`` of a JSON object body; ``None`` for anything else.

    ``join_journey`` ignores a value that is not a UUID v4, and never raises.
    """

    try:
        payload: Any = json.loads(body)
    except (ValueError, RecursionError):
        return None

    if not isinstance(payload, dict):
        return None

    protocol = payload.get(PROTOCOL_PARAMETER)

    return protocol if isinstance(protocol, str) else None
