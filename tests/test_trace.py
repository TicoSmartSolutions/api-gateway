"""Tests of ``app/middlewares/trace.py`` (the ``trace_id`` of every request)."""

import json

import httpx
from app.middlewares.trace import trace_middleware
from vehicle_debts_common.tracing import TraceMiddleware

from tests.support import (
    ORDER_ID,
    TRACE_ID_HEADER,
    TRACEPARENT_HEADER,
    UpstreamStub,
)

CLIENT_TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
CLIENT_TRACEPARENT = f"00-{CLIENT_TRACE_ID}-00f067aa0ba902b7-01"
ORDER_PATH = f"/api/v1/pedidos/{ORDER_ID}"


def test_etapa_de_rastreio_ignora_o_codigo_enviado_pelo_cliente() -> None:
    """A etapa de rastreio do gateway é configurada para não aceitar o código enviado pelo cliente.
    A etapa de rastreio do gateway é configurada para não aceitar o código enviado pelo cliente."""

    # Arrange / Act
    middleware = trace_middleware()

    # Assert
    assert middleware.cls is TraceMiddleware
    assert middleware.kwargs == {"accept_incoming": False}


async def test_toda_resposta_devolve_o_trace_id_do_pedido(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Toda resposta devolve o código de rastreio do pedido, para o app mostrar em caso de erro."""

    # Arrange
    upstream.respond("GET", ORDER_PATH, 200, "{}")

    # Act
    response = await client.get(ORDER_PATH)

    # Assert
    assert len(response.headers[TRACE_ID_HEADER]) == 32


async def test_codigo_de_rastreio_enviado_pelo_cliente_e_ignorado(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """O cliente não escolhe o código de rastreio: o gateway cria um novo para cada pedido."""

    # Arrange
    upstream.respond("GET", ORDER_PATH, 200, "{}")

    # Act
    response = await client.get(ORDER_PATH, headers={TRACEPARENT_HEADER: CLIENT_TRACEPARENT})

    # Assert
    assert response.headers[TRACE_ID_HEADER] != CLIENT_TRACE_ID
    assert CLIENT_TRACE_ID not in upstream.calls()[0].headers[TRACEPARENT_HEADER]


async def test_o_mesmo_trace_id_da_resposta_acompanha_o_pedido_enviado_a_api_dona(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """O código de rastreio devolvido ao cliente é o mesmo que segue para a API dona."""

    # Arrange
    upstream.respond("GET", ORDER_PATH, 200, "{}")

    # Act
    response = await client.get(ORDER_PATH)

    # Assert
    forwarded = upstream.calls()[0].headers[TRACEPARENT_HEADER]
    assert forwarded.split("-")[1] == response.headers[TRACE_ID_HEADER]


async def test_cada_pedido_recebe_um_trace_id_diferente(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Dois pedidos seguidos recebem códigos de rastreio diferentes."""

    # Arrange
    upstream.respond("GET", ORDER_PATH, 200, "{}")

    # Act
    first = await client.get(ORDER_PATH)
    second = await client.get(ORDER_PATH)

    # Assert
    assert first.headers[TRACE_ID_HEADER] != second.headers[TRACE_ID_HEADER]


async def test_erro_devolve_no_corpo_o_mesmo_trace_id_do_cabecalho(
    client: httpx.AsyncClient,
) -> None:
    """Numa resposta de erro, o código de rastreio do corpo é o mesmo do cabeçalho."""

    # Arrange / Act
    response = await client.get("/nao-existe")

    # Assert
    assert json.loads(response.content)["trace_id"] == response.headers[TRACE_ID_HEADER]
