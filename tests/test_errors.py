"""Tests of ``app/errors.py``."""

import json
import logging
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Any

import httpx
import pytest
from app.errors import (
    ApiError,
    ErrorBoundaryMiddleware,
    ErrorCode,
    build_error_response,
    register_exception_handlers,
)
from app.errors import _log_unexpected_error as log_unexpected_error
from fastapi import FastAPI, HTTPException
from starlette.types import Message, Receive, Scope, Send
from vehicle_debts_common.tracing import new_trace_context, use_trace_context

from tests.support import GATEWAY_BASE_URL

type AsgiApp = Callable[[Scope, Receive, Send], Awaitable[None]]

SECRET_TEXT = "cartao-4111111111111111"
TEAPOT_STATUS = 418


async def _no_receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


def _collector() -> tuple[list[Message], Send]:
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    return sent, send


def _http_scope() -> Scope:
    return {"type": "http", "method": "GET", "path": "/", "headers": []}


def _body_of(sent: list[Message]) -> dict[str, Any]:
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    parsed: dict[str, Any] = json.loads(body)

    return parsed


def _status_of(sent: list[Message]) -> int:
    return int(next(m["status"] for m in sent if m["type"] == "http.response.start"))


def _app_with_framework_errors() -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/typed")
    async def typed(count: int) -> dict[str, int]:
        return {"count": count}

    @app.get("/teapot")
    async def teapot() -> None:
        raise HTTPException(TEAPOT_STATUS, detail=SECRET_TEXT, headers={"X-Extra": "1"})

    return app


async def _call(app: FastAPI, method: str, url: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=GATEWAY_BASE_URL
    ) as client:
        return await client.request(method, url)


def test_erro_carrega_codigo_mensagem_protocolo_e_cabecalhos_informados() -> None:
    """O erro padrão guarda o status, o código, a mensagem, o protocolo e os cabeçalhos extras."""

    # Arrange / Act
    error = ApiError(
        HTTPStatus.TOO_MANY_REQUESTS,
        ErrorCode.RATE_LIMITED,
        "Aguarde.",
        protocolo="abc",
        headers={"Retry-After": "7"},
    )

    # Assert
    assert error.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert error.codigo == "LIMITE_EXCEDIDO"
    assert error.mensagem == "Aguarde."
    assert error.protocolo == "abc"
    assert error.headers == {"Retry-After": "7"}


def test_resposta_de_erro_leva_o_codigo_a_mensagem_e_o_trace_id_do_pedido_atual() -> None:
    """A resposta de erro traz o código, a mensagem e o código de rastreio do pedido em andamento.
    A resposta de erro traz o código, a mensagem e o código de rastreio do pedido em andamento."""

    # Arrange
    trace = new_trace_context()
    error = ApiError(HTTPStatus.BAD_REQUEST, ErrorCode.INVALID_PLATE, "Placa inválida.")

    # Act
    with use_trace_context(trace):
        response = build_error_response(error)

    # Assert
    body = json.loads(response.body)
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert body == {
        "erro": {"codigo": "PLACA_INVALIDA", "mensagem": "Placa inválida."},
        "trace_id": trace.trace_id,
    }


def test_resposta_de_erro_inclui_o_protocolo_e_os_cabecalhos_quando_conhecidos() -> None:
    """Quando o protocolo e um cabeçalho de espera são conhecidos, a resposta de erro os devolve."""

    # Arrange
    error = ApiError(
        HTTPStatus.GATEWAY_TIMEOUT,
        ErrorCode.UPSTREAM_TIMEOUT,
        "Lento.",
        protocolo="proto-1",
        headers={"Retry-After": "3"},
    )

    # Act
    response = build_error_response(error)

    # Assert
    body = json.loads(response.body)
    assert body["protocolo"] == "proto-1"
    assert response.headers["retry-after"] == "3"


def test_resposta_de_erro_fora_de_um_pedido_ganha_um_trace_id_novo() -> None:
    """Mesmo sem um pedido em andamento, a resposta de erro sempre traz um código de rastreio."""

    # Arrange
    error = ApiError(HTTPStatus.BAD_REQUEST, ErrorCode.INVALID_INPUT, "Inválido.")

    # Act
    body = json.loads(build_error_response(error).body)

    # Assert
    assert len(body["trace_id"]) == 32
    assert "protocolo" not in body


@pytest.mark.parametrize(
    ("method", "url", "status", "code"),
    [
        ("GET", "/nao-existe", HTTPStatus.NOT_FOUND, "NAO_ENCONTRADO"),
        ("POST", "/typed", HTTPStatus.METHOD_NOT_ALLOWED, "METODO_NAO_PERMITIDO"),
        ("GET", "/teapot", TEAPOT_STATUS, "ERRO_HTTP"),
        ("GET", "/typed?count=abc", HTTPStatus.BAD_REQUEST, "ENTRADA_INVALIDA"),
    ],
)
async def test_erros_do_proprio_framework_saem_no_formato_padrao_sem_repetir_o_que_foi_enviado(
    method: str, url: str, status: int, code: str
) -> None:
    """Rota inexistente, método errado ou dado inválido recebem a resposta de erro padrão."""

    # Arrange
    app = _app_with_framework_errors()

    # Act
    response = await _call(app, method, url)

    # Assert
    body = response.json()
    assert response.status_code == status
    assert body["erro"]["codigo"] == code
    assert SECRET_TEXT not in response.text
    assert "abc" not in response.text


async def test_erro_http_do_framework_mantem_os_cabecalhos_do_erro() -> None:
    """Um erro do framework que traz cabeçalhos próprios continua devolvendo esses cabeçalhos."""

    # Arrange
    app = _app_with_framework_errors()

    # Act
    response = await _call(app, "GET", "/teapot")

    # Assert
    assert response.headers["x-extra"] == "1"


async def test_falha_de_regra_do_pedido_vira_resposta_de_erro_padrao() -> None:
    """Quando uma etapa recusa o pedido, quem chama recebe a resposta de erro padrão."""

    # Arrange
    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        raise ApiError(HTTPStatus.BAD_REQUEST, ErrorCode.INVALID_JSON, "Recusado.")

    sent, send = _collector()

    # Act
    await ErrorBoundaryMiddleware(inner)(_http_scope(), _no_receive, send)

    # Assert
    assert _status_of(sent) == HTTPStatus.BAD_REQUEST
    assert _body_of(sent)["erro"]["codigo"] == "JSON_INVALIDO"


async def test_falha_inesperada_vira_erro_interno_e_o_log_nao_guarda_a_mensagem(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Uma falha inesperada devolve um erro genérico e o registro não revela o conteúdo do erro."""

    # Arrange
    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        raise RuntimeError(SECRET_TEXT)

    sent, send = _collector()
    caplog.set_level(logging.ERROR, logger="api_gateway.errors")

    # Act
    await ErrorBoundaryMiddleware(inner)(_http_scope(), _no_receive, send)

    # Assert
    assert _status_of(sent) == HTTPStatus.INTERNAL_SERVER_ERROR
    assert _body_of(sent)["erro"]["codigo"] == "ERRO_INTERNO"
    record = caplog.records[-1]
    assert record.getMessage() == "unhandled_error"
    assert record.__dict__["error_type"] == "RuntimeError"
    assert SECRET_TEXT not in caplog.text
    assert SECRET_TEXT not in json.dumps(_body_of(sent))


@pytest.mark.parametrize(
    "error",
    [
        ApiError(HTTPStatus.BAD_REQUEST, ErrorCode.INVALID_INPUT, "Tarde demais."),
        RuntimeError("tarde demais"),
    ],
)
async def test_falha_depois_de_a_resposta_comecar_nao_e_escondida(error: Exception) -> None:
    """Se a falha acontece depois de a resposta já ter começado, ela segue adiante sem ser
    escondida."""

    # Arrange
    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise error

    sent, send = _collector()

    # Act / Assert
    with pytest.raises(type(error)):
        await ErrorBoundaryMiddleware(inner)(_http_scope(), _no_receive, send)

    assert _status_of(sent) == HTTPStatus.OK


async def test_conexoes_que_nao_sao_pedidos_http_passam_direto() -> None:
    """Eventos que não são pedidos comuns, como o início do serviço, passam direto pela proteção."""

    # Arrange
    received: list[str] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        received.append(scope["type"])

    scope: Scope = {"type": "lifespan"}

    # Act
    await ErrorBoundaryMiddleware(inner)(scope, _no_receive, _collector()[1])

    # Assert
    assert received == ["lifespan"]


def test_registro_de_falha_sem_pilha_ainda_funciona_sem_local(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Uma falha que ainda não tem histórico de execução é registrada mesmo sem o local do erro."""

    # Arrange
    caplog.set_level(logging.ERROR, logger="api_gateway.errors")

    # Act
    log_unexpected_error(ValueError("sem pilha"))

    # Assert
    record = caplog.records[-1]
    assert record.__dict__["error_location"] is None
    assert record.__dict__["error_type"] == "ValueError"
