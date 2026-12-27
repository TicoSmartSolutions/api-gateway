"""Tests of ``app/aggregator.py`` (consultation joined with the payment simulation)."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from decimal import Decimal
from http import HTTPStatus
from typing import Final

import httpx
import pytest
from app.aggregator import (
    SIMULATION_ENDPOINT,
    SIMULATION_TIMEOUT_SECONDS,
    ConsultaAggregator,
    _append_member,
)
from app.errors import ApiError
from app.proxy import OutgoingRequest, ProxyService, Upstream
from vehicle_debts_common.http import build_http_client
from vehicle_debts_common.tracing import new_trace_context, use_trace_context

from tests.support import (
    CONSULTA_BODY,
    JOURNEY_HEADERS,
    PROTOCOL_ID,
    SIMULATION_BODY,
    STANDARD_ERROR_BODY,
    LogCollector,
    UpstreamStub,
)

BASE_URLS: Final = {
    Upstream.DEBTS_SEARCH: "http://debts.local:8001",
    Upstream.PAYMENTS: "http://payments.local:8002",
    Upstream.CHECKOUT: "http://checkout.local:8004",
}
CREATE_PATH: Final = "/api/v1/consultas"
GET_PATH: Final = f"/api/v1/consultas/{PROTOCOL_ID}"
SIMULATION_PATH: Final = f"/api/v1/consultas/{PROTOCOL_ID}/pagamentos"
FAST_TIMEOUT_SECONDS: Final = 0.05
CREATE_OUTGOING: Final = OutgoingRequest(
    body=b'{"placa": "ABC1D23"}', headers={"content-type": "application/json"}
)
GET_OUTGOING: Final = OutgoingRequest(path_params={"protocolo": PROTOCOL_ID})


@pytest.fixture
async def proxy(upstream: UpstreamStub) -> AsyncIterator[ProxyService]:
    """Proxy wired to the scripted upstreams."""

    client = build_http_client(transport=upstream.transport, propagate_protocol=True)
    yield ProxyService(client, BASE_URLS)
    await client.aclose()


@pytest.fixture
def aggregator(proxy: ProxyService) -> ConsultaAggregator:
    """Aggregator with the default simulation timeout."""

    return ConsultaAggregator(proxy)


def _ok_consulta(upstream: UpstreamStub) -> None:
    upstream.respond("POST", CREATE_PATH, 200, CONSULTA_BODY)
    upstream.respond("GET", GET_PATH, 200, CONSULTA_BODY)


# --- TC-10: one answer with debts, summary and payment options ----------------------------------


@pytest.mark.parametrize(
    ("endpoint", "outgoing"), [("consulta.create", CREATE_OUTGOING), ("consulta.get", GET_OUTGOING)]
)
async def test_consulta_completa_devolve_debitos_resumo_e_opcoes_de_pagamento_juntos(
    aggregator: ConsultaAggregator,
    upstream: UpstreamStub,
    endpoint: str,
    outgoing: OutgoingRequest,
) -> None:
    """Quem consulta uma placa recebe débitos, resumo e opções de pagamento numa resposta só."""

    # Arrange
    _ok_consulta(upstream)
    upstream.respond("GET", SIMULATION_PATH, 200, SIMULATION_BODY)

    # Act
    response = await aggregator.aggregate(endpoint, outgoing)

    # Assert
    body = json.loads(response.body)
    assert response.status_code == HTTPStatus.OK
    assert response.media_type == "application/json"
    assert set(body) == {"protocolo", "placa", "debitos", "resumo", "pagamentos"}
    assert body["protocolo"] == PROTOCOL_ID
    assert [option["nome"] for option in body["pagamentos"]["opcoes"]] == ["PIX", "CARTAO"]


async def test_numeros_chegam_exatamente_como_a_api_dona_escreveu(
    aggregator: ConsultaAggregator, upstream: UpstreamStub
) -> None:
    """Os valores em dinheiro chegam ao cliente com as mesmas casas decimais que a API dona
    escreveu."""

    # Arrange
    _ok_consulta(upstream)
    upstream.respond("GET", SIMULATION_PATH, 200, SIMULATION_BODY)

    # Act
    response = await aggregator.aggregate("consulta.get", GET_OUTGOING)

    # Assert
    text = response.body.decode()
    assert '"valor": 1500.00' in text
    assert '"atualizado": 1800.00' in text
    assert '"total": 2355.93' in text
    assert '"total": 2238.13' in text
    assert '"parcela": 347.91' in text
    decimals = json.loads(response.body, parse_float=Decimal)
    assert decimals["debitos"][0]["atualizado"] == Decimal("1800.00")


async def test_simulacao_e_pedida_pelo_protocolo_da_consulta_com_prazo_curto(
    aggregator: ConsultaAggregator, upstream: UpstreamStub
) -> None:
    """As opções de pagamento são pedidas pelo protocolo da consulta, à API de pagamentos."""

    # Arrange
    _ok_consulta(upstream)
    upstream.respond("GET", SIMULATION_PATH, 200, SIMULATION_BODY)
    trace = new_trace_context()

    # Act
    with use_trace_context(trace):
        await aggregator.aggregate("consulta.create", CREATE_OUTGOING)

    # Assert
    simulation = upstream.calls(SIMULATION_PATH)
    assert len(simulation) == 1
    assert simulation[0].url.host == "payments.local"
    assert simulation[0].headers["traceparent"].split("-")[1] == trace.trace_id
    assert SIMULATION_TIMEOUT_SECONDS == 5.0


async def test_corpo_da_consulta_com_espacos_e_sem_campos_extras_continua_valido(
    aggregator: ConsultaAggregator, upstream: UpstreamStub
) -> None:
    """Respostas com quebra de linha no final ou só com o protocolo continuam sendo juntadas."""

    # Arrange
    upstream.respond("GET", GET_PATH, 200, f'{{"protocolo": "{PROTOCOL_ID}"}}\n')
    upstream.respond("GET", SIMULATION_PATH, 200, f"  {SIMULATION_BODY}\n")

    # Act
    response = await aggregator.aggregate("consulta.get", GET_OUTGOING)

    # Assert
    body = json.loads(response.body)
    assert body["protocolo"] == PROTOCOL_ID
    assert body["pagamentos"]["opcoes"][0]["nome"] == "PIX"


def test_acrescentar_campo_a_um_objeto_vazio_nao_gera_virgula_sobrando() -> None:
    """Ao acrescentar o campo de pagamentos a um objeto vazio, o resultado continua sendo um JSON
    válido."""

    # Arrange
    empty = b"{ }"

    # Act
    joined = _append_member(empty, "pagamentos", b"null")

    # Assert
    assert joined == b'{"pagamentos":null}'


# --- TC-11: consultation still running or failed, no simulation ---------------------------------


async def test_consulta_em_andamento_devolve_so_o_protocolo_e_nao_chama_a_simulacao(
    aggregator: ConsultaAggregator, upstream: UpstreamStub
) -> None:
    """Consulta ainda em andamento devolve só o protocolo, e as opções de pagamento nem são
    pedidas."""

    # Arrange
    accepted = json.dumps({"protocolo": PROTOCOL_ID})
    upstream.respond("POST", CREATE_PATH, 202, accepted, {"Content-Type": "application/json"})

    # Act
    response = await aggregator.aggregate("consulta.create", CREATE_OUTGOING)

    # Assert
    assert response.status_code == HTTPStatus.ACCEPTED
    assert response.body == accepted.encode()
    assert upstream.calls(SIMULATION_PATH) == []


async def test_erro_da_consulta_passa_como_veio_sem_chamar_a_simulacao(
    aggregator: ConsultaAggregator, upstream: UpstreamStub
) -> None:
    """Se a consulta responde com erro, o erro passa como veio e as opções de pagamento não são
    pedidas."""

    # Arrange
    upstream.respond("GET", GET_PATH, 404, STANDARD_ERROR_BODY)

    # Act
    response = await aggregator.aggregate("consulta.get", GET_OUTGOING)

    # Assert
    assert response.status_code == HTTPStatus.NOT_FOUND
    assert json.loads(response.body)["erro"]["codigo"] == "NAO_ENCONTRADO"
    assert upstream.calls(SIMULATION_PATH) == []


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (httpx.ConnectError("fora"), HTTPStatus.BAD_GATEWAY, "SERVICO_INDISPONIVEL"),
        (httpx.ReadTimeout("lento"), HTTPStatus.GATEWAY_TIMEOUT, "SERVICO_LENTO"),
    ],
)
async def test_consulta_fora_do_ar_ou_lenta_gera_erro_com_o_protocolo(
    aggregator: ConsultaAggregator,
    upstream: UpstreamStub,
    error: Exception,
    status: int,
    code: str,
) -> None:
    """Quando a API de consulta está fora do ar ou lenta, o cliente é avisado e o protocolo é
    informado."""

    # Arrange
    upstream.fail("GET", GET_PATH, error)

    # Act
    with pytest.raises(ApiError) as caught:
        await aggregator.aggregate("consulta.get", GET_OUTGOING)

    # Assert
    assert caught.value.status_code == status
    assert caught.value.codigo == code
    assert caught.value.protocolo == PROTOCOL_ID
    assert upstream.calls(SIMULATION_PATH) == []


@pytest.mark.parametrize(
    "body",
    [
        "não é json",
        "[1, 2, 3]",
        "{}",
        '{"protocolo": ""}',
        '{"protocolo": 42}',
        b'{"protocolo": "\xff"}',
    ],
)
async def test_consulta_200_sem_protocolo_valido_vira_resposta_invalida(
    aggregator: ConsultaAggregator, upstream: UpstreamStub, body: str | bytes
) -> None:
    """Uma consulta concluída que vem sem protocolo válido é recusada como resposta inválida."""

    # Arrange
    upstream.respond("GET", GET_PATH, 200, body)

    # Act
    with pytest.raises(ApiError) as caught:
        await aggregator.aggregate("consulta.get", GET_OUTGOING)

    # Assert
    assert caught.value.status_code == HTTPStatus.BAD_GATEWAY
    assert caught.value.codigo == "RESPOSTA_INVALIDA"
    assert upstream.calls(SIMULATION_PATH) == []


# --- TC-12: simulation failure does not break the consultation ----------------------------------


@pytest.mark.parametrize(
    ("scripted", "reason"),
    [
        (httpx.ConnectError("fora"), "upstream_502"),
        (httpx.ReadTimeout("lento"), "upstream_504"),
    ],
)
async def test_simulacao_fora_do_ar_ou_lenta_nao_derruba_a_consulta(
    aggregator: ConsultaAggregator,
    upstream: UpstreamStub,
    log_lines: LogCollector,
    scripted: Exception,
    reason: str,
) -> None:
    """Se a simulação estiver fora do ar ou lenta, a consulta responde mesmo assim, sem as opções.
    O aviso leva o protocolo pelo contexto do log, sem ele escrito à mão."""

    # Arrange
    upstream.respond("GET", GET_PATH, 200, CONSULTA_BODY, JOURNEY_HEADERS)
    upstream.fail("GET", SIMULATION_PATH, scripted)

    # Act
    with use_trace_context(new_trace_context()):
        response = await aggregator.aggregate("consulta.get", GET_OUTGOING)

    # Assert
    body = json.loads(response.body)
    assert response.status_code == HTTPStatus.OK
    assert body["pagamentos"] is None
    assert body["debitos"][0]["tipo"] == "IPVA"
    warning = log_lines.find("payment_simulation_unavailable")
    assert warning.fields["reason"] == reason
    assert "protocol_id" not in warning.fields
    assert warning.context["protocol_id"] == PROTOCOL_ID


async def test_simulacao_que_passa_do_prazo_curto_vira_consulta_sem_opcoes(
    proxy: ProxyService, upstream: UpstreamStub
) -> None:
    """Se a simulação passa do prazo curto da junção, a consulta responde sem as opções de
    pagamento."""

    # Arrange
    _ok_consulta(upstream)

    async def slow_simulation(request: httpx.Request) -> httpx.Response:
        if request.url.path == SIMULATION_PATH:
            await asyncio.sleep(1)
        return await upstream(request)

    client = build_http_client(transport=httpx.MockTransport(slow_simulation))
    aggregator = ConsultaAggregator(
        ProxyService(client, BASE_URLS), simulation_timeout_seconds=FAST_TIMEOUT_SECONDS
    )

    # Act
    response = await aggregator.aggregate("consulta.get", GET_OUTGOING)
    await client.aclose()

    # Assert
    assert response.status_code == HTTPStatus.OK
    assert json.loads(response.body)["pagamentos"] is None


@pytest.mark.parametrize("status", [404, 409, 422, 500])
async def test_simulacao_com_resposta_de_erro_vira_consulta_sem_opcoes(
    aggregator: ConsultaAggregator,
    upstream: UpstreamStub,
    caplog: pytest.LogCaptureFixture,
    status: int,
) -> None:
    """Se a simulação responde com erro, como um conflito, a consulta responde sem as opções."""

    # Arrange
    _ok_consulta(upstream)
    upstream.respond("GET", SIMULATION_PATH, status, STANDARD_ERROR_BODY)
    caplog.set_level(logging.WARNING, logger="api_gateway.aggregator")

    # Act
    response = await aggregator.aggregate("consulta.get", GET_OUTGOING)

    # Assert
    assert response.status_code == HTTPStatus.OK
    assert json.loads(response.body)["pagamentos"] is None
    assert caplog.records[-1].__dict__["reason"] == f"status_{status}"


@pytest.mark.parametrize(
    "simulation_body",
    ["não é json", "[]", '{"opcoes": "texto"}', '{"outra": []}', b"\xff\xfe", ""],
)
async def test_simulacao_com_corpo_invalido_vira_consulta_sem_opcoes(
    aggregator: ConsultaAggregator,
    upstream: UpstreamStub,
    caplog: pytest.LogCaptureFixture,
    simulation_body: str | bytes,
) -> None:
    """Se a simulação devolve algo que não é uma lista de opções, a consulta responde sem as
    opções."""

    # Arrange
    _ok_consulta(upstream)
    upstream.respond("GET", SIMULATION_PATH, 200, simulation_body)
    caplog.set_level(logging.WARNING, logger="api_gateway.aggregator")

    # Act
    response = await aggregator.aggregate("consulta.get", GET_OUTGOING)

    # Assert
    assert response.status_code == HTTPStatus.OK
    assert json.loads(response.body)["pagamentos"] is None
    assert caplog.records[-1].__dict__["reason"] == "invalid_body"


async def test_aviso_de_simulacao_indisponivel_nao_guarda_a_placa_nem_o_corpo(
    aggregator: ConsultaAggregator, upstream: UpstreamStub, caplog: pytest.LogCaptureFixture
) -> None:
    """O aviso de simulação indisponível não guarda a placa nem o conteúdo das respostas."""

    # Arrange
    _ok_consulta(upstream)
    upstream.respond("GET", SIMULATION_PATH, 409, "conteudo-sigiloso")
    caplog.set_level(logging.WARNING, logger="api_gateway.aggregator")

    # Act
    await aggregator.aggregate("consulta.get", GET_OUTGOING)

    # Assert
    assert "ABC1D23" not in caplog.text
    assert "conteudo-sigiloso" not in caplog.text


async def test_simulacao_usa_o_destino_de_pagamentos_definido_para_a_juncao(
    aggregator: ConsultaAggregator, upstream: UpstreamStub
) -> None:
    """A junção pede as opções de pagamento pela rota de opções de pagamento da consulta."""

    # Arrange
    _ok_consulta(upstream)
    upstream.respond("GET", SIMULATION_PATH, 200, SIMULATION_BODY)

    # Act
    await aggregator.aggregate("consulta.get", GET_OUTGOING)

    # Assert
    assert SIMULATION_ENDPOINT == "consulta.payment_options"
    assert [r.url.path for r in upstream.calls()] == [GET_PATH, SIMULATION_PATH]
