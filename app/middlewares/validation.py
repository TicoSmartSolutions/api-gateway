"""Validation step of the chain: basic format checks before a request reaches an API.

Checks, in order: body size (16 KB, every request), path parameters (UUIDs), forwarded headers
(printable ASCII only, so the HTTP client can always send them), ``Idempotency-Key``,
``Content-Type`` and JSON body with its required fields, plate and UUIDs. Business rules stay in
the APIs; the gateway only blocks what is obviously malformed.

The body is read once (it is capped at 16 KB) and replayed to the next application byte for byte,
so webhooks keep the raw payload their HMAC is computed on. Which routes and fields are checked
comes from the ``EndpointCatalog`` (data, no code per route). Messages never echo the input.
"""

import json
import re
from http import HTTPStatus
from typing import Any, Final

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from vehicle_debts_common.plate import is_valid_plate

from app.endpoints import (
    PATH_PARAMETER_KINDS,
    SLUG_PATTERN,
    UUID_V4_PATTERN,
    BodyField,
    Endpoint,
    EndpointCatalog,
    EndpointMatch,
    ValueKind,
)
from app.errors import ApiError, ErrorCode
from app.proxy import FORWARDED_REQUEST_HEADERS

MAX_BODY_BYTES: Final = 16 * 1024
JSON_MEDIA_TYPE: Final = "application/json"
IDEMPOTENCY_KEY_HEADER: Final = "idempotency-key"
# What an HTTP client can always put on the wire: horizontal tab and printable ASCII. Anything
# else (latin-1 bytes such as ``\xe9``, control characters) makes the client raise, and that must
# never happen inside the circuit breaker.
SENDABLE_HEADER_VALUE: Final = re.compile(r"[\t\x20-\x7e]*")

_BAD_REQUEST = HTTPStatus.BAD_REQUEST
_PATTERN_BY_KIND = {ValueKind.UUID: UUID_V4_PATTERN, ValueKind.SLUG: SLUG_PATTERN}


class ValidationMiddleware:
    """Pure ASGI middleware that rejects malformed requests with 400."""

    def __init__(
        self,
        app: ASGIApp,
        catalog: EndpointCatalog | None = None,
        max_body_bytes: int = MAX_BODY_BYTES,
    ) -> None:
        """Creates the middleware.

        Args:
            app: The wrapped ASGI application.
            catalog: Endpoints to validate. Requests that match none pass through (404 later).
            max_body_bytes: Maximum request body size.
        """

        self._app = app
        self._catalog = catalog if catalog is not None else EndpointCatalog()
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Validates the request, then replays the buffered body to the application."""

        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        _check_declared_size(headers, self._max_body_bytes)
        body = await _read_body(receive, self._max_body_bytes)
        if body is None:  # The client went away before sending the whole body.
            return

        match = self._catalog.match(scope["method"], scope["path"])
        if match is not None:
            _validate_request(match, headers, body)

        await self._app(scope, _replay_body(body, receive), send)


def _check_declared_size(headers: Headers, max_body_bytes: int) -> None:
    """Rejects a request whose ``Content-Length`` is invalid or already over the limit."""

    declared = headers.get("content-length")
    if declared is None:
        return

    if not declared.isascii() or not declared.isdigit():
        raise ApiError(_BAD_REQUEST, ErrorCode.INVALID_INPUT, "Cabeçalho Content-Length inválido.")

    if int(declared) > max_body_bytes:
        raise _body_too_large(max_body_bytes)


def _body_too_large(max_body_bytes: int) -> ApiError:
    """Builds the error for an oversized body."""

    return ApiError(
        _BAD_REQUEST,
        ErrorCode.BODY_TOO_LARGE,
        f"O corpo do pedido excede o limite de {max_body_bytes // 1024} KB.",
    )


async def _read_body(receive: Receive, max_body_bytes: int) -> bytes | None:
    """Reads the whole body, failing as soon as it exceeds the limit (chunked uploads too).

    Returns:
        The body bytes, or ``None`` if the client disconnected first.
    """

    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return None

        chunk = message.get("body", b"")
        size += len(chunk)
        if size > max_body_bytes:
            raise _body_too_large(max_body_bytes)

        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


def _replay_body(body: bytes, receive: Receive) -> Receive:
    """Returns a ``receive`` that serves the buffered body once, then the original events."""

    delivered = False

    async def replay() -> Message:
        nonlocal delivered
        if delivered:
            return await receive()

        delivered = True

        return {"type": "http.request", "body": body, "more_body": False}

    return replay


def _validate_request(match: EndpointMatch, headers: Headers, body: bytes) -> None:
    """Runs the checks of the matched endpoint."""

    _validate_path_params(match.path_params)
    _validate_forwarded_headers(headers)

    endpoint = match.endpoint
    if endpoint.requires_idempotency_key:
        _validate_idempotency_key(headers)

    if endpoint.body is not None:
        _validate_json_body(endpoint, headers, body)


def _validate_path_params(path_params: dict[str, str]) -> None:
    """Checks that every path parameter has the expected format (UUID or slug)."""

    for name, value in path_params.items():
        pattern = _PATTERN_BY_KIND[PATH_PARAMETER_KINDS[name]]
        if pattern.fullmatch(value) is None:
            raise ApiError(
                _BAD_REQUEST, ErrorCode.INVALID_ID, f"O identificador '{name}' é inválido."
            )


def _validate_forwarded_headers(headers: Headers) -> None:
    """Rejects a header the gateway forwards when its value cannot be sent upstream."""

    for name in FORWARDED_REQUEST_HEADERS:
        for value in headers.getlist(name):
            if SENDABLE_HEADER_VALUE.fullmatch(value) is None:
                raise ApiError(
                    _BAD_REQUEST, ErrorCode.INVALID_INPUT, f"O cabeçalho '{name}' é inválido."
                )


def _validate_idempotency_key(headers: Headers) -> None:
    """Requires an ``Idempotency-Key`` header holding a UUID."""

    value = headers.get(IDEMPOTENCY_KEY_HEADER)
    if value is None or UUID_V4_PATTERN.fullmatch(value) is None:
        raise ApiError(
            _BAD_REQUEST,
            ErrorCode.INVALID_IDEMPOTENCY_KEY,
            "O cabeçalho Idempotency-Key é obrigatório e deve ser um UUID.",
        )


def _validate_json_body(endpoint: Endpoint, headers: Headers, body: bytes) -> None:
    """Checks ``Content-Type``, JSON syntax and the required fields of the body."""

    media_type = headers.get("content-type", "").split(";", maxsplit=1)[0].strip().lower()
    if media_type != JSON_MEDIA_TYPE:
        raise ApiError(
            _BAD_REQUEST,
            ErrorCode.INVALID_CONTENT_TYPE,
            f"O Content-Type deve ser {JSON_MEDIA_TYPE}.",
        )

    payload = _parse_json_object(body)
    _validate_fields(payload, endpoint.body or ())


def _parse_json_object(body: bytes) -> dict[str, Any]:
    """Parses the body as a JSON object."""

    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):  # ValueError covers malformed JSON and bad UTF-8.
        raise ApiError(
            _BAD_REQUEST, ErrorCode.INVALID_JSON, "O corpo não é um JSON válido."
        ) from None

    if not isinstance(payload, dict):
        raise ApiError(_BAD_REQUEST, ErrorCode.INVALID_JSON, "O corpo deve ser um objeto JSON.")

    return payload


def _validate_fields(payload: dict[str, Any], fields: tuple[BodyField, ...]) -> None:
    """Checks that each required field is present and has the expected kind."""

    for field in fields:
        value = payload.get(field.name)
        if value is None or value == "":
            raise ApiError(
                _BAD_REQUEST,
                ErrorCode.MISSING_FIELD,
                f"O campo '{field.name}' é obrigatório.",
            )

        _validate_value(field, value)


def _validate_value(field: BodyField, value: Any) -> None:
    """Checks one field value against its kind (recursing into objects)."""

    if field.kind is ValueKind.PLATE:
        _require(is_valid_plate(value), ErrorCode.INVALID_PLATE, "A placa informada é inválida.")
    elif field.kind is ValueKind.UUID:
        is_uuid = isinstance(value, str) and UUID_V4_PATTERN.fullmatch(value) is not None
        _require(is_uuid, ErrorCode.INVALID_ID, f"O campo '{field.name}' deve ser um UUID.")
    elif field.kind is ValueKind.OBJECT:
        _require(isinstance(value, dict), ErrorCode.INVALID_INPUT, _must_be("um objeto", field))
        _validate_fields(value, field.fields)
    else:
        _require(isinstance(value, str), ErrorCode.INVALID_INPUT, _must_be("um texto", field))


def _must_be(description: str, field: BodyField) -> str:
    """Builds the message for a field of the wrong type."""

    return f"O campo '{field.name}' deve ser {description}."


def _require(condition: bool, code: ErrorCode, message: str) -> None:
    """Raises a 400 ``ApiError`` unless ``condition`` holds."""

    if not condition:
        raise ApiError(_BAD_REQUEST, code, message)
