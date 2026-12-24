"""Tests of ``app/settings.py``."""

from typing import Final

import pytest
from app.settings import (
    DEFAULT_CHECKOUT_URL,
    DEFAULT_DEBTS_SEARCH_URL,
    DEFAULT_FRONTEND_ORIGIN,
    DEFAULT_PAYMENTS_URL,
    DEFAULT_RATE_LIMIT_PER_MINUTE,
    DEFAULT_REDIS_URL,
    DEFAULT_WEBHOOK_RATE_LIMIT_PER_MINUTE,
    Settings,
    SettingsError,
)

CUSTOM_LIMIT: Final = 7


def test_sem_nenhuma_configuracao_o_gateway_usa_os_enderecos_e_limites_padrao() -> None:
    """Sem nenhuma configuração informada, o gateway usa os endereços e os limites padrão."""

    # Arrange
    environ: dict[str, str] = {}

    # Act
    settings = Settings.from_environ(environ)

    # Assert
    assert settings.redis_url == DEFAULT_REDIS_URL
    assert settings.debts_search_url == DEFAULT_DEBTS_SEARCH_URL
    assert settings.payments_url == DEFAULT_PAYMENTS_URL
    assert settings.checkout_url == DEFAULT_CHECKOUT_URL
    assert settings.frontend_origin == DEFAULT_FRONTEND_ORIGIN
    assert settings.rate_limit_per_minute == DEFAULT_RATE_LIMIT_PER_MINUTE
    assert settings.webhook_rate_limit_per_minute == DEFAULT_WEBHOOK_RATE_LIMIT_PER_MINUTE


def test_valores_informados_substituem_os_padroes_sem_espacos_nem_barra_final() -> None:
    """Os endereços e limites informados substituem os padrões, ignorando espaços e a barra final.
    Os endereços e limites informados substituem os padrões, ignorando espaços e a barra final."""

    # Arrange
    environ = {
        "REDIS_URL": " rediss://cache:6380/1 ",
        "DEBTS_SEARCH_URL": "https://debts.internal/",
        "PAYMENTS_URL": "http://payments:8002/",
        "CHECKOUT_URL": "http://checkout:8004",
        "FRONTEND_ORIGIN": "https://app.example.com/",
        "RATE_LIMIT_PER_MINUTE": str(CUSTOM_LIMIT),
        "WEBHOOK_RATE_LIMIT_PER_MINUTE": "9",
    }

    # Act
    settings = Settings.from_environ(environ)

    # Assert
    assert settings.redis_url == "rediss://cache:6380/1"
    assert settings.debts_search_url == "https://debts.internal"
    assert settings.payments_url == "http://payments:8002"
    assert settings.checkout_url == "http://checkout:8004"
    assert settings.frontend_origin == "https://app.example.com"
    assert settings.rate_limit_per_minute == CUSTOM_LIMIT
    assert settings.webhook_rate_limit_per_minute == 9


def test_variavel_em_branco_e_tratada_como_nao_informada() -> None:
    """Uma configuração deixada em branco é tratada como se não tivesse sido informada."""

    # Arrange
    environ = {"PAYMENTS_URL": "   ", "RATE_LIMIT_PER_MINUTE": ""}

    # Act
    settings = Settings.from_environ(environ)

    # Assert
    assert settings.payments_url == DEFAULT_PAYMENTS_URL
    assert settings.rate_limit_per_minute == DEFAULT_RATE_LIMIT_PER_MINUTE


def test_sem_informar_o_ambiente_as_variaveis_do_processo_sao_lidas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quando nenhum ambiente é informado, o gateway lê as variáveis do próprio processo."""

    # Arrange
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", str(CUSTOM_LIMIT))

    # Act
    settings = Settings.from_environ()

    # Assert
    assert settings.rate_limit_per_minute == CUSTOM_LIMIT


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("REDIS_URL", "http://cache:6379"),
        ("REDIS_URL", "cache:6379"),
        ("DEBTS_SEARCH_URL", "redis://debts"),
        ("PAYMENTS_URL", "ftp://payments"),
        ("CHECKOUT_URL", "checkout"),
    ],
)
def test_endereco_com_protocolo_nao_aceito_impede_o_gateway_de_subir(name: str, value: str) -> None:
    """Um endereço com protocolo que o gateway não aceita impede o serviço de subir."""

    # Arrange
    environ = {name: value}

    # Act / Assert
    with pytest.raises(SettingsError, match=name):
        Settings.from_environ(environ)


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "http://",
        "app.example.com",
        "ftp://app.example.com",
        "https://app.example.com/path",
        "https://app.example.com?x=1",
        "https://app.example.com#top",
    ],
)
def test_origem_do_site_invalida_ou_com_curinga_impede_o_gateway_de_subir(origin: str) -> None:
    """A origem do site que não seja um endereço simples, como um curinga, impede o serviço de
    subir."""

    # Arrange
    environ = {"FRONTEND_ORIGIN": origin}

    # Act / Assert
    with pytest.raises(SettingsError, match="FRONTEND_ORIGIN"):
        Settings.from_environ(environ)


def test_limite_que_nao_e_numero_impede_o_gateway_de_subir() -> None:
    """Um limite de pedidos que não seja um número impede o serviço de subir."""

    # Arrange
    environ = {"RATE_LIMIT_PER_MINUTE": "muitos"}

    # Act / Assert
    with pytest.raises(SettingsError, match="must be an integer"):
        Settings.from_environ(environ)


@pytest.mark.parametrize("value", ["0", "-5"])
def test_limite_zero_ou_negativo_impede_o_gateway_de_subir(value: str) -> None:
    """Um limite de pedidos igual a zero ou negativo impede o serviço de subir."""

    # Arrange
    environ = {"WEBHOOK_RATE_LIMIT_PER_MINUTE": value}

    # Act / Assert
    with pytest.raises(SettingsError, match="greater than zero"):
        Settings.from_environ(environ)
