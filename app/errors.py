"""Standard error format of the public API (plan section 9.2) and its handlers.

Every error the gateway produces has the same body::

    {"erro": {"codigo": "...", "mensagem": "..."}, "trace_id": "...", "protocolo": "..."}

``protocolo`` is only present when known. Middlewares and routes raise ``ApiError``; the
``ErrorBoundaryMiddleware`` (and the registered handlers) turn it into the response, so there is
one place that knows the format. Messages are user-facing (PT-BR) and never echo the input.
"""

import logging
import traceback
from collections.abc import Mapping
from enum import StrEnum
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from vehicle_debts_common.tracing import current_trace_context, new_trace_context

logger = logging.getLogger("api_gateway.errors")


class ErrorCode(StrEnum):
    """Stable machine-readable error codes returned in ``erro.codigo``."""

    INVALID_INPUT = "ENTRADA_INVALIDA"
    BODY_TOO_LARGE = "CORPO_MUITO_GRANDE"
    INVALID_CONTENT_TYPE = "CONTENT_TYPE_INVALIDO"
    INVALID_JSON = "JSON_INVALIDO"
    MISSING_FIELD = "CAMPO_OBRIGATORIO"
    INVALID_PLATE = "PLACA_INVALIDA"
    INVALID_ID = "ID_INVALIDO"
    INVALID_IDEMPOTENCY_KEY = "CHAVE_IDEMPOTENCIA_INVALIDA"
    RATE_LIMITED = "LIMITE_EXCEDIDO"
    NOT_FOUND = "NAO_ENCONTRADO"
    METHOD_NOT_ALLOWED = "METODO_NAO_PERMITIDO"
    HTTP_ERROR = "ERRO_HTTP"
    UPSTREAM_UNAVAILABLE = "SERVICO_INDISPONIVEL"
    UPSTREAM_TIMEOUT = "SERVICO_LENTO"
    UPSTREAM_INVALID_RESPONSE = "RESPOSTA_INVALIDA"
    INTERNAL_ERROR = "ERRO_INTERNO"


_HTTP_ERROR_CODES: Mapping[int, ErrorCode] = {
    HTTPStatus.NOT_FOUND: ErrorCode.NOT_FOUND,
    HTTPStatus.METHOD_NOT_ALLOWED: ErrorCode.METHOD_NOT_ALLOWED,
}
_HTTP_ERROR_MESSAGES: Mapping[int, str] = {
    HTTPStatus.NOT_FOUND: "Recurso não encontrado.",
    HTTPStatus.METHOD_NOT_ALLOWED: "Método não permitido para este recurso.",
}
_GENERIC_HTTP_MESSAGE = "Não foi possível atender o pedido."
_INVALID_INPUT_MESSAGE = "Os dados informados são inválidos."
_INTERNAL_ERROR_MESSAGE = "Ocorreu um erro inesperado. Tente novamente."


class ApiError(Exception):
    """An error that must reach the client in the standard format."""

    def __init__(
        self,
        status_code: int,
        codigo: ErrorCode | str,
        mensagem: str,
        *,
        protocolo: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Creates the error.

        Args:
            status_code: HTTP status of the response.
            codigo: Machine-readable code (``erro.codigo``).
            mensagem: User-facing message (PT-BR). Never include user input in it.
            protocolo: Protocol of the query, when the error relates to one.
            headers: Extra response headers (e.g. ``Retry-After``).
        """

        super().__init__(f"{status_code} {codigo}")
        self.status_code = status_code
        self.codigo = str(codigo)
        self.mensagem = mensagem
        self.protocolo = protocolo
        self.headers = dict(headers) if headers else None


def build_error_response(error: ApiError) -> JSONResponse:
    """Builds the standard error response, with the ``trace_id`` of the current request."""

    trace = current_trace_context() or new_trace_context()
    body: dict[str, Any] = {
        "erro": {"codigo": error.codigo, "mensagem": error.mensagem},
        "trace_id": trace.trace_id,
    }
    if error.protocolo:
        body["protocolo"] = error.protocolo

    return JSONResponse(body, status_code=error.status_code, headers=error.headers)


def _http_exception_to_error(exc: StarletteHTTPException) -> ApiError:
    """Converts a Starlette/FastAPI HTTP exception (404, 405...) to ``ApiError``."""

    return ApiError(
        exc.status_code,
        _HTTP_ERROR_CODES.get(exc.status_code, ErrorCode.HTTP_ERROR),
        _HTTP_ERROR_MESSAGES.get(exc.status_code, _GENERIC_HTTP_MESSAGE),
        headers=exc.headers,
    )


async def _handle_http_exception(_request: Request, exc: Exception) -> Response:
    """Exception handler for ``HTTPException`` (never echoes ``detail``)."""

    assert isinstance(exc, StarletteHTTPException)

    return build_error_response(_http_exception_to_error(exc))


async def _handle_request_validation_error(_request: Request, _exc: Exception) -> Response:
    """Exception handler for request validation: 400, without echoing the rejected input."""

    error = ApiError(HTTPStatus.BAD_REQUEST, ErrorCode.INVALID_INPUT, _INVALID_INPUT_MESSAGE)

    return build_error_response(error)


def register_exception_handlers(app: FastAPI) -> None:
    """Makes the framework's own errors (404, 405, invalid request) use the standard format."""

    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(RequestValidationError, _handle_request_validation_error)


class ErrorBoundaryMiddleware:
    """Pure ASGI middleware that turns ``ApiError`` and unexpected exceptions into responses.

    It sits inside CORS (so error responses carry CORS headers) and inside the trace (so they
    carry ``trace_id``). Inner middlewares signal a rejection by raising ``ApiError``.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Creates the middleware around ``app``."""

        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Runs the wrapped application and converts what it raises."""

        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        response_started = False

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            response_started = response_started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self._app(scope, receive, tracking_send)
        except ApiError as error:
            if response_started:
                raise
            await build_error_response(error)(scope, receive, send)
        except Exception as exc:
            if response_started:
                raise
            _log_unexpected_error(exc)
            await build_error_response(_internal_error())(scope, receive, send)


def _internal_error() -> ApiError:
    """Returns the generic 500 error."""

    return ApiError(
        HTTPStatus.INTERNAL_SERVER_ERROR, ErrorCode.INTERNAL_ERROR, _INTERNAL_ERROR_MESSAGE
    )


def _log_unexpected_error(exc: Exception) -> None:
    """Logs an unexpected exception without its message (it may carry user data)."""

    frames = traceback.extract_tb(exc.__traceback__)
    location = f"{frames[-1].filename}:{frames[-1].lineno}" if frames else None
    logger.error(
        "unhandled_error",
        extra={"error_type": type(exc).__name__, "error_location": location},
    )
