"""Tests of the journey in the gateway: one ``trace_id`` per journey, ``protocol_id`` in the logs
and ``request_received`` on arrival (FEAT-002, T-03).

The upstream APIs are simulated: they answer ``X-Trace-Id`` and ``X-Protocol-Id`` as the internal
services do, and the gateway must answer the client with the journey ``trace_id`` only.
"""

import dataclasses
import json
import logging
from http import HTTPStatus
from typing import Final

import httpx
import pytest
from app.middlewares.journey import JourneyMiddleware
from app.settings import Settings
from starlette.types import Message, Receive, Scope, Send
from vehicle_debts_common.tracing import current_protocol_id, new_trace_context, use_trace_context

from tests.conftest import AppFactory
from tests.support import (
    CONSULTA_BODY,
    JOURNEY_HEADERS,
    JOURNEY_TRACE_ID,
    ORDER_ID,
    PROTOCOL_ID,
    PROTOCOL_ID_HEADER,
    SIMULATION_BODY,
    STANDARD_ERROR_BODY,
    TRACE_ID_HEADER,
    TRACEPARENT_HEADER,
    LogCollector,
    UpstreamStub,
    assert_standard_error,
    gateway_client,
    json_headers,
    order_body,
    order_headers,
)

CONSULTA_PATH: Final = f"/api/v1/consultas/{PROTOCOL_ID}"
SIMULATION_PATH: Final = f"{CONSULTA_PATH}/pagamentos"
ORDER_PATH: Final = f"/api/v1/pedidos/{ORDER_ID}"
PAY_PATH: Final = f"{ORDER_PATH}/pagamentos"
WEBHOOK_PATH: Final = "/webhooks/pix-bank"
ORDERS_PATH: Final = "/api/v1/pedidos"
RECEIVED: Final = "request_received"
COMPLETED: Final = "request_completed"
CALL_SUCCEEDED: Final = "external call succeeded"
CALL_FAILED: Final = "external call failed"
CONNECTION_REFUSED: Final = httpx.ConnectError("refused")


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("GET", CONSULTA_PATH, {}),
        ("GET", ORDER_PATH, {}),
        ("POST", PAY_PATH, {"content": b'{"forma": "PIX"}', "headers": order_headers()}),
        ("POST", ORDERS_PATH, {"json": order_body(), "headers": order_headers()}),
        ("POST", WEBHOOK_PATH, {"content": b'{"id": "1"}'}),
    ],
)
async def test_pedidos_seguintes_respondem_com_o_trace_id_da_jornada_sem_expor_o_protocolo_interno(
    client: httpx.AsyncClient,
    upstream: UpstreamStub,
    method: str,
    path: str,
    kwargs: dict[str, object],
) -> None:
    """Acompanhamento, pedido, pagamento e webhook respondem com o código de rastreio da consulta
    original, e o cabeçalho interno do protocolo não chega ao cliente."""

    # Arrange
    upstream.respond(method, path, 202, "{}", JOURNEY_HEADERS)

    # Act
    response = await client.request(method, path, **kwargs)  # type: ignore[arg-type]

    # Assert
    assert response.headers[TRACE_ID_HEADER] == JOURNEY_TRACE_ID
    assert PROTOCOL_ID_HEADER not in response.headers


async def test_erro_da_api_dona_tambem_leva_o_trace_id_da_jornada_no_corpo_e_no_cabecalho(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Uma resposta de erro da API dona também entra na jornada: corpo e cabeçalho trazem o mesmo
    código de rastreio da consulta original."""

    # Arrange
    upstream.respond("GET", ORDER_PATH, 404, STANDARD_ERROR_BODY, JOURNEY_HEADERS)

    # Act
    response = await client.get(ORDER_PATH)

    # Assert
    body = assert_standard_error(response, HTTPStatus.NOT_FOUND, "NAO_ENCONTRADO")
    assert body["trace_id"] == JOURNEY_TRACE_ID


async def test_consulta_nova_responde_com_a_jornada_e_a_simulacao_sai_dentro_dela(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """A junção entra na jornada antes de chamar a simulação: ela sai com o mesmo código de
    rastreio e o protocolo da consulta."""

    # Arrange
    upstream.respond("POST", "/api/v1/consultas", 200, CONSULTA_BODY, JOURNEY_HEADERS)
    upstream.respond("GET", SIMULATION_PATH, 200, SIMULATION_BODY, JOURNEY_HEADERS)

    # Act
    response = await client.post(
        "/api/v1/consultas", content=b'{"placa": "ABC1D23"}', headers=json_headers()
    )

    # Assert
    simulation = upstream.calls(SIMULATION_PATH)[0]
    assert response.headers[TRACE_ID_HEADER] == JOURNEY_TRACE_ID
    assert simulation.headers[TRACEPARENT_HEADER].split("-")[1] == JOURNEY_TRACE_ID
    assert simulation.headers[PROTOCOL_ID_HEADER] == PROTOCOL_ID


async def test_linha_de_chegada_traz_o_codigo_provisorio_e_as_seguintes_o_da_jornada(
    client: httpx.AsyncClient, upstream: UpstreamStub, log_lines: LogCollector
) -> None:
    """A chegada é gravada com um código provisório; depois da resposta da API dona as linhas
    seguem na jornada e guardam o código anterior em ``request_trace_id``."""

    # Arrange
    upstream.respond("GET", CONSULTA_PATH, 202, "{}", JOURNEY_HEADERS)

    # Act
    await client.get(CONSULTA_PATH)

    # Assert
    received_context = log_lines.find(RECEIVED).context
    completed_context = log_lines.find(COMPLETED).context
    assert received_context["trace_id"] != JOURNEY_TRACE_ID
    assert completed_context["trace_id"] == JOURNEY_TRACE_ID
    assert completed_context["request_trace_id"] == received_context["trace_id"]
    assert completed_context["protocol_id"] == PROTOCOL_ID


async def test_pedido_chegando_e_gravado_antes_dos_logs_das_apis_chamadas(
    client: httpx.AsyncClient, upstream: UpstreamStub, log_lines: LogCollector
) -> None:
    """O gateway grava ``request_received`` na chegada, antes da chamada à API dona e da conclusão,
    só com o método e o modelo da rota."""

    # Arrange
    upstream.respond("GET", CONSULTA_PATH, 202, "{}", JOURNEY_HEADERS)

    # Act
    await client.get(CONSULTA_PATH)

    # Assert
    assert log_lines.messages() == [RECEIVED, CALL_SUCCEEDED, COMPLETED]
    received = log_lines.find(RECEIVED)
    assert received.fields["method"] == "GET"
    assert received.fields["route"] == "/api/v1/consultas/{protocolo}"
    assert "status_code" not in received.fields


async def test_nenhum_identificador_e_gravado_a_mao_nas_linhas_do_gateway(
    client: httpx.AsyncClient, upstream: UpstreamStub, log_lines: LogCollector
) -> None:
    """O protocolo só chega aos logs pelo contexto: nenhuma linha o leva escrito na mensagem ou
    nos campos próprios."""

    # Arrange
    upstream.respond("GET", CONSULTA_PATH, 200, CONSULTA_BODY, JOURNEY_HEADERS)
    upstream.fail("GET", SIMULATION_PATH, CONNECTION_REFUSED)

    # Act
    await client.get(CONSULTA_PATH)

    # Assert
    assert "payment_simulation_unavailable" in log_lines.messages()
    assert all(PROTOCOL_ID not in str(line.fields) for line in log_lines.lines)
    assert log_lines.find("payment_simulation_unavailable").context["protocol_id"] == PROTOCOL_ID


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("GET", CONSULTA_PATH, {}),
        ("GET", SIMULATION_PATH, {}),
        ("POST", ORDERS_PATH, {"json": order_body(), "headers": order_headers()}),
    ],
)
async def test_api_dona_fora_do_ar_ainda_deixa_o_protocolo_nos_logs_sem_mudar_o_trace_id(
    client: httpx.AsyncClient,
    upstream: UpstreamStub,
    log_lines: LogCollector,
    method: str,
    path: str,
    kwargs: dict[str, object],
) -> None:
    """Com a API dona fora do ar, o protocolo do endereço ou do corpo continua nos logs, e o
    código de rastreio segue o do próprio pedido."""

    # Arrange
    upstream.fail(method, path, CONNECTION_REFUSED)

    # Act
    response = await client.request(method, path, **kwargs)  # type: ignore[arg-type]

    # Assert
    failed = log_lines.find(CALL_FAILED).context
    completed = log_lines.find(COMPLETED).context
    assert response.status_code == HTTPStatus.BAD_GATEWAY
    assert failed["protocol_id"] == completed["protocol_id"] == PROTOCOL_ID
    assert completed["trace_id"] == response.headers[TRACE_ID_HEADER]
    assert "request_trace_id" not in completed


async def test_corpo_do_pedido_chega_inalterado_a_api_dona_depois_de_ler_o_protocolo(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Ler o protocolo do corpo não altera o que a API dona recebe."""

    # Arrange
    upstream.respond("POST", ORDERS_PATH, 201, "{}", JOURNEY_HEADERS)
    raw_body = json.dumps(order_body(), separators=(",", ":")).encode()

    # Act
    await client.post(ORDERS_PATH, content=raw_body, headers=order_headers())

    # Assert
    assert upstream.calls(ORDERS_PATH)[0].content == raw_body


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("GET", "/api/v1/consultas/nao-e-um-protocolo", {}),
        (
            "POST",
            ORDERS_PATH,
            {"json": {**order_body(), "protocolo": "x"}, "headers": order_headers()},
        ),
    ],
)
async def test_protocolo_invalido_continua_dando_400_com_trace_proprio_e_sem_protocolo_nos_logs(
    client: httpx.AsyncClient,
    upstream: UpstreamStub,
    log_lines: LogCollector,
    method: str,
    path: str,
    kwargs: dict[str, object],
) -> None:
    """Um protocolo inválido é recusado com 400 antes de chegar às APIs, com o código de rastreio
    do próprio pedido e sem nenhum protocolo nos logs."""

    # Arrange / Act
    response = await client.request(method, path, **kwargs)  # type: ignore[arg-type]

    # Assert
    assert_standard_error(response, HTTPStatus.BAD_REQUEST, "ID_INVALIDO")
    completed = log_lines.find(COMPLETED).context
    assert completed["trace_id"] == response.headers[TRACE_ID_HEADER]
    assert "protocol_id" not in completed
    assert upstream.calls() == []


async def test_cabecalhos_de_jornada_enviados_pelo_cliente_sao_ignorados(
    client: httpx.AsyncClient, upstream: UpstreamStub, log_lines: LogCollector
) -> None:
    """O cliente não escolhe o protocolo dos logs nem o código de rastreio: ``X-Protocol-Id`` e
    ``X-Trace-Id`` enviados por ele não são usados nem repassados."""

    # Arrange
    upstream.respond("GET", ORDER_PATH, 200, "{}")
    headers = {PROTOCOL_ID_HEADER: PROTOCOL_ID, TRACE_ID_HEADER: JOURNEY_TRACE_ID}

    # Act
    response = await client.get(ORDER_PATH, headers=headers)

    # Assert
    forwarded = upstream.calls(ORDER_PATH)[0].headers
    assert PROTOCOL_ID_HEADER not in forwarded
    assert PROTOCOL_ID_HEADER not in response.headers
    assert response.headers[TRACE_ID_HEADER] != JOURNEY_TRACE_ID
    assert "protocol_id" not in log_lines.find(COMPLETED).context


async def test_resposta_da_api_dona_sem_cabecalhos_de_jornada_mantem_o_trace_do_pedido(
    client: httpx.AsyncClient, upstream: UpstreamStub, log_lines: LogCollector
) -> None:
    """Se a API dona não devolve a jornada, nada muda: o pedido segue com o próprio código."""

    # Arrange
    upstream.respond("GET", ORDER_PATH, 200, "{}")

    # Act
    response = await client.get(ORDER_PATH)

    # Assert
    completed = log_lines.find(COMPLETED).context
    assert completed["trace_id"] == response.headers[TRACE_ID_HEADER]
    assert "request_trace_id" not in completed


async def test_pedido_barrado_pela_validacao_tem_o_registro_de_chegada(
    client: httpx.AsyncClient, log_lines: LogCollector
) -> None:
    """Um pedido recusado pela validação também aparece com ``request_received``, antes da
    conclusão."""

    # Arrange / Act
    await client.post("/api/v1/consultas", content=b"x", headers=json_headers())

    # Assert
    assert log_lines.messages() == [RECEIVED, COMPLETED]
    assert log_lines.find(RECEIVED).fields["route"] == "/api/v1/consultas"


async def test_pedido_barrado_pelo_limite_de_uso_tem_o_registro_de_chegada(
    make_app: AppFactory,
    settings: Settings,
    upstream: UpstreamStub,
    log_lines: LogCollector,
) -> None:
    """Um pedido barrado pelo limite de uso (429) também aparece com ``request_received``."""

    # Arrange
    limited = dataclasses.replace(settings, rate_limit_per_minute=1)
    upstream.respond("GET", ORDER_PATH, 200, "{}")

    # Act
    async with gateway_client(make_app(limited)) as limited_client:
        await limited_client.get(ORDER_PATH)
        blocked = await limited_client.get(ORDER_PATH)

    # Assert
    assert blocked.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert log_lines.messages().count(RECEIVED) == 2
    assert log_lines.messages()[-2:] == [RECEIVED, COMPLETED]


async def test_verificacao_de_saude_grava_a_chegada_so_no_nivel_de_depuracao(
    client: httpx.AsyncClient, log_lines: LogCollector
) -> None:
    """A verificação de saúde grava a chegada só em DEBUG, para não poluir o log normal."""

    # Arrange / Act
    await client.get("/health")

    # Assert
    assert log_lines.find(RECEIVED).level == logging.DEBUG


@dataclasses.dataclass
class AppProbe:
    """Records what the wrapped application of the middleware received."""

    calls: int = 0
    body: bytes | None = None
    protocol_id: str | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Reads the body it was handed and notes the protocol bound at that moment."""

        self.calls += 1
        self.protocol_id = current_protocol_id()
        message = await receive()
        self.body = message["body"]


async def _run_middleware(probe: AppProbe, receive: Receive) -> list[Message]:
    """Sends ``POST /api/v1/pedidos`` through the middleware alone; returns what it sent."""

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {"type": "http", "method": "POST", "path": ORDERS_PATH}
    with use_trace_context(new_trace_context()):
        await JourneyMiddleware(probe)(scope, receive, send)

    return sent


def _single_message(body: bytes) -> Receive:
    """Builds a ``receive`` that delivers the whole body in one message."""

    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"[]", id="lista"),
        pytest.param(b'"texto"', id="texto"),
        pytest.param(b'{"protocolo": 123}', id="protocolo-numerico"),
    ],
)
async def test_corpo_sem_protocolo_em_texto_segue_como_veio_e_sem_protocolo(body: bytes) -> None:
    """O pedido traz um conteúdo sem o protocolo em formato de texto; ele segue como veio, sem
    protocolo."""

    # Arrange
    probe = AppProbe()

    # Act
    sent = await _run_middleware(probe, _single_message(body))

    # Assert
    assert probe.calls == 1
    assert probe.body == body
    assert probe.protocol_id is None
    assert sent == []


async def test_corpo_quebrado_segue_como_veio_e_nenhum_protocolo_vai_para_o_registro() -> None:
    """O corpo de um pedido chega quebrado; o pedido segue como veio e nenhum protocolo vai para o
    registro."""

    # Arrange
    probe = AppProbe()
    broken_body = b'{"protocolo": "0b8f'

    # Act
    sent = await _run_middleware(probe, _single_message(broken_body))

    # Assert
    assert probe.calls == 1
    assert probe.body == broken_body
    assert probe.protocol_id is None
    assert sent == []


async def test_cliente_desiste_no_meio_do_envio_e_o_pedido_nao_e_levado_adiante() -> None:
    """O cliente desiste no meio do envio; o pedido não é levado adiante."""

    # Arrange
    probe = AppProbe()

    async def disconnected() -> Message:
        return {"type": "http.disconnect"}

    # Act
    sent = await _run_middleware(probe, disconnected)

    # Assert
    assert probe.calls == 0
    assert sent == []
