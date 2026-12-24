"""Tests of ``app/middlewares/access_log.py``."""

import json
import logging
from http import HTTPStatus
from typing import Final

import httpx
import pytest
from app.endpoints import EndpointCatalog
from app.middlewares.access_log import UNMATCHED_ROUTE, AccessLogMiddleware
from starlette.types import Message, Receive, Scope, Send

from tests.support import ORDER_ID, PROTOCOL_ID, UpstreamStub, json_headers

ACCESS_LOGGER: Final = "api_gateway.access"
GET_TEMPLATE: Final = "/api/v1/consultas/{protocolo}"


def _access_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == ACCESS_LOGGER]


async def _no_receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _ignore(message: Message) -> None:
    return None


async def test_pedido_e_registrado_com_o_modelo_da_rota_sem_o_identificador(
    client: httpx.AsyncClient, upstream: UpstreamStub, caplog: pytest.LogCaptureFixture
) -> None:
    """O registro de acesso mostra a rota genérica e nunca o protocolo digitado no endereço."""

    # Arrange
    upstream.respond("GET", f"/api/v1/consultas/{PROTOCOL_ID}", 202, json.dumps({"protocolo": "x"}))
    caplog.set_level(logging.INFO, logger=ACCESS_LOGGER)

    # Act
    await client.get(f"/api/v1/consultas/{PROTOCOL_ID}")

    # Assert
    record = _access_records(caplog)[-1]
    assert record.getMessage() == "request_completed"
    assert record.__dict__["method"] == "GET"
    assert record.__dict__["route"] == GET_TEMPLATE
    assert record.__dict__["status_code"] == HTTPStatus.ACCEPTED
    assert record.__dict__["duration_ms"] >= 0
    assert PROTOCOL_ID not in caplog.text


async def test_corpo_do_pedido_nunca_vai_para_o_registro_de_acesso(
    client: httpx.AsyncClient, upstream: UpstreamStub, caplog: pytest.LogCaptureFixture
) -> None:
    """O conteúdo do pedido, como a placa, nunca aparece nos registros de acesso."""

    # Arrange
    upstream.respond("POST", "/api/v1/consultas", 202, json.dumps({"protocolo": "x"}))
    caplog.set_level(logging.INFO, logger=ACCESS_LOGGER)

    # Act
    await client.post("/api/v1/consultas", content=b'{"placa": "ABC1D23"}', headers=json_headers())

    # Assert
    assert "ABC1D23" not in caplog.text


async def test_endereco_desconhecido_aparece_sem_o_que_foi_digitado(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Um endereço desconhecido é registrado de forma genérica, sem o que foi digitado."""

    # Arrange
    caplog.set_level(logging.INFO, logger=ACCESS_LOGGER)

    # Act
    await client.get(f"/qualquer/coisa/{ORDER_ID}")

    # Assert
    record = _access_records(caplog)[-1]
    assert record.__dict__["route"] == UNMATCHED_ROUTE
    assert record.__dict__["status_code"] == HTTPStatus.NOT_FOUND
    assert ORDER_ID not in caplog.text


async def test_pedido_recusado_tambem_e_registrado_com_o_status_final(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Um pedido recusado pela validação também é registrado, com o status final devolvido."""

    # Arrange
    caplog.set_level(logging.INFO, logger=ACCESS_LOGGER)

    # Act
    await client.post("/api/v1/consultas", content=b"x", headers=json_headers())

    # Assert
    record = _access_records(caplog)[-1]
    assert record.__dict__["route"] == "/api/v1/consultas"
    assert record.__dict__["status_code"] == HTTPStatus.BAD_REQUEST


async def test_verificacao_de_saude_so_aparece_no_nivel_de_depuracao(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    """A verificação de saúde fica fora do registro normal e só aparece no nível de depuração."""

    # Arrange
    caplog.set_level(logging.DEBUG, logger=ACCESS_LOGGER)

    # Act
    await client.get("/health")

    # Assert
    record = _access_records(caplog)[-1]
    assert record.levelno == logging.DEBUG
    assert record.__dict__["route"] == "/health"


async def test_falha_na_aplicacao_ainda_gera_o_registro_de_acesso_sem_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mesmo quando a aplicação quebra antes de responder, o acesso é registrado e a falha segue
    adiante."""

    # Arrange
    async def broken(scope: Scope, receive: Receive, send: Send) -> None:
        raise RuntimeError("quebrou")

    scope: Scope = {"type": "http", "method": "GET", "path": "/api/v1/pagamentos/gateway-cartao"}
    caplog.set_level(logging.INFO, logger=ACCESS_LOGGER)

    # Act
    with pytest.raises(RuntimeError):
        await AccessLogMiddleware(broken)(scope, _no_receive, _ignore)

    # Assert
    record = _access_records(caplog)[-1]
    assert record.__dict__["status_code"] is None
    assert record.__dict__["route"] == "/api/v1/pagamentos/gateway-cartao"


async def test_eventos_que_nao_sao_pedidos_http_nao_geram_registro_de_acesso(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Eventos que não são pedidos comuns, como o início do serviço, não geram registro de acesso.
    Eventos que não são pedidos comuns, como o início do serviço, não geram registro de acesso."""

    # Arrange
    seen: list[str] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    caplog.set_level(logging.DEBUG, logger=ACCESS_LOGGER)

    # Act
    await AccessLogMiddleware(inner, catalog=EndpointCatalog())(
        {"type": "lifespan"}, _no_receive, _ignore
    )

    # Assert
    assert seen == ["lifespan"]
    assert _access_records(caplog) == []
