"""Public routes: one FastAPI route per ``PUBLIC_ENDPOINTS`` entry (RF-19, RNF-1).

The router is built from the endpoint catalog, so the gateway exposes exactly the listed routes and
nothing else: no open prefix, hence ``/internal/*`` and any unknown path answer 404 in the standard
format. Most endpoints are plain proxies; the consultation endpoints use the aggregator.

The handlers are thin: they build the ``OutgoingRequest`` and delegate to the services, which live
in ``app.state.services`` (created with the HTTP client in the application lifespan).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import Response

from app.aggregator import CONSULTA_ENDPOINTS, ConsultaAggregator
from app.endpoints import PUBLIC_ENDPOINTS, Endpoint
from app.proxy import OutgoingRequest, ProxyService, Upstream, ensure_destinations
from app.settings import Settings

type RouteHandler = Callable[[Request], Awaitable[Response]]


@dataclass(frozen=True, slots=True)
class GatewayServices:
    """The collaborators of the route handlers."""

    proxy: ProxyService
    aggregator: ConsultaAggregator


def build_services(client: httpx.AsyncClient, settings: Settings) -> GatewayServices:
    """Wires the proxy and the aggregator to the upstream URLs of the settings."""

    proxy = ProxyService(
        client,
        {
            Upstream.DEBTS_SEARCH: settings.debts_search_url,
            Upstream.PAYMENTS: settings.payments_url,
            Upstream.CHECKOUT: settings.checkout_url,
        },
    )

    return GatewayServices(proxy=proxy, aggregator=ConsultaAggregator(proxy))


def build_router(endpoints: tuple[Endpoint, ...] = PUBLIC_ENDPOINTS) -> APIRouter:
    """Builds the router with one route per public endpoint.

    Raises:
        ValueError: If an endpoint has no destination (or a destination has no endpoint).
    """

    ensure_destinations(endpoints)
    router = APIRouter()
    for endpoint in endpoints:
        router.add_api_route(
            endpoint.template,
            _handler_for(endpoint),
            methods=[endpoint.method],
            name=endpoint.name,
            include_in_schema=False,
        )

    return router


def _handler_for(endpoint: Endpoint) -> RouteHandler:
    """Picks the handler of an endpoint: aggregation for the consultations, proxy otherwise."""

    if endpoint.name in CONSULTA_ENDPOINTS:
        return _aggregate_handler(endpoint.name)

    return _proxy_handler(endpoint.name)


def _services(request: Request) -> GatewayServices:
    """Returns the services created by the application lifespan."""

    services: GatewayServices = request.app.state.services

    return services


def _proxy_handler(endpoint_name: str) -> RouteHandler:
    """Builds the handler that forwards the request to the owner API."""

    async def handle(request: Request) -> Response:
        outgoing = await OutgoingRequest.from_request(request)

        return await _services(request).proxy.forward(endpoint_name, outgoing)

    return handle


def _aggregate_handler(endpoint_name: str) -> RouteHandler:
    """Builds the handler that joins the consultation with the payment simulation."""

    async def handle(request: Request) -> Response:
        outgoing = await OutgoingRequest.from_request(request)

        return await _services(request).aggregator.aggregate(endpoint_name, outgoing)

    return handle
