"""Aggregator of the consultation and the payment simulation (RF-1, RF-2, decisions 11 and 12).

The gateway asks ``debts-search-api`` for the consultation and, when it is complete, asks
``payments-api`` for the payment options and adds them as ``pagamentos``. It only assembles the
answer: it never calculates, rounds or invents a value.

* 200 from the consultation: add ``pagamentos`` (the ``{"opcoes": [...]}`` object of the
  simulation), or ``null`` when only the simulation failed (the app retries with the ``GET``).
* 202 (still running) and every error of the consultation: passed through, without simulation.

Money values are never parsed into floats: the two upstream bodies are validated and then joined
as raw JSON text, so ``1800.00`` reaches the client exactly as the owner API wrote it.

Timeouts: the consultation uses the timeout of its destination (10 s) and the simulation is
capped at 5 s, so the whole request stays below the 20 s of the browser.

Journey: the proxy joins the journey (``trace_id`` and protocol) from the answer of every call, so
the simulation already goes out, and is logged, under the journey of the consultation.
"""

import json
import logging
from http import HTTPStatus
from typing import Any, Final

from starlette.responses import Response

from app.endpoints import PROTOCOL_PARAMETER
from app.errors import ApiError, ErrorCode
from app.proxy import OutgoingRequest, ProxyService

CONSULTA_ENDPOINTS: Final = frozenset({"consulta.create", "consulta.get"})
SIMULATION_ENDPOINT: Final = "consulta.payment_options"
SIMULATION_TIMEOUT_SECONDS: Final = 5.0
JSON_MEDIA_TYPE: Final = "application/json"

_INVALID_CONSULTA_MESSAGE = "O serviço de consulta devolveu uma resposta inválida. Tente novamente."
_logger = logging.getLogger("api_gateway.aggregator")


class ConsultaAggregator:
    """Joins the consultation of ``debts-search-api`` with the simulation of ``payments-api``."""

    def __init__(
        self,
        proxy: ProxyService,
        simulation_timeout_seconds: float = SIMULATION_TIMEOUT_SECONDS,
    ) -> None:
        """Creates the aggregator.

        Args:
            proxy: Service used for both upstream calls.
            simulation_timeout_seconds: Time limit of the simulation call.
        """

        self._proxy = proxy
        self._simulation_timeout_seconds = simulation_timeout_seconds

    async def aggregate(self, endpoint_name: str, outgoing: OutgoingRequest) -> Response:
        """Answers ``POST /consultas`` or ``GET /consultas/{protocolo}``.

        Args:
            endpoint_name: One of ``CONSULTA_ENDPOINTS``.
            outgoing: The request to forward to the consultation API.

        Raises:
            ApiError: 502/504 if the consultation API fails (a failing simulation never raises).
        """

        consulta = await self._proxy.call(endpoint_name, outgoing)  # Joins the journey (proxy).
        if consulta.status_code != HTTPStatus.OK:
            return consulta.to_response(outgoing.path_params.get(PROTOCOL_PARAMETER))

        protocolo = _read_protocol(consulta.body)
        pagamentos = await self._simulate(protocolo)
        body = _append_member(consulta.body, "pagamentos", pagamentos or b"null")

        return Response(body, HTTPStatus.OK, media_type=JSON_MEDIA_TYPE)

    async def _simulate(self, protocolo: str) -> bytes | None:
        """Fetches the payment options; returns their raw JSON, or ``None`` if unavailable."""

        outgoing = OutgoingRequest(path_params={PROTOCOL_PARAMETER: protocolo})
        try:
            simulation = await self._proxy.call(
                SIMULATION_ENDPOINT, outgoing, timeout_seconds=self._simulation_timeout_seconds
            )
        except ApiError as error:
            _log_simulation_failure(f"upstream_{error.status_code}")
            return None

        if simulation.status_code != HTTPStatus.OK:
            _log_simulation_failure(f"status_{simulation.status_code}")
            return None

        if not _is_simulation(simulation.body):
            _log_simulation_failure("invalid_body")
            return None

        return simulation.body.strip()


def _log_simulation_failure(reason: str) -> None:
    """Logs that the consultation goes out without options (the app retries with the GET).

    The protocol is not an argument: it is in the log context (bound from the request or from the
    answer of the consultation API), so no identifier is written by hand.
    """

    _logger.warning("payment_simulation_unavailable", extra={"reason": reason})


def _read_protocol(body: bytes) -> str:
    """Validates the consultation body and returns its protocol.

    Raises:
        ApiError: 502 if the body is not a JSON object with a ``protocolo``.
    """

    payload = _parse_object(body)
    protocolo = payload.get("protocolo") if payload is not None else None
    if not isinstance(protocolo, str) or not protocolo:
        raise ApiError(
            HTTPStatus.BAD_GATEWAY,
            ErrorCode.UPSTREAM_INVALID_RESPONSE,
            _INVALID_CONSULTA_MESSAGE,
        )

    return protocolo


def _is_simulation(body: bytes) -> bool:
    """Tells whether the body is the simulation format: an object with a list ``opcoes``."""

    payload = _parse_object(body)

    return payload is not None and isinstance(payload.get("opcoes"), list)


def _parse_object(body: bytes) -> dict[str, Any] | None:
    """Parses UTF-8 JSON that must be an object; ``None`` for anything else."""

    try:
        payload = json.loads(body.decode("utf-8"))
    except ValueError:  # Bad UTF-8 and malformed JSON.
        return None

    return payload if isinstance(payload, dict) else None


def _append_member(object_body: bytes, name: str, value_json: bytes) -> bytes:
    """Adds ``"name": value`` to a JSON object without re-serializing the rest of it.

    Both inputs were validated as UTF-8 JSON. Parsing and dumping would turn money into floats, so
    the new member is written as text before the closing brace.
    """

    head = object_body.decode("utf-8").rstrip()[:-1].rstrip()
    separator = "" if head.endswith("{") else ","
    member = f"{json.dumps(name)}:{value_json.decode('utf-8')}"

    return f"{head}{separator}{member}}}".encode()
