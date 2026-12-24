"""Tests of ``app/main.py``: the application factory and its lifespan."""

from typing import Final

import app.main as main_module
import httpx
import pytest
from app.main import CLIENT_SAFETY_TIMEOUT_SECONDS, create_app
from app.proxy import ORDER_WRITE_TIMEOUT_SECONDS
from app.routes import GatewayServices
from app.settings import Settings, SettingsError
from fakeredis.aioredis import FakeRedis

from tests.support import UpstreamStub, gateway_client

RATE_LIMIT_ENV: Final = "RATE_LIMIT_PER_MINUTE"


class CountingRedis(FakeRedis):
    """Fake Redis that counts how many times it was closed."""

    closed_times = 0

    async def aclose(self, close_connection_pool: bool | None = None) -> None:
        """Counts the call, then closes as usual."""

        type(self).closed_times += 1
        await super().aclose(close_connection_pool)


class ClosableTransport(httpx.AsyncBaseTransport):
    """Transport that records whether the HTTP client closed it."""

    def __init__(self) -> None:
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Never used: the tests only open and close the application."""

        raise AssertionError("no request expected")

    async def aclose(self) -> None:
        """Records the closing."""

        self.closed = True


async def test_aplicacao_sobe_com_os_servicos_prontos_e_sem_documentacao_publica(
    settings: Settings, redis: FakeRedis, upstream: UpstreamStub
) -> None:
    """Ao subir, o gateway deixa os serviços prontos e não publica documentação automática."""

    # Arrange
    app = create_app(settings, redis_client=redis, http_transport=upstream.transport)

    # Act
    async with gateway_client(app) as client:
        docs = [await client.get(path) for path in ("/docs", "/redoc", "/openapi.json")]
        services = app.state.services

    # Assert
    assert isinstance(services, GatewayServices)
    assert app.state.settings is settings
    assert {r.status_code for r in docs} == {404}


async def test_ao_desligar_o_gateway_fecha_o_redis_e_a_conexao_com_as_apis(
    settings: Settings,
) -> None:
    """Ao desligar, o gateway fecha a conexão com o Redis e a conexão usada para chamar as APIs."""

    # Arrange
    CountingRedis.closed_times = 0
    transport = ClosableTransport()
    app = create_app(settings, redis_client=CountingRedis(), http_transport=transport)

    # Act
    async with gateway_client(app):
        closed_while_running = (CountingRedis.closed_times, transport.closed)

    # Assert
    assert closed_while_running == (0, False)
    assert CountingRedis.closed_times == 1
    assert transport.closed is True


async def test_sem_configuracoes_informadas_o_gateway_le_as_variaveis_de_ambiente(
    monkeypatch: pytest.MonkeyPatch, upstream: UpstreamStub
) -> None:
    """Sem configurações informadas, o gateway lê as variáveis de ambiente e cria o próprio Redis.
    Sem configurações informadas, o gateway lê as variáveis de ambiente e cria o próprio Redis."""

    # Arrange
    monkeypatch.setenv(RATE_LIMIT_ENV, "11")
    app = create_app(http_transport=upstream.transport)

    # Act
    async with gateway_client(app) as client:
        health = await client.get("/health")

    # Assert
    assert app.state.settings.rate_limit_per_minute == 11
    assert health.json() == {"status": "ok"}


def test_ambiente_invalido_impede_o_gateway_de_subir(monkeypatch: pytest.MonkeyPatch) -> None:
    """Se o ambiente estiver mal configurado, o gateway não sobe."""

    # Arrange
    monkeypatch.setenv(RATE_LIMIT_ENV, "zero")

    # Act / Assert
    with pytest.raises(SettingsError):
        create_app()


def test_tempo_de_seguranca_da_conexao_e_maior_que_a_maior_espera_das_chamadas() -> None:
    """O limite de segurança da conexão é maior que a maior espera permitida a uma chamada."""

    # Arrange / Act
    safety = CLIENT_SAFETY_TIMEOUT_SECONDS

    # Assert
    assert safety > ORDER_WRITE_TIMEOUT_SECONDS


def test_aplicacao_pronta_para_o_servidor_existe_no_modulo() -> None:
    """O módulo principal já traz a aplicação pronta para o servidor usar."""

    # Arrange / Act
    ready = main_module.app

    # Assert
    assert ready.title == "api-gateway"
