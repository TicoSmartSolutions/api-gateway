"""Request body helpers shared by the steps that inspect it (validation and journey).

The body is read once, capped, and replayed byte for byte to the next application, so webhooks
keep the raw payload their HMAC is computed on.
"""

from http import HTTPStatus
from typing import Final

from starlette.types import Message, Receive

from app.errors import ApiError, ErrorCode

MAX_BODY_BYTES: Final = 16 * 1024


def body_too_large(max_body_bytes: int) -> ApiError:
    """Builds the error for an oversized body."""

    return ApiError(
        HTTPStatus.BAD_REQUEST,
        ErrorCode.BODY_TOO_LARGE,
        f"O corpo do pedido excede o limite de {max_body_bytes // 1024} KB.",
    )


async def read_body(receive: Receive, max_body_bytes: int) -> bytes | None:
    """Reads the whole body, failing as soon as it exceeds the limit (chunked uploads too).

    Returns:
        The body bytes, or ``None`` if the client disconnected first.

    Raises:
        ApiError: 400 if the body is over ``max_body_bytes``.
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
            raise body_too_large(max_body_bytes)

        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


def replay_body(body: bytes, receive: Receive) -> Receive:
    """Returns a ``receive`` that serves the buffered body once, then the original events."""

    delivered = False

    async def replay() -> Message:
        nonlocal delivered
        if delivered:
            return await receive()

        delivered = True

        return {"type": "http.request", "body": body, "more_body": False}

    return replay
