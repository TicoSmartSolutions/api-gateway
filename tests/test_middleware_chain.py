"""Tests of ``app/middlewares/__init__.py``: the order of the chain and CORS (TC-17)."""

from http import HTTPStatus
from typing import Final

import httpx
import pytest
from app.endpoints import EndpointCatalog
from app.errors import ErrorBoundaryMiddleware
from app.middlewares import (
    CORS_ALLOWED_HEADERS,
    CORS_ALLOWED_METHODS,
    CORS_EXPOSED_HEADERS,
    build_middleware_chain,
)
from app.middlewares.access_log import AccessLogMiddleware
from app.middlewares.journey import JourneyMiddleware
from app.middlewares.rate_limit import RateLimitMiddleware, RedisFixedWindowCounter
from app.middlewares.validation import ValidationMiddleware
from app.settings import Settings
from fakeredis.aioredis import FakeRedis
from starlette.middleware.cors import CORSMiddleware
from vehicle_debts_common.tracing import TraceMiddleware

from tests.support import FRONTEND_ORIGIN, TRACE_ID_HEADER, UpstreamStub, json_headers

OTHER_ORIGIN: Final = "https://site-malicioso.example"
CARD_GATEWAY_PATH: Final = "/api/v1/pagamentos/gateway-cartao"


def _preflight_headers(origin: str, method: str = "POST") -> dict[str, str]:
    return {
        "Origin": origin,
        "Access-Control-Request-Method": method,
        "Access-Control-Request-Headers": "Content-Type, Idempotency-Key",
    }


def test_cadeia_aplica_rastreio_registro_cors_erros_limite_validacao_e_jornada_nessa_ordem(
    settings: Settings, redis: FakeRedis
) -> None:
    """Os pedidos passam por rastreio, registro, CORS, tratamento de erro, limite, validação e
    jornada, nessa ordem: o registro de chegada vem antes de tudo e o protocolo só é ligado ao
    log depois de validado."""

    # Arrange
    counter = RedisFixedWindowCounter(redis)

    # Act
    chain = build_middleware_chain(settings, counter)

    # Assert
    assert [m.cls for m in chain] == [
        TraceMiddleware,
        AccessLogMiddleware,
        CORSMiddleware,
        ErrorBoundaryMiddleware,
        RateLimitMiddleware,
        ValidationMiddleware,
        JourneyMiddleware,
    ]


def test_cadeia_usa_os_limites_das_configuracoes_e_o_catalogo_informado(
    settings: Settings, redis: FakeRedis
) -> None:
    """A cadeia usa os limites das configurações e o mesmo catálogo de rotas nas etapas que o
    consultam."""

    # Arrange
    counter = RedisFixedWindowCounter(redis)
    catalog = EndpointCatalog()

    # Act
    chain = build_middleware_chain(settings, counter, catalog)

    # Assert
    by_class = {m.cls: m.kwargs for m in chain}
    assert by_class[AccessLogMiddleware]["catalog"] is catalog
    assert by_class[ValidationMiddleware]["catalog"] is catalog
    assert by_class[JourneyMiddleware]["catalog"] is catalog
    assert by_class[RateLimitMiddleware]["counter"] is counter
    assert by_class[RateLimitMiddleware]["api_limit_per_minute"] == settings.rate_limit_per_minute
    assert (
        by_class[RateLimitMiddleware]["webhook_limit_per_minute"]
        == settings.webhook_rate_limit_per_minute
    )


def test_cadeia_monta_um_catalogo_padrao_quando_nenhum_e_informado(
    settings: Settings, redis: FakeRedis
) -> None:
    """Sem um catálogo informado, a cadeia usa o catálogo das rotas públicas para todas as etapas.
    Sem um catálogo informado, a cadeia usa o catálogo das rotas públicas para todas as etapas."""

    # Arrange
    counter = RedisFixedWindowCounter(redis)

    # Act
    chain = build_middleware_chain(settings, counter)

    # Assert
    catalogs = [m.kwargs["catalog"] for m in chain if "catalog" in m.kwargs]
    assert len(catalogs) == 3
    assert catalogs[0] is catalogs[1] is catalogs[2]
    assert isinstance(catalogs[0], EndpointCatalog)


async def test_origem_do_site_pode_fazer_a_pergunta_previa_do_navegador(
    client: httpx.AsyncClient,
) -> None:
    """O navegador do site oficial pode perguntar antes se pode enviar o pedido, e recebe a
    permissão."""

    # Arrange
    headers = _preflight_headers(FRONTEND_ORIGIN)

    # Act
    response = await client.options("/api/v1/pedidos", headers=headers)

    # Assert
    assert response.status_code == HTTPStatus.OK
    assert response.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    allowed_methods = response.headers["access-control-allow-methods"]
    assert all(method in allowed_methods for method in CORS_ALLOWED_METHODS)
    allowed_headers = response.headers["access-control-allow-headers"].lower()
    assert all(header.lower() in allowed_headers for header in CORS_ALLOWED_HEADERS)
    assert response.headers["access-control-max-age"] == "600"


async def test_origem_de_outro_site_e_recusada_na_pergunta_previa(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Um site que não é o oficial é recusado quando o navegador pergunta se pode enviar pedidos."""

    # Arrange
    headers = _preflight_headers(OTHER_ORIGIN)

    # Act
    response = await client.options("/api/v1/pedidos", headers=headers)

    # Assert
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "access-control-allow-origin" not in response.headers
    assert upstream.calls() == []


async def test_resposta_para_outro_site_nao_libera_a_leitura_pelo_navegador(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """A resposta a um pedido vindo de outro site não traz a permissão de leitura pelo navegador."""

    # Arrange
    upstream.respond("GET", CARD_GATEWAY_PATH, 200, "{}")

    # Act
    response = await client.get(CARD_GATEWAY_PATH, headers={"Origin": OTHER_ORIGIN})

    # Assert
    assert "access-control-allow-origin" not in response.headers


async def test_resposta_ao_site_oficial_libera_a_leitura_do_trace_id_e_do_tempo_de_espera(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """A resposta ao site oficial permite ler o código de rastreio e o tempo de espera."""

    # Arrange
    upstream.respond("GET", CARD_GATEWAY_PATH, 200, "{}")

    # Act
    response = await client.get(CARD_GATEWAY_PATH, headers={"Origin": FRONTEND_ORIGIN})

    # Assert
    exposed = response.headers["access-control-expose-headers"]
    assert response.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    assert all(header in exposed for header in CORS_EXPOSED_HEADERS)
    assert TRACE_ID_HEADER in response.headers


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("GET", "/nao-existe", None, HTTPStatus.NOT_FOUND),
        ("POST", "/api/v1/consultas", b"invalido", HTTPStatus.BAD_REQUEST),
    ],
)
async def test_respostas_de_erro_tambem_podem_ser_lidas_pelo_site_oficial(
    client: httpx.AsyncClient, method: str, path: str, body: bytes | None, status: int
) -> None:
    """Mesmo as respostas de erro trazem a permissão para o site oficial ler o motivo."""

    # Arrange
    headers = json_headers({"Origin": FRONTEND_ORIGIN})

    # Act
    response = await client.request(method, path, content=body, headers=headers)

    # Assert
    assert response.status_code == status
    assert response.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
