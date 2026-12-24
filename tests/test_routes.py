"""Tests of ``app/routes.py``: the public routes end to end (TC-10, TC-17, TC-18, TC-19)."""

import json
from http import HTTPStatus
from typing import Any, Final

import httpx
import pytest
from app.aggregator import ConsultaAggregator
from app.endpoints import PUBLIC_ENDPOINTS, Endpoint
from app.proxy import ProxyService, Upstream
from app.routes import GatewayServices, build_router, build_services
from app.settings import Settings

from tests.support import (
    CHECKOUT_PORT,
    CONSULTA_BODY,
    DEBTS_SEARCH_PORT,
    IDEMPOTENCY_KEY,
    ORDER_ID,
    PAYMENTS_PORT,
    PROTOCOL_ID,
    SIMULATION_BODY,
    STANDARD_ERROR_BODY,
    TRACE_ID_HEADER,
    UpstreamStub,
    assert_standard_error,
    json_headers,
    order_body,
    order_headers,
)

CONSULTA_PATH: Final = "/api/v1/consultas"
GET_PATH: Final = f"{CONSULTA_PATH}/{PROTOCOL_ID}"
SIMULATION_PATH: Final = f"{GET_PATH}/pagamentos"
CARD_GATEWAY_PATH: Final = "/api/v1/pagamentos/gateway-cartao"
ORDERS_PATH: Final = "/api/v1/pedidos"
ORDER_PATH: Final = f"{ORDERS_PATH}/{ORDER_ID}"
PAY_PATH: Final = f"{ORDER_PATH}/pagamentos"
WEBHOOK_PATH: Final = "/webhooks/pix-bank"
PLACA_BODY: Final = b'{"placa": "ABC1D23"}'


# --- TC-10: consultation and simulation in one answer -------------------------------------------


async def test_consulta_de_placa_devolve_debitos_resumo_e_pagamentos_com_os_numeros_originais(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Quem consulta uma placa recebe débitos, resumo e opções de pagamento numa resposta só."""

    # Arrange
    upstream.respond("POST", CONSULTA_PATH, 200, CONSULTA_BODY)
    upstream.respond("GET", SIMULATION_PATH, 200, SIMULATION_BODY)

    # Act
    response = await client.post(CONSULTA_PATH, content=PLACA_BODY, headers=json_headers())

    # Assert
    body = response.json()
    assert response.status_code == HTTPStatus.OK
    assert {"placa", "debitos", "resumo", "pagamentos", "protocolo"} <= set(body)
    assert '"atualizado": 1800.00' in response.text
    assert '"total": 2238.13' in response.text
    assert upstream.calls(CONSULTA_PATH)[0].url.port == DEBTS_SEARCH_PORT
    assert upstream.calls(SIMULATION_PATH)[0].url.port == PAYMENTS_PORT


async def test_acompanhar_o_protocolo_tambem_devolve_a_resposta_completa(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Quem acompanha o protocolo de uma consulta concluída recebe a resposta completa."""

    # Arrange
    upstream.respond("GET", GET_PATH, 200, CONSULTA_BODY)
    upstream.respond("GET", SIMULATION_PATH, 200, SIMULATION_BODY)

    # Act
    response = await client.get(GET_PATH)

    # Assert
    assert response.status_code == HTTPStatus.OK
    assert response.json()["pagamentos"]["opcoes"][0]["nome"] == "PIX"


async def test_consulta_em_andamento_devolve_so_o_protocolo_sem_chamar_a_simulacao(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Consulta ainda em andamento devolve só o protocolo, e a simulação não é chamada."""

    # Arrange
    upstream.respond("POST", CONSULTA_PATH, 202, json.dumps({"protocolo": PROTOCOL_ID}))

    # Act
    response = await client.post(CONSULTA_PATH, content=PLACA_BODY, headers=json_headers())

    # Assert
    assert response.status_code == HTTPStatus.ACCEPTED
    assert response.json() == {"protocolo": PROTOCOL_ID}
    assert upstream.calls(SIMULATION_PATH) == []


async def test_consulta_responde_mesmo_quando_a_simulacao_falha(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Se a simulação falhar, a consulta responde mesmo assim, sem as opções de pagamento."""

    # Arrange
    upstream.respond("GET", GET_PATH, 200, CONSULTA_BODY)
    upstream.fail("GET", SIMULATION_PATH, httpx.ConnectError("fora"))

    # Act
    response = await client.get(GET_PATH)

    # Assert
    assert response.status_code == HTTPStatus.OK
    assert response.json()["pagamentos"] is None
    assert response.json()["debitos"][0]["tipo"] == "IPVA"


# --- Proxy routes -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "port", "owner_path", "send_body"),
    [
        ("GET", SIMULATION_PATH, PAYMENTS_PORT, SIMULATION_PATH, None),
        ("GET", CARD_GATEWAY_PATH, PAYMENTS_PORT, CARD_GATEWAY_PATH, None),
        ("POST", ORDERS_PATH, PAYMENTS_PORT, ORDERS_PATH, order_body()),
        ("POST", PAY_PATH, PAYMENTS_PORT, PAY_PATH, {"forma": "PIX"}),
        ("GET", ORDER_PATH, PAYMENTS_PORT, ORDER_PATH, None),
        ("POST", WEBHOOK_PATH, CHECKOUT_PORT, WEBHOOK_PATH, None),
    ],
)
async def test_cada_rota_de_pagamento_e_encaminhada_a_api_dona_e_a_resposta_volta_como_veio(
    client: httpx.AsyncClient,
    upstream: UpstreamStub,
    method: str,
    path: str,
    port: int,
    owner_path: str,
    send_body: dict[str, Any] | None,
) -> None:
    """Cada rota de pagamento é encaminhada à API dona e a resposta volta ao cliente sem alteração.
    Cada rota de pagamento é encaminhada à API dona e a resposta volta ao cliente sem alteração."""

    # Arrange
    answer = '{"valor": 10.50, "status": "OK"}'
    upstream.respond(method, owner_path, 201, answer, {"Content-Type": "application/json"})
    kwargs: dict[str, Any] = {}
    if send_body is not None:
        kwargs = {"content": json.dumps(send_body), "headers": order_headers()}

    # Act
    response = await client.request(method, path, **kwargs)

    # Assert
    assert response.status_code == HTTPStatus.CREATED
    assert response.text == answer
    assert upstream.calls()[0].url.port == port
    assert upstream.calls()[0].url.path == owner_path


# --- TC-17: unknown routes ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/internal/v1/consultas"),
        ("POST", "/internal/v1/checkout"),
        ("GET", "/internal/"),
        ("GET", "/api/v1/outra"),
        ("GET", "/api/v1/pedidos/x/y/z"),
        ("GET", "/api/v1/pedidos/"),
        ("POST", "/api/v1/consultas/"),
        ("GET", "/docs"),
        ("GET", "/redoc"),
        ("GET", "/openapi.json"),
        ("GET", "/"),
    ],
)
async def test_rotas_internas_e_desconhecidas_dao_404_e_nunca_chegam_as_apis(
    client: httpx.AsyncClient, upstream: UpstreamStub, method: str, path: str
) -> None:
    """Os endereços internos e os desconhecidos respondem que não existem e nunca chegam às APIs."""

    # Arrange / Act
    response = await client.request(method, path)

    # Assert
    assert_standard_error(response, HTTPStatus.NOT_FOUND, "NAO_ENCONTRADO")
    assert upstream.calls() == []


async def test_metodo_nao_previsto_para_uma_rota_conhecida_e_recusado(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Usar um método que a rota não aceita, como apagar um pedido, é recusado."""

    # Arrange / Act
    response = await client.delete(ORDER_PATH)

    # Assert
    assert_standard_error(response, HTTPStatus.METHOD_NOT_ALLOWED, "METODO_NAO_PERMITIDO")
    assert upstream.calls() == []


async def test_verificacao_de_saude_responde_ok_sem_chamar_as_apis(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """A verificação de saúde responde que o gateway está no ar sem consultar nenhuma API."""

    # Arrange / Act
    response = await client.get("/health")

    # Assert
    assert response.json() == {"status": "ok"}
    assert upstream.calls() == []


# --- TC-18: failures and trace_id ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (httpx.ConnectError("fora"), HTTPStatus.BAD_GATEWAY, "SERVICO_INDISPONIVEL"),
        (httpx.ReadTimeout("lento"), HTTPStatus.GATEWAY_TIMEOUT, "SERVICO_LENTO"),
    ],
)
async def test_api_fora_do_ar_da_502_e_lenta_da_504_sempre_com_trace_id(
    client: httpx.AsyncClient,
    upstream: UpstreamStub,
    error: Exception,
    status: int,
    code: str,
) -> None:
    """Quando a API dona está fora do ar ou lenta, o cliente recebe o aviso certo com o código de
    rastreio."""

    # Arrange
    upstream.fail("GET", ORDER_PATH, error)

    # Act
    response = await client.get(ORDER_PATH)

    # Assert
    assert_standard_error(response, status, code)


@pytest.mark.parametrize(
    ("scripted_status", "body", "expected_status", "expected_code"),
    [
        (500, "<html>boom</html>", HTTPStatus.BAD_GATEWAY, "SERVICO_INDISPONIVEL"),
        (503, "", HTTPStatus.BAD_GATEWAY, "SERVICO_INDISPONIVEL"),
        (400, "texto solto", HTTPStatus.BAD_REQUEST, "ERRO_HTTP"),
        (409, "[1]", HTTPStatus.CONFLICT, "ERRO_HTTP"),
    ],
)
async def test_resposta_de_erro_fora_do_padrao_vira_erro_padrao_com_trace_id(
    client: httpx.AsyncClient,
    upstream: UpstreamStub,
    scripted_status: int,
    body: str,
    expected_status: int,
    expected_code: str,
) -> None:
    """Um erro da API dona fora do padrão é trocado pelo erro padrão, sempre com código de
    rastreio."""

    # Arrange
    upstream.respond("GET", ORDER_PATH, scripted_status, body)

    # Act
    response = await client.get(ORDER_PATH)

    # Assert
    assert_standard_error(response, expected_status, expected_code)
    assert "boom" not in response.text


async def test_erro_no_padrao_da_api_dona_passa_com_o_trace_id_do_pedido_atual(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Um erro da API dona no formato padrão passa igual, mas com o código de rastreio do pedido
    atual."""

    # Arrange
    upstream.respond("GET", ORDER_PATH, 404, STANDARD_ERROR_BODY)

    # Act
    response = await client.get(ORDER_PATH)

    # Assert
    body = assert_standard_error(response, HTTPStatus.NOT_FOUND, "NAO_ENCONTRADO")
    assert body["trace_id"] != "from-the-upstream"
    assert body["erro"]["mensagem"] == "Consulta não encontrada."


async def test_erro_da_api_de_consulta_traz_o_protocolo_quando_conhecido(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Se a API de consulta fica fora do ar ao acompanhar um protocolo, o erro informa esse
    protocolo."""

    # Arrange
    upstream.fail("GET", GET_PATH, httpx.ConnectError("fora"))

    # Act
    response = await client.get(GET_PATH)

    # Assert
    body = assert_standard_error(response, HTTPStatus.BAD_GATEWAY, "SERVICO_INDISPONIVEL")
    assert body["protocolo"] == PROTOCOL_ID


# --- TC-19: webhook byte for byte ---------------------------------------------------------------


async def test_webhook_e_repassado_byte_a_byte_com_assinatura_e_horario(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """O aviso do gateway de pagamento chega à API dona idêntico, com a assinatura e o horário."""

    # Arrange
    raw_body = b'{"evento":  "pago",\n "valor": 10.00}\x00\xff  '
    upstream.respond("POST", WEBHOOK_PATH, 200, "recebido")
    headers = {
        "X-Signature": "sha256=abc123",
        "X-Timestamp": "1715300000",
        "Content-Type": "application/json",
    }

    # Act
    response = await client.post(f"{WEBHOOK_PATH}?token=segredo", content=raw_body, headers=headers)

    # Assert
    sent = upstream.calls(WEBHOOK_PATH)[0]
    assert response.status_code == HTTPStatus.OK
    assert sent.content == raw_body
    assert sent.headers["x-signature"] == "sha256=abc123"
    assert sent.headers["x-timestamp"] == "1715300000"
    assert sent.url.port == CHECKOUT_PORT
    assert sent.url.query == b""


async def test_webhook_nao_repassa_cookie_nem_credenciais_nem_ip_de_origem(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Cookie, credenciais e IP de origem do aviso nunca são repassados à API dona."""

    # Arrange
    upstream.respond("POST", WEBHOOK_PATH, 200, "ok")
    headers = {
        "Cookie": "sessao=segredo",
        "Authorization": "Bearer segredo",
        "X-Forwarded-For": "10.1.1.1",
        "X-Api-Key": "segredo",
    }

    # Act
    await client.post(WEBHOOK_PATH, content=b"{}", headers=headers)

    # Assert
    sent = upstream.calls(WEBHOOK_PATH)[0].headers
    for blocked in ("cookie", "authorization", "x-forwarded-for", "x-api-key"):
        assert blocked not in sent
    assert "traceparent" in sent


async def test_pedido_de_escrita_repassa_a_chave_de_idempotencia_sem_repetir_a_chamada(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """A chave de repetição segura segue para a API dona, e o gateway nunca repete a escrita
    sozinho."""

    # Arrange
    upstream.fail("POST", ORDERS_PATH, httpx.ReadTimeout("lento"))

    # Act
    response = await client.post(
        ORDERS_PATH, content=json.dumps(order_body()), headers=order_headers()
    )

    # Assert
    assert response.status_code == HTTPStatus.GATEWAY_TIMEOUT
    assert len(upstream.calls(ORDERS_PATH)) == 1
    assert upstream.calls(ORDERS_PATH)[0].headers["idempotency-key"] == IDEMPOTENCY_KEY
    assert TRACE_ID_HEADER in response.headers


# --- Wiring -------------------------------------------------------------------------------------


async def test_servicos_sao_montados_com_os_enderecos_das_configuracoes(
    settings: Settings,
) -> None:
    """Os serviços são montados com os endereços das APIs que vêm das configurações."""

    # Arrange
    client = httpx.AsyncClient()

    # Act
    services = build_services(client, settings)
    await client.aclose()

    # Assert
    assert isinstance(services, GatewayServices)
    assert isinstance(services.proxy, ProxyService)
    assert isinstance(services.aggregator, ConsultaAggregator)
    assert {u.value for u in Upstream} == {"debts-search", "payments", "checkout"}


def test_rota_publica_sem_destino_impede_a_montagem_do_roteador() -> None:
    """Uma rota pública sem API dona impede a montagem das rotas do gateway."""

    # Arrange
    orphan = Endpoint(name="orfa.get", method="GET", template="/orfa")

    # Act / Assert
    with pytest.raises(ValueError, match=r"orfa\.get"):
        build_router((*PUBLIC_ENDPOINTS, orphan))


def test_roteador_tem_uma_rota_para_cada_rota_publica() -> None:
    """O gateway expõe exatamente uma rota para cada rota pública listada."""

    # Arrange
    expected = {endpoint.name for endpoint in PUBLIC_ENDPOINTS}

    # Act
    router = build_router()

    # Assert
    assert {route.name for route in router.routes} == expected
