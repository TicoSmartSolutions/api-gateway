"""Proxy to the API that owns each public endpoint (plan section 9.2, RF-19).

The routes are data: ``DESTINATIONS`` maps an ``Endpoint.name`` (see ``app/endpoints.py``) to the
upstream, the path on it and the timeout; there is no class per route and no second list of public
paths. ``ProxyService`` sends the request and guards every call with the resilience decorators of
the shared library (RNF-7): timeout, circuit breaker and log. There is no retry: a ``POST`` is
never repeated by the gateway (the client decides, with the same ``Idempotency-Key``), and the
timeout budget of the browser (20 s) leaves no room for a second attempt of a read.

Timeout budget (the caller must wait longer than the callee, RNF-7): the browser aborts at 20 s;
order writes take up to 18 s because ``payments-api`` calls ``checkout`` for about 15 s; reads
take up to 10 s (the consultation answers immediately). The aggregation (``app/aggregator.py``)
adds a shorter simulation call so the whole request stays below 20 s.

Responses are forwarded as the raw upstream bytes, so money values reach the client exactly as the
owner API wrote them (no float round trip). Error responses are normalized to the standard format.
"""

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from http import HTTPStatus
from typing import Any, Final
from urllib.parse import quote

import httpx
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from vehicle_debts_common.circuit_breaker import CircuitBreaker, CircuitOpenError
from vehicle_debts_common.clock import SystemClock
from vehicle_debts_common.resilience import (
    CallTimeoutError,
    with_circuit_breaker,
    with_logging,
    with_timeout,
)
from vehicle_debts_common.tracing import (
    current_trace_context,
    join_from_response,
    new_trace_context,
)

from app.endpoints import PROTOCOL_PARAMETER, PUBLIC_ENDPOINTS, Endpoint
from app.errors import ApiError, ErrorCode, build_error_response

READ_TIMEOUT_SECONDS: Final = 10.0
ORDER_WRITE_TIMEOUT_SECONDS: Final = 18.0
WEBHOOK_TIMEOUT_SECONDS: Final = 10.0
CONNECT_TIMEOUT_SECONDS: Final = 2.0

# Request headers that cross the gateway. Everything else (cookies, authorization, forwarded-for,
# hop-by-hop headers) is dropped; ``traceparent`` is added by the HTTP client of the shared library.
FORWARDED_REQUEST_HEADERS: Final = (
    "content-type",
    "accept",
    "idempotency-key",
    "x-signature",
    "x-timestamp",
)
FORWARDED_RESPONSE_HEADERS: Final = ("content-type", "retry-after")
RETRY_AFTER_HEADER: Final = "retry-after"

_UNAVAILABLE_MESSAGE = "O serviço está indisponível no momento. Tente novamente em instantes."
_TIMEOUT_MESSAGE = "O serviço demorou para responder. Tente novamente em instantes."
_INVALID_RESPONSE_MESSAGE = "O serviço devolveu uma resposta inválida. Tente novamente."
_GENERIC_CLIENT_ERROR_MESSAGE = "Não foi possível atender o pedido."
_logger = logging.getLogger("api_gateway.proxy")


class Upstream(StrEnum):
    """The APIs the gateway talks to."""

    DEBTS_SEARCH = "debts-search"
    PAYMENTS = "payments"
    CHECKOUT = "checkout"


@dataclass(frozen=True, slots=True)
class Destination:
    """Where a public endpoint is served.

    Attributes:
        upstream: API that owns the endpoint.
        path: Path on the upstream, with the same ``{param}`` names of the public template.
        timeout_seconds: Upper bound of one call (hard limit, not a retry budget).
    """

    upstream: Upstream
    path: str
    timeout_seconds: float


# Keyed by ``Endpoint.name``. Adding a public endpoint is one entry in ``PUBLIC_ENDPOINTS`` plus
# one entry here; ``ensure_destinations`` fails at startup if they drift apart.
DESTINATIONS: Final[Mapping[str, Destination]] = {
    "consulta.create": Destination(
        Upstream.DEBTS_SEARCH, "/api/v1/consultas", READ_TIMEOUT_SECONDS
    ),
    "consulta.get": Destination(
        Upstream.DEBTS_SEARCH, "/api/v1/consultas/{protocolo}", READ_TIMEOUT_SECONDS
    ),
    "consulta.payment_options": Destination(
        Upstream.PAYMENTS, "/api/v1/consultas/{protocolo}/pagamentos", READ_TIMEOUT_SECONDS
    ),
    "pagamento.card_gateway": Destination(
        Upstream.PAYMENTS, "/api/v1/pagamentos/gateway-cartao", READ_TIMEOUT_SECONDS
    ),
    "pedido.create": Destination(Upstream.PAYMENTS, "/api/v1/pedidos", ORDER_WRITE_TIMEOUT_SECONDS),
    "pedido.pay": Destination(
        Upstream.PAYMENTS, "/api/v1/pedidos/{pedido_id}/pagamentos", ORDER_WRITE_TIMEOUT_SECONDS
    ),
    "pedido.get": Destination(
        Upstream.PAYMENTS, "/api/v1/pedidos/{pedido_id}", READ_TIMEOUT_SECONDS
    ),
    "webhook.receive": Destination(
        Upstream.CHECKOUT, "/webhooks/{gateway}", WEBHOOK_TIMEOUT_SECONDS
    ),
}


def ensure_destinations(
    endpoints: tuple[Endpoint, ...] = PUBLIC_ENDPOINTS,
    destinations: Mapping[str, Destination] = DESTINATIONS,
) -> None:
    """Checks that every public endpoint has a destination and vice versa.

    Raises:
        ValueError: If the endpoint catalog and the destination table do not match.
    """

    names = {endpoint.name for endpoint in endpoints}
    missing = names - destinations.keys()
    unknown = destinations.keys() - names
    if missing or unknown:
        raise ValueError(
            f"Destinations out of sync with the endpoints: missing={sorted(missing)}, "
            f"unknown={sorted(unknown)}."
        )


@dataclass(frozen=True, slots=True)
class OutgoingRequest:
    """What the gateway forwards from the client: path parameters, raw body and some headers."""

    path_params: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    async def from_request(cls, request: Request) -> "OutgoingRequest":
        """Builds it from a request, keeping the body bytes untouched (webhook HMAC)."""

        return cls(
            path_params=dict(request.path_params),
            body=await request.body(),
            headers=pick_headers(request.headers, FORWARDED_REQUEST_HEADERS),
        )


@dataclass(frozen=True, slots=True)
class UpstreamResponse:
    """A response of an upstream API, with the body as raw bytes."""

    status_code: int
    body: bytes
    headers: Mapping[str, str]

    @property
    def is_success(self) -> bool:
        """Tells whether the status is 2xx."""

        return HTTPStatus.OK <= self.status_code < HTTPStatus.MULTIPLE_CHOICES

    def to_response(self, protocolo: str | None = None) -> Response:
        """Turns it into the client response.

        A 2xx goes through byte for byte. Anything else becomes the standard error format with
        the ``trace_id`` of the current request (see ``_to_error_response``).

        Args:
            protocolo: Protocol to add to a synthesized error, when known.
        """

        if self.is_success:
            return Response(self.body, self.status_code, dict(self.headers))

        return _to_error_response(self, protocolo)


def pick_headers(headers: Mapping[str, str], names: tuple[str, ...]) -> dict[str, str]:
    """Returns the allowed headers present in ``headers`` (case-insensitive lookup)."""

    source = Headers(headers=dict(headers))

    return {name: source[name] for name in names if name in source}


def _to_error_response(upstream: UpstreamResponse, protocolo: str | None) -> Response:
    """Passes an upstream error through in the standard format, ensuring the ``trace_id``."""

    payload = _parse_standard_error(upstream.body)
    retry_after = {
        name: value for name, value in upstream.headers.items() if name == RETRY_AFTER_HEADER
    }
    is_client_error = (
        HTTPStatus.BAD_REQUEST <= upstream.status_code < HTTPStatus.INTERNAL_SERVER_ERROR
    )

    if payload is not None and upstream.status_code >= HTTPStatus.BAD_REQUEST:
        payload["trace_id"] = _current_trace_id()

        return JSONResponse(payload, status_code=upstream.status_code, headers=retry_after)

    if is_client_error:
        error = ApiError(
            upstream.status_code,
            ErrorCode.HTTP_ERROR,
            _GENERIC_CLIENT_ERROR_MESSAGE,
            protocolo=protocolo,
            headers=retry_after,
        )
    else:
        error = _unavailable_error(protocolo)

    return build_error_response(error)


def _parse_standard_error(body: bytes) -> dict[str, Any] | None:
    """Returns the body when it is a JSON object in the standard error format, else ``None``."""

    try:
        payload = json.loads(body)
    except ValueError:
        return None

    if not isinstance(payload, dict):
        return None

    erro = payload.get("erro")
    is_standard = (
        isinstance(erro, dict)
        and isinstance(erro.get("codigo"), str)
        and isinstance(erro.get("mensagem"), str)
    )

    return payload if is_standard else None


def _current_trace_id() -> str:
    """Returns the ``trace_id`` of the current request."""

    return (current_trace_context() or new_trace_context()).trace_id


def _unavailable_error(protocolo: str | None) -> ApiError:
    """Builds the 502 for an upstream that is down, failing or answering nonsense."""

    return ApiError(
        HTTPStatus.BAD_GATEWAY,
        ErrorCode.UPSTREAM_UNAVAILABLE,
        _UNAVAILABLE_MESSAGE,
        protocolo=protocolo,
    )


class ProxyService:
    """Sends requests to the owner API of an endpoint, with timeout, breaker and log.

    Failures are translated to the standard errors: 504 when the upstream is too slow, 502 when it
    is unreachable or its circuit is open. An upstream *answer*, whatever its status, is returned
    to the caller, which decides what to do with it.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        base_urls: Mapping[Upstream, str],
        *,
        endpoints: tuple[Endpoint, ...] = PUBLIC_ENDPOINTS,
        destinations: Mapping[str, Destination] = DESTINATIONS,
        breakers: Mapping[Upstream, CircuitBreaker] | None = None,
    ) -> None:
        """Creates the service.

        Args:
            client: HTTP client (it propagates the ``traceparent``); the caller closes it.
            base_urls: Base URL of every upstream.
            endpoints: Public endpoints; defaults to ``PUBLIC_ENDPOINTS``.
            destinations: Destination of each endpoint, by name.
            breakers: One circuit breaker per upstream; created with defaults when omitted.

        Raises:
            ValueError: If the destinations do not match the endpoints or a base URL is missing.
        """

        ensure_destinations(endpoints, destinations)
        missing = {destination.upstream for destination in destinations.values()} - base_urls.keys()
        if missing:
            raise ValueError(f"Missing base URL for the upstreams {sorted(missing)}.")

        self._client = client
        self._base_urls = dict(base_urls)
        self._endpoints = {endpoint.name: endpoint for endpoint in endpoints}
        self._destinations = destinations
        self._breakers = (
            dict(breakers) if breakers is not None else {u: _new_breaker(u) for u in Upstream}
        )

    async def call(
        self,
        endpoint_name: str,
        outgoing: OutgoingRequest,
        *,
        timeout_seconds: float | None = None,
    ) -> UpstreamResponse:
        """Calls the owner API of an endpoint.

        Args:
            endpoint_name: ``Endpoint.name`` of the public endpoint.
            outgoing: Path parameters, body and headers to forward.
            timeout_seconds: Overrides the timeout of the destination (aggregation budget).

        Returns:
            The upstream response, whatever its status.

        Raises:
            ApiError: 504 if the upstream is too slow; 502 if it is unreachable or its circuit
                is open.
        """

        destination = self._destinations[endpoint_name]
        method = self._endpoints[endpoint_name].method
        url = self._build_url(destination, outgoing.path_params)
        limit = timeout_seconds if timeout_seconds is not None else destination.timeout_seconds
        protocolo = outgoing.path_params.get(PROTOCOL_PARAMETER)

        breaker = with_circuit_breaker(
            self._breakers[destination.upstream], is_failure=_is_upstream_failure
        )
        guarded_send = with_logging(f"gateway.{endpoint_name}", logger=_logger)(
            breaker(with_timeout(limit)(self._send))
        )
        try:
            return await guarded_send(method, url, outgoing)
        except (CallTimeoutError, httpx.TimeoutException):
            raise ApiError(
                HTTPStatus.GATEWAY_TIMEOUT,
                ErrorCode.UPSTREAM_TIMEOUT,
                _TIMEOUT_MESSAGE,
                protocolo=protocolo,
            ) from None
        except (CircuitOpenError, httpx.HTTPError):
            raise _unavailable_error(protocolo) from None

    async def forward(self, endpoint_name: str, outgoing: OutgoingRequest) -> Response:
        """Calls the owner API and returns its answer as the client response."""

        upstream = await self.call(endpoint_name, outgoing)

        return upstream.to_response(outgoing.path_params.get(PROTOCOL_PARAMETER))

    def _build_url(self, destination: Destination, path_params: Mapping[str, str]) -> str:
        """Builds the upstream URL (path parameters are percent-encoded, no query string)."""

        quoted = {name: quote(value, safe="") for name, value in path_params.items()}
        path = destination.path.format_map(quoted)

        return f"{self._base_urls[destination.upstream]}{path}"

    async def _send(self, method: str, url: str, outgoing: OutgoingRequest) -> UpstreamResponse:
        """Sends one request; the body goes out exactly as received.

        Whatever the status, the gateway then joins the journey the owner API tells in its
        ``X-Trace-Id`` and ``X-Protocol-Id`` (they are read here, before ``pick_headers`` drops
        them, and never reach the client). It runs inside the logging decorator, so the call log
        and everything after it already carry the journey ``trace_id``.
        """

        response = await self._client.request(
            method,
            url,
            content=outgoing.body or None,
            headers=dict(outgoing.headers),
        )
        join_from_response(response.headers)

        return UpstreamResponse(
            status_code=response.status_code,
            body=response.content,
            headers=pick_headers(response.headers, FORWARDED_RESPONSE_HEADERS),
        )


def _is_upstream_failure(error: Exception) -> bool:
    """Tells whether an error says the upstream is unhealthy (timeout or transport error).

    Anything else (an encoding error, a bug) is ours, not the upstream's, so it must not count
    towards opening the circuit for every customer.
    """

    return isinstance(error, CallTimeoutError | httpx.TransportError)


def _new_breaker(upstream: Upstream) -> CircuitBreaker:
    """Creates the circuit breaker of an upstream with the default tuning."""

    return CircuitBreaker(f"gateway.{upstream}", SystemClock())
