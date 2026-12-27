"""Tests of ``app/proxy.py``."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Mapping
from http import HTTPStatus
from typing import Final

import httpx
import pytest
from app.endpoints import PUBLIC_ENDPOINTS
from app.errors import ApiError
from app.proxy import (
    DESTINATIONS,
    ORDER_WRITE_TIMEOUT_SECONDS,
    READ_TIMEOUT_SECONDS,
    WEBHOOK_TIMEOUT_SECONDS,
    Destination,
    OutgoingRequest,
    ProxyService,
    Upstream,
    UpstreamResponse,
    ensure_destinations,
    pick_headers,
)
from starlette.requests import Request
from starlette.types import Message, Receive
from vehicle_debts_common.circuit_breaker import BreakerState, CircuitBreaker
from vehicle_debts_common.clock import SystemClock
from vehicle_debts_common.http import build_http_client
from vehicle_debts_common.tracing import new_trace_context, use_trace_context

from tests.support import (
    CHECKOUT_PORT,
    DEBTS_SEARCH_PORT,
    ORDER_ID,
    PAYMENTS_PORT,
    PROTOCOL_ID,
    STANDARD_ERROR_BODY,
    UpstreamStub,
)

BASE_URLS: Final = {
    Upstream.DEBTS_SEARCH: f"http://debts.local:{DEBTS_SEARCH_PORT}",
    Upstream.PAYMENTS: f"http://payments.local:{PAYMENTS_PORT}",
    Upstream.CHECKOUT: f"http://checkout.local:{CHECKOUT_PORT}",
}
CONSULTA_PATH: Final = "/api/v1/consultas"
CONSULTA_GET_PATH: Final = f"/api/v1/consultas/{PROTOCOL_ID}"
OPTIONS_PATH: Final = f"/api/v1/consultas/{PROTOCOL_ID}/pagamentos"
BREAKER_THRESHOLD: Final = 3
FAST_TIMEOUT_SECONDS: Final = 0.05
BROWSER_BUDGET_SECONDS: Final = 20.0
RETRY_AFTER_SECONDS: Final = "17"


@pytest.fixture
async def proxy(upstream: UpstreamStub) -> AsyncIterator[ProxyService]:
    """Proxy with default breakers, talking to the scripted upstreams."""

    client = build_http_client(transport=upstream.transport, propagate_protocol=True)
    yield ProxyService(client, BASE_URLS)
    await client.aclose()


def _single_body(body: bytes) -> Receive:
    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def _new_breaker(name: str) -> CircuitBreaker:
    return CircuitBreaker(name, SystemClock())


# --- Destinations table -------------------------------------------------------------------------


def test_toda_rota_publica_tem_um_destino_e_nenhum_destino_sobra() -> None:
    """Cada rota aberta ao público tem exatamente um destino definido, sem destinos a mais."""

    # Arrange / Act
    ensure_destinations(PUBLIC_ENDPOINTS, DESTINATIONS)

    # Assert
    assert DESTINATIONS.keys() == {endpoint.name for endpoint in PUBLIC_ENDPOINTS}


def test_rota_publica_sem_destino_impede_o_gateway_de_subir() -> None:
    """Uma rota pública sem API dona definida impede o gateway de subir."""

    # Arrange
    destinations = {k: v for k, v in DESTINATIONS.items() if k != "pedido.get"}

    # Act / Assert
    with pytest.raises(ValueError, match=r"pedido\.get"):
        ensure_destinations(PUBLIC_ENDPOINTS, destinations)


def test_destino_sem_rota_publica_impede_o_gateway_de_subir() -> None:
    """Um destino que não corresponde a nenhuma rota pública impede o gateway de subir."""

    # Arrange
    destinations = {**DESTINATIONS, "rota.fantasma": DESTINATIONS["pedido.get"]}

    # Act / Assert
    with pytest.raises(ValueError, match=r"rota\.fantasma"):
        ensure_destinations(PUBLIC_ENDPOINTS, destinations)


@pytest.mark.parametrize(
    ("name", "upstream", "timeout"),
    [
        ("consulta.create", Upstream.DEBTS_SEARCH, READ_TIMEOUT_SECONDS),
        ("consulta.get", Upstream.DEBTS_SEARCH, READ_TIMEOUT_SECONDS),
        ("consulta.payment_options", Upstream.PAYMENTS, READ_TIMEOUT_SECONDS),
        ("pagamento.card_gateway", Upstream.PAYMENTS, READ_TIMEOUT_SECONDS),
        ("pedido.create", Upstream.PAYMENTS, ORDER_WRITE_TIMEOUT_SECONDS),
        ("pedido.pay", Upstream.PAYMENTS, ORDER_WRITE_TIMEOUT_SECONDS),
        ("pedido.get", Upstream.PAYMENTS, READ_TIMEOUT_SECONDS),
        ("webhook.receive", Upstream.CHECKOUT, WEBHOOK_TIMEOUT_SECONDS),
    ],
)
def test_cada_rota_vai_para_a_api_dona_com_o_prazo_combinado(
    name: str, upstream: Upstream, timeout: float
) -> None:
    """Cada rota pública é enviada à API dona dela com o prazo máximo combinado, menor que o do
    site."""

    # Arrange / Act
    destination = DESTINATIONS[name]

    # Assert
    assert destination.upstream is upstream
    assert destination.timeout_seconds == timeout
    assert destination.timeout_seconds < BROWSER_BUDGET_SECONDS


# --- Construction -------------------------------------------------------------------------------


def test_servico_sem_endereco_de_uma_api_usada_nao_e_criado() -> None:
    """O serviço não é criado quando falta o endereço de uma das APIs usadas pelas rotas."""

    # Arrange
    incomplete = {k: v for k, v in BASE_URLS.items() if k is not Upstream.CHECKOUT}

    # Act / Assert
    with pytest.raises(ValueError, match="checkout"):
        ProxyService(httpx.AsyncClient(), incomplete)


def test_servico_com_destinos_diferentes_das_rotas_nao_e_criado() -> None:
    """O serviço não é criado quando a tabela de destinos não bate com as rotas públicas."""

    # Arrange
    destinations: Mapping[str, Destination] = {"pedido.get": DESTINATIONS["pedido.get"]}

    # Act / Assert
    with pytest.raises(ValueError, match="out of sync"):
        ProxyService(httpx.AsyncClient(), BASE_URLS, destinations=destinations)


# --- Request forwarding -------------------------------------------------------------------------


async def test_pedido_e_enviado_a_api_dona_com_o_corpo_exato_e_o_rastreio(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """A consulta chega à API de débitos com o corpo exatamente como veio e com o código de
    rastreio."""

    # Arrange
    raw_body = b'{ "placa":   "ABC1D23" }\n'
    upstream.respond("POST", CONSULTA_PATH, HTTPStatus.ACCEPTED, "{}")
    trace = new_trace_context()
    outgoing = OutgoingRequest(body=raw_body, headers={"content-type": "application/json"})

    # Act
    with use_trace_context(trace):
        response = await proxy.call("consulta.create", outgoing)

    # Assert
    sent = upstream.calls()[0]
    assert response.status_code == HTTPStatus.ACCEPTED
    assert sent.url.host == "debts.local"
    assert sent.url.port == DEBTS_SEARCH_PORT
    assert sent.content == raw_body
    assert sent.headers["traceparent"].split("-")[1] == trace.trace_id


async def test_pedido_sem_corpo_e_enviado_sem_corpo(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Um pedido de leitura, sem corpo, é enviado à API dona também sem corpo."""

    # Arrange
    upstream.respond("GET", CONSULTA_GET_PATH, body="{}")
    outgoing = OutgoingRequest(path_params={"protocolo": PROTOCOL_ID})

    # Act
    await proxy.call("consulta.get", outgoing)

    # Assert
    assert upstream.calls()[0].content == b""


async def test_identificadores_do_endereco_sao_codificados_antes_de_ir_para_a_api_dona(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Um identificador com caracteres especiais é codificado e não altera o caminho da API dona."""

    # Arrange
    upstream.respond("POST", "/webhooks/a/b?c", 200, "ok")
    outgoing = OutgoingRequest(path_params={"gateway": "a/b?c"})

    # Act
    await proxy.call("webhook.receive", outgoing)

    # Assert
    sent = upstream.calls()[0]
    assert sent.url.raw_path == b"/webhooks/a%2Fb%3Fc"
    assert sent.url.query == b""


async def test_so_os_cabecalhos_permitidos_sao_repassados_a_api_dona(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Somente os cabeçalhos permitidos seguem para a API dona; cookies e credenciais ficam de
    fora."""

    # Arrange
    upstream.respond("POST", CONSULTA_PATH, 200, "{}")
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": CONSULTA_PATH,
            "path_params": {},
            "headers": [
                (b"content-type", b"application/json"),
                (b"accept", b"application/json"),
                (b"idempotency-key", b"key-1"),
                (b"x-signature", b"sig"),
                (b"x-timestamp", b"1715300000"),
                (b"cookie", b"session=secret"),
                (b"authorization", b"Bearer secret"),
                (b"x-forwarded-for", b"10.0.0.9"),
            ],
        },
        receive=_single_body(b"{}"),
    )

    # Act
    outgoing = await OutgoingRequest.from_request(request)
    await proxy.call("consulta.create", outgoing)

    # Assert
    sent = upstream.calls()[0].headers
    assert sent["idempotency-key"] == "key-1"
    assert sent["x-signature"] == "sig"
    assert sent["x-timestamp"] == "1715300000"
    for blocked in ("cookie", "authorization", "x-forwarded-for"):
        assert blocked not in sent


def test_busca_de_cabecalhos_ignora_maiusculas_e_devolve_so_os_pedidos() -> None:
    """A seleção de cabeçalhos não diferencia maiúsculas de minúsculas e devolve só os pedidos."""

    # Arrange
    headers = {"Accept": "text/plain", "COOKIE": "x", "X-Timestamp": "1"}

    # Act
    picked = pick_headers(headers, ("accept", "x-timestamp", "x-signature"))

    # Assert
    assert picked == {"accept": "text/plain", "x-timestamp": "1"}


# --- Responses ----------------------------------------------------------------------------------


async def test_resposta_de_sucesso_passa_byte_a_byte_com_o_tipo_de_conteudo(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Uma resposta de sucesso da API dona chega ao cliente exatamente como foi escrita."""

    # Arrange
    body = '{"valor": 1800.00}'
    upstream.respond(
        "GET", CONSULTA_GET_PATH, 200, body, {"Content-Type": "application/json", "X-Secret": "1"}
    )

    # Act
    response = await proxy.forward(
        "consulta.get", OutgoingRequest(path_params={"protocolo": PROTOCOL_ID})
    )

    # Assert
    assert response.body == body.encode()
    assert response.headers["content-type"] == "application/json"
    assert "x-secret" not in response.headers


async def test_erro_no_formato_padrao_da_api_dona_passa_com_o_trace_id_do_pedido_atual(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Um erro da API dona passa com o mesmo status e mensagem, mas com o código de rastreio do
    pedido."""

    # Arrange
    upstream.respond("GET", CONSULTA_GET_PATH, 404, STANDARD_ERROR_BODY)
    trace = new_trace_context()

    # Act
    with use_trace_context(trace):
        response = await proxy.forward(
            "consulta.get", OutgoingRequest(path_params={"protocolo": PROTOCOL_ID})
        )

    # Assert
    body = json.loads(response.body)
    assert response.status_code == HTTPStatus.NOT_FOUND
    assert body["erro"]["codigo"] == "NAO_ENCONTRADO"
    assert body["trace_id"] == trace.trace_id


async def test_erro_padrao_repassa_o_tempo_de_espera_da_api_dona(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Quando a API dona pede para esperar, o tempo de espera chega ao cliente."""

    # Arrange
    body = json.dumps({"erro": {"codigo": "LIMITE_EXCEDIDO", "mensagem": "Espere."}})
    upstream.respond(
        "POST", CONSULTA_PATH, 429, body, {"Retry-After": RETRY_AFTER_SECONDS, "X-Other": "1"}
    )

    # Act
    response = await proxy.forward("consulta.create", OutgoingRequest())

    # Assert
    assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert response.headers["retry-after"] == RETRY_AFTER_SECONDS
    assert "x-other" not in response.headers


@pytest.mark.parametrize(
    "body",
    [
        "<html>Bad Request</html>",
        "[1, 2]",
        '{"erro": "texto"}',
        '{"erro": {"codigo": 1, "mensagem": "x"}}',
        '{"erro": {"codigo": "X", "mensagem": null}}',
        '{"mensagem": "sem erro"}',
        "",
    ],
)
async def test_erro_de_cliente_fora_do_padrao_mantem_o_status_e_vira_erro_padrao(
    proxy: ProxyService, upstream: UpstreamStub, body: str
) -> None:
    """Um erro 4xx com corpo fora do padrão mantém o status e é trocado por uma mensagem padrão."""

    # Arrange
    upstream.respond("GET", CONSULTA_GET_PATH, 422, body, {"Retry-After": RETRY_AFTER_SECONDS})
    outgoing = OutgoingRequest(path_params={"protocolo": PROTOCOL_ID})

    # Act
    response = await proxy.forward("consulta.get", outgoing)

    # Assert
    payload = json.loads(response.body)
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert payload["erro"]["codigo"] == "ERRO_HTTP"
    assert payload["protocolo"] == PROTOCOL_ID
    assert len(payload["trace_id"]) == 32
    assert response.headers["retry-after"] == RETRY_AFTER_SECONDS


@pytest.mark.parametrize("status", [500, 503, 302])
async def test_erro_de_servidor_ou_resposta_estranha_da_api_dona_vira_502(
    proxy: ProxyService, upstream: UpstreamStub, status: int
) -> None:
    """Falha de servidor ou resposta estranha da API dona vira um aviso de serviço indisponível."""

    # Arrange
    upstream.respond(
        "GET", CONSULTA_GET_PATH, status, STANDARD_ERROR_BODY if status == 302 else "boom"
    )
    outgoing = OutgoingRequest(path_params={"protocolo": PROTOCOL_ID})

    # Act
    response = await proxy.forward("consulta.get", outgoing)

    # Assert
    payload = json.loads(response.body)
    assert response.status_code == HTTPStatus.BAD_GATEWAY
    assert payload["erro"]["codigo"] == "SERVICO_INDISPONIVEL"
    assert payload["protocolo"] == PROTOCOL_ID
    assert "boom" not in response.body.decode()


async def test_erro_de_servidor_no_formato_padrao_mantem_o_status_e_a_mensagem(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Um erro de servidor já no formato padrão é repassado com o mesmo status e a mesma mensagem.
    Um erro de servidor já no formato padrão é repassado com o mesmo status e a mesma mensagem."""

    # Arrange
    upstream.respond("POST", CONSULTA_PATH, 503, STANDARD_ERROR_BODY)

    # Act
    response = await proxy.forward("consulta.create", OutgoingRequest())

    # Assert
    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert json.loads(response.body)["erro"]["mensagem"] == "Consulta não encontrada."


def test_resposta_de_sucesso_so_vale_para_status_2xx() -> None:
    """Somente respostas da faixa 2xx são tratadas como sucesso."""

    # Arrange
    statuses = {199: False, 200: True, 299: True, 300: False, 404: False}

    # Act
    results = {s: UpstreamResponse(s, b"", {}).is_success for s in statuses}

    # Assert
    assert results == statuses


# --- Failures (TC-18) ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("recusou"), httpx.ReadError("caiu"), httpx.RemoteProtocolError("lixo")],
)
async def test_api_fora_do_ar_vira_502_com_o_protocolo(
    proxy: ProxyService, upstream: UpstreamStub, error: Exception
) -> None:
    """Quando a API dona está fora do ar, o cliente recebe aviso de indisponibilidade com o
    protocolo."""

    # Arrange
    upstream.fail("GET", CONSULTA_GET_PATH, error)
    outgoing = OutgoingRequest(path_params={"protocolo": PROTOCOL_ID})

    # Act
    with pytest.raises(ApiError) as caught:
        await proxy.call("consulta.get", outgoing)

    # Assert
    assert caught.value.status_code == HTTPStatus.BAD_GATEWAY
    assert caught.value.codigo == "SERVICO_INDISPONIVEL"
    assert caught.value.protocolo == PROTOCOL_ID


async def test_api_que_estoura_o_tempo_da_rede_vira_504(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Quando a API dona estoura o tempo da conexão, o cliente recebe aviso de serviço lento."""

    # Arrange
    upstream.fail("GET", CONSULTA_GET_PATH, httpx.ReadTimeout("lento"))
    outgoing = OutgoingRequest(path_params={"protocolo": PROTOCOL_ID})

    # Act
    with pytest.raises(ApiError) as caught:
        await proxy.call("consulta.get", outgoing)

    # Assert
    assert caught.value.status_code == HTTPStatus.GATEWAY_TIMEOUT
    assert caught.value.codigo == "SERVICO_LENTO"
    assert caught.value.protocolo == PROTOCOL_ID


async def test_api_que_passa_do_prazo_do_gateway_vira_504(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Quando a API dona demora mais que o prazo do gateway, o cliente recebe aviso de serviço
    lento."""

    # Arrange
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200)

    client = build_http_client(transport=httpx.MockTransport(slow))
    slow_proxy = ProxyService(client, BASE_URLS)

    # Act
    with pytest.raises(ApiError) as caught:
        await slow_proxy.call(
            "consulta.create", OutgoingRequest(), timeout_seconds=FAST_TIMEOUT_SECONDS
        )
    await client.aclose()

    # Assert
    assert caught.value.status_code == HTTPStatus.GATEWAY_TIMEOUT
    assert caught.value.codigo == "SERVICO_LENTO"


# --- Circuit breaker (TC-15, TC-14) -------------------------------------------------------------


async def test_falhas_de_rede_seguidas_abrem_o_circuito_e_o_pedido_seguinte_nem_sai(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Depois de três falhas de rede seguidas, os pedidos passam a ser recusados sem chamar a API.
    Depois de três falhas de rede seguidas, os pedidos passam a ser recusados sem chamar a API."""

    # Arrange
    upstream.fail("POST", CONSULTA_PATH, httpx.ConnectError("fora"))
    for _ in range(BREAKER_THRESHOLD):
        with pytest.raises(ApiError):
            await proxy.call("consulta.create", OutgoingRequest())
    calls_before = len(upstream.calls())

    # Act
    with pytest.raises(ApiError) as caught:
        await proxy.call("consulta.create", OutgoingRequest())

    # Assert
    assert caught.value.status_code == HTTPStatus.BAD_GATEWAY
    assert caught.value.codigo == "SERVICO_INDISPONIVEL"
    assert len(upstream.calls()) == calls_before


async def test_tempos_esgotados_seguidos_tambem_abrem_o_circuito(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Depois de três tempos esgotados seguidos, o circuito abre e a resposta passa a ser de
    indisponível."""

    # Arrange
    upstream.fail("POST", CONSULTA_PATH, httpx.ReadTimeout("lento"))
    for _ in range(BREAKER_THRESHOLD):
        with pytest.raises(ApiError):
            await proxy.call("consulta.create", OutgoingRequest())

    # Act
    with pytest.raises(ApiError) as caught:
        await proxy.call("consulta.create", OutgoingRequest())

    # Assert
    assert caught.value.status_code == HTTPStatus.BAD_GATEWAY
    assert len(upstream.calls()) == BREAKER_THRESHOLD


@pytest.mark.parametrize("status", [400, 404, 409, 429, 500, 502, 503])
async def test_resposta_de_erro_da_api_nao_conta_para_abrir_o_circuito(
    proxy: ProxyService, upstream: UpstreamStub, status: int
) -> None:
    """Respostas de erro da API dona, mesmo repetidas, não derrubam o circuito: a API está
    respondendo."""

    # Arrange
    upstream.respond("POST", CONSULTA_PATH, status, "erro")
    attempts = BREAKER_THRESHOLD * 2

    # Act
    responses = [await proxy.call("consulta.create", OutgoingRequest()) for _ in range(attempts)]

    # Assert
    assert [r.status_code for r in responses] == [status] * attempts
    assert len(upstream.calls()) == attempts


async def test_cabecalho_que_nao_pode_ser_enviado_nao_conta_para_abrir_o_circuito(
    upstream: UpstreamStub,
) -> None:
    """Um cabeçalho impossível de enviar é falha nossa e não abre o circuito para os outros
    clientes."""

    # Arrange
    breaker = _new_breaker("gateway.debts-search")
    client = build_http_client(transport=upstream.transport, propagate_protocol=True)
    breakers = {u: _new_breaker(str(u)) for u in Upstream} | {Upstream.DEBTS_SEARCH: breaker}
    service = ProxyService(client, BASE_URLS, breakers=breakers)
    upstream.respond("POST", CONSULTA_PATH, 200, "{}")
    bad = OutgoingRequest(headers={"accept": "caf\xe9"})

    # Act
    for _ in range(BREAKER_THRESHOLD + 1):
        with pytest.raises(UnicodeEncodeError):
            await service.call("consulta.create", bad)
    response = await service.call("consulta.create", OutgoingRequest())
    await client.aclose()

    # Assert
    assert breaker.state is BreakerState.CLOSED
    assert response.status_code == HTTPStatus.OK
    assert len(upstream.calls()) == 1


async def test_circuito_aberto_de_uma_api_nao_afeta_as_outras(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Quando a API de débitos fica fora do ar, as chamadas à API de pagamentos continuam
    funcionando."""

    # Arrange
    upstream.fail("POST", CONSULTA_PATH, httpx.ConnectError("fora"))
    upstream.respond("GET", f"/api/v1/pedidos/{ORDER_ID}", 200, "{}")
    for _ in range(BREAKER_THRESHOLD + 1):
        with pytest.raises(ApiError):
            await proxy.call("consulta.create", OutgoingRequest())

    # Act
    response = await proxy.call("pedido.get", OutgoingRequest(path_params={"pedido_id": ORDER_ID}))

    # Assert
    assert response.status_code == HTTPStatus.OK


# --- Logging ------------------------------------------------------------------------------------


async def test_cada_chamada_a_api_dona_e_registrada_sem_o_corpo(
    proxy: ProxyService, upstream: UpstreamStub, caplog: pytest.LogCaptureFixture
) -> None:
    """Cada chamada à API dona é registrada com o nome da operação, sem guardar o corpo do pedido.
    Cada chamada à API dona é registrada com o nome da operação, sem guardar o corpo do pedido."""

    # Arrange
    upstream.respond("POST", CONSULTA_PATH, 200, "{}")
    caplog.set_level(logging.INFO, logger="api_gateway.proxy")
    secret_body = b'{"placa": "ABC1D23"}'

    # Act
    await proxy.call("consulta.create", OutgoingRequest(body=secret_body))

    # Assert
    record = caplog.records[-1]
    assert record.__dict__["operation"] == "gateway.consulta.create"
    assert record.__dict__["outcome"] == "success"
    assert "ABC1D23" not in caplog.text
