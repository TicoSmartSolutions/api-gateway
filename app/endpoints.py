"""Catalog of the public endpoints (plan section 9.2): the routes as data.

One list describes what the gateway exposes and what it validates before the request reaches an
API. There is no open prefix: a request that matches no endpoint is answered with 404. The
middlewares (validation, access log) read this catalog; the proxy routes (T-24) are built from the
same ``name`` and ``template`` so the two never drift apart. Templates use the FastAPI syntax.

Adding an endpoint is one entry here (open/closed): no middleware changes. The catalog also says
where the protocol of a request is read from (``protocol_source``), so the journey step binds it to
the logs without any code per route.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

UUID_V4_PATTERN: Final = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", re.IGNORECASE
)
SLUG_PATTERN: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
WEBHOOK_PREFIX: Final = "/webhooks/"
# Name of the protocol, both as path parameter and as body field.
PROTOCOL_PARAMETER: Final = "protocolo"
_TEMPLATE_PARAMETER: Final = re.compile(r"\{(\w+)\}")


class ValueKind(StrEnum):
    """Kinds of value the validation middleware knows how to check."""

    STRING = "string"
    PLATE = "plate"
    UUID = "uuid"
    OBJECT = "object"
    SLUG = "slug"


class ProtocolSource(StrEnum):
    """Where the protocol of a request is found (the journey step reads it from there)."""

    PATH = "path"
    BODY = "body"


# Kind of every path parameter used in a template. A new parameter must be declared here.
PATH_PARAMETER_KINDS: Final[dict[str, ValueKind]] = {
    PROTOCOL_PARAMETER: ValueKind.UUID,
    "pedido_id": ValueKind.UUID,
    "gateway": ValueKind.SLUG,
}


@dataclass(frozen=True, slots=True)
class BodyField:
    """A required field of a JSON body (``fields`` describes the content of an ``OBJECT``)."""

    name: str
    kind: ValueKind
    fields: tuple["BodyField", ...] = ()


@dataclass(frozen=True, slots=True)
class Endpoint:
    """One public endpoint.

    Attributes:
        name: Stable identifier (the proxy table of T-24 is keyed by it).
        method: HTTP method.
        template: Path template with ``{param}`` placeholders (FastAPI syntax).
        body: Required JSON fields; ``None`` means the body is not inspected (webhooks keep
            the raw bytes, GETs have no body).
        requires_idempotency_key: Whether ``Idempotency-Key`` (a UUID) is mandatory.
        protocol_source: Where the request carries the protocol; ``None`` when it does not (the
            gateway then learns the journey from the answer of the owner API).
    """

    name: str
    method: str
    template: str
    body: tuple[BodyField, ...] | None = None
    requires_idempotency_key: bool = False
    protocol_source: ProtocolSource | None = None

    @property
    def is_webhook(self) -> bool:
        """Tells whether this endpoint receives payment gateway webhooks."""

        return self.template.startswith(WEBHOOK_PREFIX)


@dataclass(frozen=True, slots=True)
class EndpointMatch:
    """An endpoint matched to a request path, with the raw path parameters."""

    endpoint: Endpoint
    path_params: dict[str, str]


PUBLIC_ENDPOINTS: Final[tuple[Endpoint, ...]] = (
    Endpoint(
        name="consulta.create",
        method="POST",
        template="/api/v1/consultas",
        body=(BodyField("placa", ValueKind.PLATE),),
    ),
    Endpoint(
        name="consulta.get",
        method="GET",
        template="/api/v1/consultas/{protocolo}",
        protocol_source=ProtocolSource.PATH,
    ),
    Endpoint(
        name="consulta.payment_options",
        method="GET",
        template="/api/v1/consultas/{protocolo}/pagamentos",
        protocol_source=ProtocolSource.PATH,
    ),
    Endpoint(
        name="pagamento.card_gateway", method="GET", template="/api/v1/pagamentos/gateway-cartao"
    ),
    Endpoint(
        name="pedido.create",
        method="POST",
        template="/api/v1/pedidos",
        requires_idempotency_key=True,
        protocol_source=ProtocolSource.BODY,
        body=(
            BodyField(PROTOCOL_PARAMETER, ValueKind.UUID),
            BodyField("opcao", ValueKind.STRING),
            BodyField("pagamento", ValueKind.OBJECT, (BodyField("forma", ValueKind.STRING),)),
        ),
    ),
    Endpoint(
        name="pedido.pay",
        method="POST",
        template="/api/v1/pedidos/{pedido_id}/pagamentos",
        requires_idempotency_key=True,
        body=(BodyField("forma", ValueKind.STRING),),
    ),
    Endpoint(name="pedido.get", method="GET", template="/api/v1/pedidos/{pedido_id}"),
    Endpoint(name="webhook.receive", method="POST", template="/webhooks/{gateway}"),
)


def _compile_template(template: str) -> re.Pattern[str]:
    """Compiles a path template into a regex with one named group per parameter."""

    unknown = set(_TEMPLATE_PARAMETER.findall(template)) - PATH_PARAMETER_KINDS.keys()
    if unknown:
        raise ValueError(f"Unknown path parameters in {template!r}: {sorted(unknown)}.")

    parts = _TEMPLATE_PARAMETER.split(template)
    pattern = "".join(
        f"(?P<{part}>[^/]+)" if index % 2 else re.escape(part) for index, part in enumerate(parts)
    )

    return re.compile(pattern)


class EndpointCatalog:
    """Finds the endpoint of a request by method and path."""

    def __init__(self, endpoints: Iterable[Endpoint] = PUBLIC_ENDPOINTS) -> None:
        """Compiles the templates once.

        Raises:
            ValueError: If a template uses a path parameter that has no declared kind.
        """

        self._entries = tuple(
            (endpoint, _compile_template(endpoint.template)) for endpoint in endpoints
        )

    def match(self, method: str, path: str) -> EndpointMatch | None:
        """Returns the endpoint for ``method`` and ``path``, or ``None`` if there is none."""

        for endpoint, pattern in self._entries:
            if endpoint.method != method:
                continue

            matched = pattern.fullmatch(path)
            if matched is not None:
                return EndpointMatch(endpoint, matched.groupdict())

        return None
