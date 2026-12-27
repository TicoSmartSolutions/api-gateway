"""Tests of ``app/endpoints.py``."""

import pytest
from app.endpoints import (
    PUBLIC_ENDPOINTS,
    BodyField,
    Endpoint,
    EndpointCatalog,
    ProtocolSource,
    ValueKind,
)

from tests.support import ORDER_ID, PROTOCOL_ID


@pytest.mark.parametrize(
    ("method", "path", "name"),
    [
        ("POST", "/api/v1/consultas", "consulta.create"),
        ("GET", f"/api/v1/consultas/{PROTOCOL_ID}", "consulta.get"),
        ("GET", f"/api/v1/consultas/{PROTOCOL_ID}/pagamentos", "consulta.payment_options"),
        ("GET", "/api/v1/pagamentos/gateway-cartao", "pagamento.card_gateway"),
        ("POST", "/api/v1/pedidos", "pedido.create"),
        ("POST", f"/api/v1/pedidos/{ORDER_ID}/pagamentos", "pedido.pay"),
        ("GET", f"/api/v1/pedidos/{ORDER_ID}", "pedido.get"),
        ("POST", "/webhooks/pix-bank", "webhook.receive"),
    ],
)
def test_cada_rota_publica_e_reconhecida_pelo_metodo_e_pelo_caminho(
    method: str, path: str, name: str
) -> None:
    """Cada rota que o gateway abre ao público é reconhecida pelo método e pelo endereço."""

    # Arrange
    catalog = EndpointCatalog()

    # Act
    match = catalog.match(method, path)

    # Assert
    assert match is not None
    assert match.endpoint.name == name


def test_os_identificadores_do_endereco_sao_devolvidos_junto_com_a_rota() -> None:
    """Ao reconhecer a rota de um pedido, o identificador digitado no endereço é devolvido."""

    # Arrange
    catalog = EndpointCatalog()

    # Act
    match = catalog.match("GET", f"/api/v1/pedidos/{ORDER_ID}")

    # Assert
    assert match is not None
    assert match.path_params == {"pedido_id": ORDER_ID}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/internal/v1/anything"),
        ("GET", "/api/v1/desconhecida"),
        ("DELETE", f"/api/v1/pedidos/{ORDER_ID}"),
        ("GET", "/api/v1/consultas"),
        ("GET", f"/api/v1/consultas/{PROTOCOL_ID}/extra/segmento"),
        ("GET", "/"),
    ],
)
def test_endereco_fora_da_lista_ou_com_metodo_errado_nao_e_reconhecido(
    method: str, path: str
) -> None:
    """Um endereço que não está na lista pública, ou usado com o método errado, não é reconhecido.
    Um endereço que não está na lista pública, ou usado com o método errado, não é reconhecido."""

    # Arrange
    catalog = EndpointCatalog()

    # Act
    match = catalog.match(method, path)

    # Assert
    assert match is None


def test_apenas_as_rotas_de_webhook_sao_identificadas_como_webhook() -> None:
    """Somente a rota que recebe avisos dos gateways de pagamento é identificada como webhook."""

    # Arrange
    webhook_names = {endpoint.name for endpoint in PUBLIC_ENDPOINTS if endpoint.is_webhook}

    # Act
    other_names = {endpoint.name for endpoint in PUBLIC_ENDPOINTS if not endpoint.is_webhook}

    # Assert
    assert webhook_names == {"webhook.receive"}
    assert "pedido.create" in other_names


def test_catalogo_diz_onde_cada_rota_traz_o_protocolo() -> None:
    """O catálogo declara onde o protocolo está: no endereço das consultas e no corpo do pedido.
    As demais rotas não o trazem e aprendem a jornada pela resposta da API dona."""

    # Arrange / Act
    sources = {endpoint.name: endpoint.protocol_source for endpoint in PUBLIC_ENDPOINTS}

    # Assert
    assert sources == {
        "consulta.create": None,
        "consulta.get": ProtocolSource.PATH,
        "consulta.payment_options": ProtocolSource.PATH,
        "pagamento.card_gateway": None,
        "pedido.create": ProtocolSource.BODY,
        "pedido.pay": None,
        "pedido.get": None,
        "webhook.receive": None,
    }


def test_catalogo_pode_ser_montado_com_uma_lista_propria_de_rotas() -> None:
    """O catálogo montado com uma lista própria reconhece só as rotas dessa lista."""

    # Arrange
    own = Endpoint(
        name="own.get",
        method="GET",
        template="/own/{gateway}",
        body=(BodyField("x", ValueKind.STRING),),
    )
    catalog = EndpointCatalog([own])

    # Act
    own_match = catalog.match("GET", "/own/abc")
    public_match = catalog.match("POST", "/api/v1/consultas")

    # Assert
    assert own_match is not None
    assert own_match.endpoint is own
    assert public_match is None


def test_rota_com_parametro_sem_tipo_declarado_impede_a_montagem_do_catalogo() -> None:
    """Uma rota que usa um identificador sem formato definido impede a montagem do catálogo."""

    # Arrange
    broken = Endpoint(name="broken", method="GET", template="/broken/{mystery}")

    # Act / Assert
    with pytest.raises(ValueError, match="mystery"):
        EndpointCatalog([broken])
