"""Shared test helpers: a scripted upstream, the gateway client and sample payloads."""

import json
import logging
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Final

import httpx
from fastapi import FastAPI
from vehicle_debts_common.logging import get_log_context

DEBTS_SEARCH_PORT: Final = 8001
PAYMENTS_PORT: Final = 8002
CHECKOUT_PORT: Final = 8004
GATEWAY_BASE_URL: Final = "http://gateway"
DEFAULT_CLIENT_IP: Final = "203.0.113.10"
FRONTEND_ORIGIN: Final = "http://localhost:5173"
TRACE_ID_HEADER: Final = "x-trace-id"
PROTOCOL_ID_HEADER: Final = "x-protocol-id"
TRACEPARENT_HEADER: Final = "traceparent"

PROTOCOL_ID: Final = "0b8f4d2e-6c1a-4f3e-9a7b-2d5c8e1f3a4b"
# Trace of the journey (the one of the request that created the protocol).
JOURNEY_TRACE_ID: Final = "4bf92f3577b34da6a3ce929d0e0e4736"
JOURNEY_HEADERS: Final = {"X-Trace-Id": JOURNEY_TRACE_ID, "X-Protocol-Id": PROTOCOL_ID}
ORDER_ID: Final = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
IDEMPOTENCY_KEY: Final = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
PLATE: Final = "ABC1D23"

# Money written with trailing zeros: a float round trip would turn 1800.00 into 1800.0.
CONSULTA_BODY: Final = (
    '{"protocolo": "0b8f4d2e-6c1a-4f3e-9a7b-2d5c8e1f3a4b", "placa": "ABC1D23",'
    ' "debitos": [{"tipo": "IPVA", "valor": 1500.00, "atualizado": 1800.00}],'
    ' "resumo": {"total": 2355.93}}'
)
SIMULATION_BODY: Final = (
    '{"opcoes": [{"nome": "PIX", "total": 2238.13}, {"nome": "CARTAO", "parcela": 347.91}]}'
)
STANDARD_ERROR_BODY: Final = (
    '{"erro": {"codigo": "NAO_ENCONTRADO", "mensagem": "Consulta não encontrada."},'
    ' "trace_id": "from-the-upstream"}'
)

_TRACE_ID_PATTERN: Final = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True, slots=True)
class LoggedLine:
    """A log line with the context (``trace_id``, ``protocol_id``...) bound when it was written."""

    logger: str
    message: str
    level: int
    context: Mapping[str, Any]
    fields: Mapping[str, Any]


class LogCollector(logging.Handler):
    """Collects the lines of the gateway loggers in order, with the log context of each one."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[LoggedLine] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Stores the record with a snapshot of the context (it changes during the request)."""

        self.lines.append(
            LoggedLine(
                logger=record.name,
                message=record.getMessage(),
                level=record.levelno,
                context=get_log_context(),
                fields=dict(record.__dict__),
            )
        )

    def messages(self) -> list[str]:
        """Returns the messages in the order they were written."""

        return [line.message for line in self.lines]

    def find(self, message: str) -> LoggedLine:
        """Returns the last line with ``message``."""

        return next(line for line in reversed(self.lines) if line.message == message)


@dataclass(frozen=True, slots=True)
class ScriptedAnswer:
    """An upstream answer; a new ``httpx.Response`` is built for every call."""

    status: int
    body: bytes
    headers: Mapping[str, str]


@dataclass(slots=True)
class UpstreamStub:
    """Plays every upstream API: routes are scripted by method and path, calls are recorded."""

    routes: dict[tuple[str, str], ScriptedAnswer | Exception] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def respond(
        self,
        method: str,
        path: str,
        status: int = 200,
        body: bytes | str = b"",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Scripts a fixed answer for ``method path``."""

        content = body.encode() if isinstance(body, str) else body
        self.routes[(method, path)] = ScriptedAnswer(status, content, headers or {})

    def fail(self, method: str, path: str, error: Exception) -> None:
        """Scripts an exception (for example a timeout or a refused connection)."""

        self.routes[(method, path)] = error

    def calls(self, path: str | None = None) -> list[httpx.Request]:
        """Returns the recorded requests, optionally only those of ``path``."""

        return [r for r in self.requests if path is None or r.url.path == path]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        """Transport handler: records the request and plays the scripted answer."""

        self.requests.append(request)
        scripted = self.routes.get((request.method, request.url.path))
        if scripted is None:
            raise AssertionError(f"Unexpected upstream call: {request.method} {request.url.path}")

        if isinstance(scripted, Exception):
            raise scripted

        return httpx.Response(
            scripted.status, content=scripted.body, headers=dict(scripted.headers)
        )

    @property
    def transport(self) -> httpx.MockTransport:
        """The transport to inject in the gateway."""

        return httpx.MockTransport(self)


@asynccontextmanager
async def gateway_client(
    app: FastAPI,
    client_ip: str = DEFAULT_CLIENT_IP,
    headers: Mapping[str, str] | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    """Runs the application lifespan and yields a client that calls it from ``client_ip``."""

    transport = httpx.ASGITransport(app=app, client=(client_ip, 50000))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=transport, base_url=GATEWAY_BASE_URL, headers=headers
        ) as client,
    ):
        yield client


def json_headers(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Headers of a JSON request."""

    return {"Content-Type": "application/json", **(extra or {})}


def order_headers() -> dict[str, str]:
    """Headers of an order write: JSON plus the mandatory ``Idempotency-Key``."""

    return json_headers({"Idempotency-Key": IDEMPOTENCY_KEY})


def order_body() -> dict[str, Any]:
    """A valid body of ``POST /api/v1/pedidos``."""

    return {"protocolo": PROTOCOL_ID, "opcao": "PIX", "pagamento": {"forma": "PIX"}}


def assert_standard_error(response: httpx.Response, status: int, code: str) -> dict[str, Any]:
    """Checks the standard error format with the ``trace_id`` of the request; returns the body."""

    body: dict[str, Any] = json.loads(response.content)
    assert response.status_code == status
    assert body["erro"]["codigo"] == code
    assert isinstance(body["erro"]["mensagem"], str)
    assert _TRACE_ID_PATTERN.fullmatch(body["trace_id"])
    assert body["trace_id"] == response.headers[TRACE_ID_HEADER]

    return body
