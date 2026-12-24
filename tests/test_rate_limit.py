"""Tests of ``app/middlewares/rate_limit.py``."""

import dataclasses
import json
import logging
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any, Final, Self

import pytest
from app.errors import ApiError
from app.middlewares import rate_limit
from app.middlewares.rate_limit import (
    UNKNOWN_CLIENT,
    WARNING_INTERVAL_SECONDS,
    WINDOW_SECONDS,
    RateLimitBackendError,
    RateLimitDecision,
    RateLimitMiddleware,
    RedisFixedWindowCounter,
    build_redis_client,
)
from app.settings import Settings
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.types import Message, Receive, Scope, Send

from tests.conftest import AppFactory
from tests.support import (
    CONSULTA_BODY,
    FRONTEND_ORIGIN,
    PROTOCOL_ID,
    SIMULATION_BODY,
    UpstreamStub,
    assert_standard_error,
    gateway_client,
)

LIMIT: Final = 3
OTHER_IP: Final = "198.51.100.7"
GET_PATH: Final = f"/api/v1/consultas/{PROTOCOL_ID}"
WEBHOOK_PATH: Final = "/webhooks/pix-bank"
IDENTITY: Final = "api:203.0.113.10"

type AsgiApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class ScriptedPipeline:
    """Pipeline of a Redis client that answers a scripted ``(count, expire, ttl)``."""

    def __init__(self, result: tuple[int, bool, int]) -> None:
        self._result = result

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    def incr(self, key: str) -> None:
        """Queues an increment (ignored)."""

    def expire(self, key: str, seconds: int, nx: bool) -> None:
        """Queues an expiration (ignored)."""

    def ttl(self, key: str) -> None:
        """Queues a TTL read (ignored)."""

    async def execute(self) -> tuple[int, bool, int]:
        """Returns the scripted result."""

        return self._result


class ScriptedRedis:
    """Redis client whose pipeline answers a scripted result or raises an error."""

    def __init__(
        self, result: tuple[int, bool, int] = (0, True, 0), error: Exception | None = None
    ) -> None:
        self._result = result
        self._error = error

    def pipeline(self, transaction: bool = True) -> ScriptedPipeline:
        """Returns the scripted pipeline, or raises the scripted error."""

        if self._error is not None:
            raise self._error

        return ScriptedPipeline(self._result)


class MemoryCounter:
    """In-memory ``RateLimitCounter`` that records the identities and can be down."""

    def __init__(self, decision: RateLimitDecision, down: bool = False) -> None:
        self.decision = decision
        self.down = down
        self.hits: list[tuple[str, int, int]] = []

    async def hit(self, identity: str, limit: int, window_seconds: int) -> RateLimitDecision:
        """Records the hit and answers the scripted decision."""

        self.hits.append((identity, limit, window_seconds))
        if self.down:
            raise RateLimitBackendError("Down")

        return self.decision


def _limited_settings(settings: Settings, api: int = LIMIT, webhook: int = LIMIT) -> Settings:
    return dataclasses.replace(
        settings, rate_limit_per_minute=api, webhook_rate_limit_per_minute=webhook
    )


def _http_scope(path: str = "/api/v1/x", client: tuple[str, int] | None = ("1.2.3.4", 1)) -> Scope:
    return {"type": "http", "method": "GET", "path": path, "headers": [], "client": client}


async def _no_receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _ignore(message: Message) -> None:
    return None


def _recording_app(calls: list[str]) -> AsgiApp:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        calls.append(scope["type"])

    return app


# --- Redis counter ------------------------------------------------------------------------------


async def test_contador_permite_pedidos_ate_o_limite_e_recusa_o_seguinte_com_tempo_de_espera(
    redis: FakeRedis,
) -> None:
    """O contador aceita os pedidos até o limite e recusa o seguinte dizendo quanto tempo esperar.
    O contador aceita os pedidos até o limite e recusa o seguinte dizendo quanto tempo esperar."""

    # Arrange
    counter = RedisFixedWindowCounter(redis)

    # Act
    allowed = [await counter.hit(IDENTITY, LIMIT, WINDOW_SECONDS) for _ in range(LIMIT)]
    blocked = await counter.hit(IDENTITY, LIMIT, WINDOW_SECONDS)

    # Assert
    assert all(decision.allowed for decision in allowed)
    assert blocked.allowed is False
    assert 1 <= blocked.retry_after_seconds <= WINDOW_SECONDS


async def test_janela_comeca_no_primeiro_pedido_e_nao_e_renovada_pelos_seguintes(
    redis: FakeRedis,
) -> None:
    """A janela de um minuto conta a partir do primeiro pedido e não é renovada pelos seguintes."""

    # Arrange
    counter = RedisFixedWindowCounter(redis)
    await counter.hit(IDENTITY, LIMIT, WINDOW_SECONDS)
    key = "ratelimit:" + IDENTITY
    await redis.pexpire(key, 5000)

    # Act
    await counter.hit(IDENTITY, LIMIT, WINDOW_SECONDS)

    # Assert
    assert await redis.pttl(key) <= 5000


async def test_cada_pessoa_e_cada_politica_tem_o_seu_proprio_contador(redis: FakeRedis) -> None:
    """Pessoas diferentes, e as rotas da API e dos webhooks, têm contadores separados."""

    # Arrange
    counter = RedisFixedWindowCounter(redis, key_prefix="outro")
    for _ in range(LIMIT):
        await counter.hit("api:1.1.1.1", LIMIT, WINDOW_SECONDS)

    # Act
    same_person_other_policy = await counter.hit("webhooks:1.1.1.1", LIMIT, WINDOW_SECONDS)
    other_person = await counter.hit("api:2.2.2.2", LIMIT, WINDOW_SECONDS)

    # Assert
    assert same_person_other_policy.allowed
    assert other_person.allowed
    assert sorted(await redis.keys("outro:*")) == [
        b"outro:api:1.1.1.1",
        b"outro:api:2.2.2.2",
        b"outro:webhooks:1.1.1.1",
    ]


async def test_contador_com_o_redis_desligado_avisa_que_a_base_esta_indisponivel(
    redis: FakeRedis, redis_server: FakeServer
) -> None:
    """Quando o Redis está desligado, o contador avisa que a contagem está indisponível."""

    # Arrange
    redis_server.connected = False
    counter = RedisFixedWindowCounter(redis)

    # Act / Assert
    with pytest.raises(RateLimitBackendError, match="ConnectionError"):
        await counter.hit(IDENTITY, LIMIT, WINDOW_SECONDS)


@pytest.mark.parametrize(
    "error", [RedisConnectionError("x"), OSError("rede"), TimeoutError("lento")]
)
async def test_falhas_de_conexao_ou_de_tempo_com_o_redis_sao_tratadas_como_base_indisponivel(
    error: Exception,
) -> None:
    """Erro de rede, de conexão ou de tempo com o Redis é tratado como contagem indisponível."""

    # Arrange
    counter = RedisFixedWindowCounter(ScriptedRedis(error=error))  # type: ignore[arg-type]

    # Act / Assert
    with pytest.raises(RateLimitBackendError, match=type(error).__name__):
        await counter.hit(IDENTITY, LIMIT, WINDOW_SECONDS)


@pytest.mark.parametrize(("ttl", "expected"), [(-1, 1), (0, 1), (42, 42)])
async def test_tempo_de_espera_informado_nunca_e_menor_que_um_segundo(
    ttl: int, expected: int
) -> None:
    """O tempo de espera informado a quem passou do limite nunca é menor que um segundo."""

    # Arrange
    counter = RedisFixedWindowCounter(ScriptedRedis(result=(LIMIT + 1, False, ttl)))  # type: ignore[arg-type]

    # Act
    decision = await counter.hit(IDENTITY, LIMIT, WINDOW_SECONDS)

    # Assert
    assert decision == RateLimitDecision(allowed=False, retry_after_seconds=expected)


def test_cliente_do_redis_nasce_com_tempos_curtos_para_uma_queda_custar_pouco() -> None:
    """O cliente do Redis é criado com tempos de espera curtos, para uma queda custar pouco."""

    # Arrange / Act
    client = build_redis_client("redis://cache:6379/0")

    # Assert
    kwargs = client.connection_pool.connection_kwargs
    assert kwargs["socket_timeout"] == rate_limit.REDIS_SOCKET_TIMEOUT_SECONDS
    assert kwargs["socket_connect_timeout"] == rate_limit.REDIS_SOCKET_TIMEOUT_SECONDS


# --- Middleware (direct) ------------------------------------------------------------------------


async def test_pedido_sem_endereco_de_origem_e_contado_como_cliente_desconhecido() -> None:
    """Um pedido sem endereço de origem identificado é contado como de um cliente desconhecido."""

    # Arrange
    counter = MemoryCounter(RateLimitDecision(allowed=True))
    calls: list[str] = []
    middleware = RateLimitMiddleware(_recording_app(calls), counter, LIMIT, LIMIT)

    # Act
    await middleware(_http_scope(client=None), _no_receive, _ignore)

    # Assert
    assert counter.hits == [(f"api:{UNKNOWN_CLIENT}", LIMIT, WINDOW_SECONDS)]
    assert calls == ["http"]


async def test_eventos_que_nao_sao_pedidos_http_nao_sao_contados() -> None:
    """Eventos que não são pedidos comuns, como o início do serviço, não entram na contagem."""

    # Arrange
    counter = MemoryCounter(RateLimitDecision(allowed=False))
    calls: list[str] = []
    middleware = RateLimitMiddleware(_recording_app(calls), counter, LIMIT, LIMIT)

    # Act
    await middleware({"type": "lifespan"}, _no_receive, _ignore)

    # Assert
    assert counter.hits == []
    assert calls == ["lifespan"]


async def test_caminho_isento_passa_sem_ser_contado() -> None:
    """Um caminho isento de limite, como o de verificação de saúde, passa sem ser contado."""

    # Arrange
    counter = MemoryCounter(RateLimitDecision(allowed=False))
    calls: list[str] = []
    middleware = RateLimitMiddleware(
        _recording_app(calls), counter, LIMIT, LIMIT, exempt_paths=frozenset({"/livre"})
    )

    # Act
    await middleware(_http_scope("/livre"), _no_receive, _ignore)

    # Assert
    assert counter.hits == []
    assert calls == ["http"]


async def test_webhooks_e_rotas_da_api_usam_limites_diferentes() -> None:
    """Os avisos dos gateways de pagamento são contados com um limite próprio, separado do da API.
    Os avisos dos gateways de pagamento são contados com um limite próprio, separado do da API."""

    # Arrange
    counter = MemoryCounter(RateLimitDecision(allowed=True))
    middleware = RateLimitMiddleware(_recording_app([]), counter, 10, 99)

    # Act
    await middleware(_http_scope("/api/v1/consultas"), _no_receive, _ignore)
    await middleware(_http_scope(WEBHOOK_PATH), _no_receive, _ignore)

    # Assert
    assert counter.hits == [
        ("api:1.2.3.4", 10, WINDOW_SECONDS),
        ("webhooks:1.2.3.4", 99, WINDOW_SECONDS),
    ]


async def test_pedido_acima_do_limite_e_recusado_com_o_tempo_de_espera() -> None:
    """Quem passa do limite é recusado e fica sabendo quantos segundos precisa esperar."""

    # Arrange
    counter = MemoryCounter(RateLimitDecision(allowed=False, retry_after_seconds=12))
    calls: list[str] = []
    middleware = RateLimitMiddleware(_recording_app(calls), counter, LIMIT, LIMIT)

    # Act
    with pytest.raises(ApiError) as caught:
        await middleware(_http_scope(), _no_receive, _ignore)

    # Assert
    assert caught.value.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert caught.value.codigo == "LIMITE_EXCEDIDO"
    assert caught.value.headers == {"Retry-After": "12"}
    assert calls == []


async def test_aviso_de_limite_desligado_e_registrado_no_maximo_uma_vez_por_intervalo(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Com o contador fora do ar, o pedido passa e o aviso nos registros aparece uma vez por
    intervalo."""

    # Arrange
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(rate_limit, "time", SimpleNamespace(monotonic=lambda: clock.now))
    counter = MemoryCounter(RateLimitDecision(allowed=True), down=True)
    calls: list[str] = []
    middleware = RateLimitMiddleware(_recording_app(calls), counter, LIMIT, LIMIT)
    caplog.set_level(logging.WARNING, logger="api_gateway.rate_limit")

    # Act
    await middleware(_http_scope(), _no_receive, _ignore)
    clock.now += WARNING_INTERVAL_SECONDS - 1
    await middleware(_http_scope(), _no_receive, _ignore)
    within_interval = len(caplog.records)
    clock.now += 2
    await middleware(_http_scope(), _no_receive, _ignore)

    # Assert
    assert calls == ["http", "http", "http"]
    assert within_interval == 1
    assert len(caplog.records) == 2
    assert caplog.records[0].getMessage() == "rate_limit_unavailable_failing_open"


# --- TC-16: through the gateway -----------------------------------------------------------------


async def test_quem_passa_do_limite_por_ip_recebe_429_com_tempo_de_espera(
    make_app: AppFactory, settings: Settings, upstream: UpstreamStub
) -> None:
    """Quem passa do limite de pedidos por minuto recebe o aviso de excesso e o tempo de espera."""

    # Arrange
    upstream.respond("GET", GET_PATH, 202, json.dumps({"protocolo": PROTOCOL_ID}))
    app = make_app(_limited_settings(settings))

    # Act
    async with gateway_client(app) as client:
        responses = [await client.get(GET_PATH) for _ in range(LIMIT + 1)]

    # Assert
    assert [r.status_code for r in responses[:LIMIT]] == [HTTPStatus.ACCEPTED] * LIMIT
    blocked = responses[-1]
    assert_standard_error(blocked, HTTPStatus.TOO_MANY_REQUESTS, "LIMITE_EXCEDIDO")
    assert 1 <= int(blocked.headers["retry-after"]) <= WINDOW_SECONDS
    assert len(upstream.calls()) == LIMIT


async def test_resposta_429_pode_ser_lida_pelo_navegador_do_site(
    make_app: AppFactory, settings: Settings
) -> None:
    """O aviso de excesso de pedidos pode ser lido pelo site, inclusive o tempo de espera."""

    # Arrange
    app = make_app(_limited_settings(settings, api=1))

    # Act
    async with gateway_client(app) as client:
        headers = {"Origin": FRONTEND_ORIGIN}
        await client.get("/api/v1/pagamentos/gateway-cartao", headers=headers)
        blocked = await client.get("/api/v1/pagamentos/gateway-cartao", headers=headers)

    # Assert
    assert blocked.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert blocked.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    assert "Retry-After" in blocked.headers["access-control-expose-headers"]


async def test_cada_ip_tem_o_seu_proprio_limite(
    make_app: AppFactory, settings: Settings, upstream: UpstreamStub
) -> None:
    """Um IP que já passou do limite não impede que outro IP faça seus pedidos."""

    # Arrange
    upstream.respond("GET", "/api/v1/pagamentos/gateway-cartao", 200, "{}")
    app = make_app(_limited_settings(settings, api=1))

    # Act
    async with gateway_client(app) as first, gateway_client(app, client_ip=OTHER_IP) as second:
        await first.get("/api/v1/pagamentos/gateway-cartao")
        first_blocked = await first.get("/api/v1/pagamentos/gateway-cartao")
        second_allowed = await second.get("/api/v1/pagamentos/gateway-cartao")

    # Assert
    assert first_blocked.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert second_allowed.status_code == HTTPStatus.OK


async def test_cabecalho_x_forwarded_for_e_ignorado_na_contagem(
    make_app: AppFactory, settings: Settings, upstream: UpstreamStub, redis: FakeRedis
) -> None:
    """Quem finge ser outro IP pelo cabeçalho de encaminhamento continua sendo contado pelo IP
    real."""

    # Arrange
    upstream.respond("GET", "/api/v1/pagamentos/gateway-cartao", 200, "{}")
    app = make_app(_limited_settings(settings, api=2))

    # Act
    async with gateway_client(app) as client:
        responses = [
            await client.get("/api/v1/pagamentos/gateway-cartao", headers={"X-Forwarded-For": ip})
            for ip in ("10.0.0.1", "10.0.0.2", "10.0.0.3")
        ]

    # Assert
    assert [r.status_code for r in responses] == [200, 200, HTTPStatus.TOO_MANY_REQUESTS]
    assert [key.decode() for key in await redis.keys("ratelimit:*")] == [
        "ratelimit:api:203.0.113.10"
    ]


async def test_avisos_dos_gateways_de_pagamento_tem_limite_proprio(
    make_app: AppFactory, settings: Settings, upstream: UpstreamStub
) -> None:
    """Esgotar o limite da API não bloqueia os avisos dos gateways de pagamento, que têm limite
    próprio."""

    # Arrange
    upstream.respond("GET", "/api/v1/pagamentos/gateway-cartao", 200, "{}")
    upstream.respond("POST", WEBHOOK_PATH, 200, "ok")
    app = make_app(_limited_settings(settings, api=1, webhook=2))

    # Act
    async with gateway_client(app) as client:
        await client.get("/api/v1/pagamentos/gateway-cartao")
        api_blocked = await client.get("/api/v1/pagamentos/gateway-cartao")
        webhooks = [await client.post(WEBHOOK_PATH, content=b"x") for _ in range(3)]

    # Assert
    assert api_blocked.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert [r.status_code for r in webhooks] == [200, 200, HTTPStatus.TOO_MANY_REQUESTS]


async def test_verificacao_de_saude_e_pre_voo_do_navegador_nao_entram_na_contagem(
    make_app: AppFactory, settings: Settings
) -> None:
    """A verificação de saúde e a pergunta prévia do navegador nunca são limitadas."""

    # Arrange
    app = make_app(_limited_settings(settings, api=1))
    preflight_headers = {
        "Origin": FRONTEND_ORIGIN,
        "Access-Control-Request-Method": "POST",
    }

    # Act
    async with gateway_client(app) as client:
        health = [await client.get("/health") for _ in range(LIMIT)]
        preflight = [
            await client.options("/api/v1/consultas", headers=preflight_headers)
            for _ in range(LIMIT)
        ]

    # Assert
    assert {r.status_code for r in health} == {HTTPStatus.OK}
    assert {r.status_code for r in preflight} == {HTTPStatus.OK}


async def test_com_o_redis_fora_do_ar_o_pedido_passa(
    make_app: AppFactory,
    settings: Settings,
    upstream: UpstreamStub,
    redis_server: FakeServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Se o Redis estiver fora do ar, os pedidos continuam passando e o problema é registrado."""

    # Arrange
    upstream.respond("POST", "/api/v1/consultas", 200, CONSULTA_BODY)
    upstream.respond("GET", f"/api/v1/consultas/{PROTOCOL_ID}/pagamentos", 200, SIMULATION_BODY)
    redis_server.connected = False
    app = make_app(_limited_settings(settings, api=1))
    caplog.set_level(logging.WARNING, logger="api_gateway.rate_limit")

    # Act
    async with gateway_client(app) as client:
        responses = [
            await client.post(
                "/api/v1/consultas",
                json={"placa": "ABC1D23"},
            )
            for _ in range(LIMIT)
        ]

    # Assert
    assert {r.status_code for r in responses} == {HTTPStatus.OK}
    warnings = [r for r in caplog.records if r.name == "api_gateway.rate_limit"]
    assert [r.getMessage() for r in warnings] == ["rate_limit_unavailable_failing_open"]


async def test_pedido_invalido_acima_do_limite_recebe_429_antes_de_ser_validado(
    make_app: AppFactory, settings: Settings, upstream: UpstreamStub
) -> None:
    """Quem já passou do limite é barrado antes de o gateway ler o corpo do pedido."""

    # Arrange
    app = make_app(_limited_settings(settings, api=1))
    invalid: dict[str, Any] = {
        "content": b"isto nao e json",
        "headers": {"Content-Type": "text/plain"},
    }

    # Act
    async with gateway_client(app) as client:
        first = await client.post("/api/v1/consultas", **invalid)
        second = await client.post("/api/v1/consultas", **invalid)

    # Assert
    assert first.status_code == HTTPStatus.BAD_REQUEST
    assert second.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert upstream.calls() == []
