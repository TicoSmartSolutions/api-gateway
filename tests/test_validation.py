"""Tests of ``app/middlewares/validation.py`` (TC-13, TC-14)."""

import json
from collections.abc import AsyncIterator
from http import HTTPStatus
from typing import Any, Final

import httpx
import pytest
from app.endpoints import EndpointCatalog
from app.errors import ApiError
from app.middlewares.validation import MAX_BODY_BYTES, ValidationMiddleware
from starlette.types import Message, Receive, Scope, Send

from tests.support import (
    IDEMPOTENCY_KEY,
    ORDER_ID,
    PLATE,
    PROTOCOL_ID,
    UpstreamStub,
    assert_standard_error,
    json_headers,
    order_body,
    order_headers,
)

BAD_REQUEST: Final = HTTPStatus.BAD_REQUEST
CONSULTA_PATH: Final = "/api/v1/consultas"
ORDERS_PATH: Final = "/api/v1/pedidos"
PAY_PATH: Final = f"/api/v1/pedidos/{ORDER_ID}/pagamentos"
WEBHOOK_PATH: Final = "/webhooks/pix-bank"
ACCEPTED_BODY: Final = json.dumps({"protocolo": PROTOCOL_ID})
SECRET: Final = "dado-sigiloso-do-cliente"
BREAKER_THRESHOLD: Final = 3


@pytest.fixture(autouse=True)
def scripted_upstreams(upstream: UpstreamStub) -> None:
    """Every valid request reaches an upstream that accepts it."""

    upstream.respond("POST", CONSULTA_PATH, 202, ACCEPTED_BODY)
    upstream.respond("GET", f"{CONSULTA_PATH}/{PROTOCOL_ID}", 202, ACCEPTED_BODY)
    upstream.respond("POST", ORDERS_PATH, 201, "{}")
    upstream.respond("POST", PAY_PATH, 201, "{}")
    upstream.respond("POST", WEBHOOK_PATH, 200, "ok")


async def _post_consulta(client: httpx.AsyncClient, body: bytes, **headers: str) -> httpx.Response:
    return await client.post(CONSULTA_PATH, content=body, headers=json_headers(headers))


def _consulta(plate: Any = PLATE) -> bytes:
    return json.dumps({"placa": plate}).encode()


# --- Valid requests -----------------------------------------------------------------------------


@pytest.mark.parametrize("plate", ["ABC1D23", "abc-1234", "ABC1234"])
async def test_placa_valida_em_qualquer_formato_aceito_chega_a_api_dona(
    client: httpx.AsyncClient, upstream: UpstreamStub, plate: str
) -> None:
    """Uma placa digitada em letras minúsculas, com hífen ou no padrão Mercosul é aceita."""

    # Arrange
    body = _consulta(plate)

    # Act
    response = await _post_consulta(client, body)

    # Assert
    assert response.status_code == HTTPStatus.ACCEPTED
    assert upstream.calls(CONSULTA_PATH)[0].content == body


@pytest.mark.parametrize(
    "content_type",
    ["application/json", "Application/JSON; charset=utf-8", " application/json ;x=1"],
)
async def test_tipo_de_conteudo_json_com_variacoes_comuns_e_aceito(
    client: httpx.AsyncClient, content_type: str
) -> None:
    """O tipo de conteúdo JSON é aceito com letras maiúsculas ou com informação extra."""

    # Arrange
    headers = {"Content-Type": content_type}

    # Act
    response = await client.post(CONSULTA_PATH, content=_consulta(), headers=headers)

    # Assert
    assert response.status_code == HTTPStatus.ACCEPTED


async def test_corpo_chega_a_api_dona_exatamente_como_foi_enviado(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """O corpo do pedido segue para a API dona sem nenhuma alteração, nem nos espaços."""

    # Arrange
    body = b'{\n  "placa" :  "ABC1D23"  \n}'

    # Act
    await _post_consulta(client, body)

    # Assert
    assert upstream.calls(CONSULTA_PATH)[0].content == body


async def test_pedido_com_todos_os_campos_e_a_chave_de_idempotencia_e_aceito(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Um pedido completo, com a chave de idempotência, é aceito e segue para a API de pagamentos.
    Um pedido completo, com a chave de idempotência, é aceito e segue para a API de pagamentos."""

    # Arrange
    body = json.dumps(order_body())

    # Act
    response = await client.post(ORDERS_PATH, content=body, headers=order_headers())

    # Assert
    assert response.status_code == HTTPStatus.CREATED
    assert upstream.calls(ORDERS_PATH)[0].headers["idempotency-key"] == IDEMPOTENCY_KEY


async def test_corpo_exatamente_no_limite_de_tamanho_e_aceito(
    client: httpx.AsyncClient,
) -> None:
    """Um corpo com exatamente o tamanho máximo permitido ainda é aceito."""

    # Arrange
    base = json.dumps({"placa": PLATE, "x": ""})
    body = json.dumps({"placa": PLATE, "x": "a" * (MAX_BODY_BYTES - len(base))}).encode()
    assert len(body) == MAX_BODY_BYTES

    # Act
    response = await _post_consulta(client, body)

    # Assert
    assert response.status_code == HTTPStatus.ACCEPTED


async def test_cabecalho_com_tabulacao_e_texto_imprimivel_e_aceito(
    client: httpx.AsyncClient,
) -> None:
    """Um cabeçalho com texto comum e tabulação é aceito, pois pode ser enviado sem problemas."""

    # Arrange
    headers = json_headers({"Accept": "text/plain;\tq=0.5"})

    # Act
    response = await client.post(CONSULTA_PATH, content=_consulta(), headers=headers)

    # Assert
    assert response.status_code == HTTPStatus.ACCEPTED


# --- TC-13: invalid body, size, types, Idempotency-Key ------------------------------------------


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({}, "CAMPO_OBRIGATORIO"),
        ({"placa": ""}, "CAMPO_OBRIGATORIO"),
        ({"placa": None}, "CAMPO_OBRIGATORIO"),
        ({"placa": "123"}, "PLACA_INVALIDA"),
        ({"placa": 1234567}, "PLACA_INVALIDA"),
        ({"placa": ["ABC1D23"]}, "PLACA_INVALIDA"),
    ],
)
async def test_consulta_sem_placa_ou_com_placa_invalida_e_recusada(
    client: httpx.AsyncClient, upstream: UpstreamStub, body: dict[str, Any], code: str
) -> None:
    """Uma consulta sem placa, ou com uma placa inválida, é recusada antes de chegar à API de
    consulta."""

    # Arrange
    content = json.dumps(body).encode()

    # Act
    response = await _post_consulta(client, content)

    # Assert
    assert_standard_error(response, BAD_REQUEST, code)
    assert upstream.calls() == []


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"isto nao e json", "JSON_INVALIDO"),
        (b"", "JSON_INVALIDO"),
        (b'{"placa": ', "JSON_INVALIDO"),
        (b"[1, 2]", "JSON_INVALIDO"),
        (b'"texto"', "JSON_INVALIDO"),
        (b"\xff\xfe", "JSON_INVALIDO"),
        (b"[" * 10_000, "JSON_INVALIDO"),
    ],
)
async def test_corpo_que_nao_e_um_objeto_json_e_recusado(
    client: httpx.AsyncClient, upstream: UpstreamStub, body: bytes, code: str
) -> None:
    """Um corpo que não seja um objeto JSON bem formado é recusado."""

    # Arrange / Act
    response = await _post_consulta(client, body)

    # Assert
    assert_standard_error(response, BAD_REQUEST, code)
    assert upstream.calls() == []


@pytest.mark.parametrize("headers", [{"Content-Type": "text/plain"}, {}])
async def test_corpo_sem_tipo_de_conteudo_json_e_recusado(
    client: httpx.AsyncClient, upstream: UpstreamStub, headers: dict[str, str]
) -> None:
    """Um pedido que não declara que o corpo é JSON é recusado."""

    # Arrange / Act
    response = await client.post(CONSULTA_PATH, content=_consulta(), headers=headers)

    # Assert
    assert_standard_error(response, BAD_REQUEST, "CONTENT_TYPE_INVALIDO")
    assert upstream.calls() == []


async def test_corpo_maior_que_16_kb_e_recusado_pelo_tamanho_declarado(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Um corpo maior que 16 KB, anunciado pelo tamanho no cabeçalho, é recusado."""

    # Arrange
    body = _consulta() + b" " * MAX_BODY_BYTES

    # Act
    response = await _post_consulta(client, body)

    # Assert
    error = assert_standard_error(response, BAD_REQUEST, "CORPO_MUITO_GRANDE")
    assert "16 KB" in error["erro"]["mensagem"]
    assert upstream.calls() == []


async def test_corpo_maior_que_16_kb_enviado_em_partes_tambem_e_recusado(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Um corpo maior que 16 KB enviado em partes, sem tamanho anunciado, também é recusado."""

    # Arrange
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(5):
            yield b" " * (MAX_BODY_BYTES // 4)

    # Act
    response = await client.post(CONSULTA_PATH, content=chunks(), headers=json_headers())

    # Assert
    assert_standard_error(response, BAD_REQUEST, "CORPO_MUITO_GRANDE")
    assert upstream.calls() == []


@pytest.mark.parametrize("length", [b"abc", b"-1", b"1.5", "١٢".encode()])
async def test_tamanho_de_corpo_invalido_no_cabecalho_e_recusado(
    client: httpx.AsyncClient, upstream: UpstreamStub, length: bytes
) -> None:
    """Um tamanho de corpo escrito de forma inválida no cabeçalho é recusado."""

    # Arrange
    headers = [(b"content-type", b"application/json"), (b"content-length", length)]

    # Act
    response = await client.post(CONSULTA_PATH, content=_consulta(), headers=headers)

    # Assert
    assert_standard_error(response, BAD_REQUEST, "ENTRADA_INVALIDA")
    assert upstream.calls() == []


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"opcao": "PIX", "pagamento": {"forma": "PIX"}}, "CAMPO_OBRIGATORIO"),
        ({**order_body(), "protocolo": "nao-e-uuid"}, "ID_INVALIDO"),
        ({**order_body(), "protocolo": 123}, "ID_INVALIDO"),
        ({"protocolo": PROTOCOL_ID, "pagamento": {"forma": "PIX"}}, "CAMPO_OBRIGATORIO"),
        ({**order_body(), "opcao": 5}, "ENTRADA_INVALIDA"),
        ({"protocolo": PROTOCOL_ID, "opcao": "PIX"}, "CAMPO_OBRIGATORIO"),
        ({**order_body(), "pagamento": "PIX"}, "ENTRADA_INVALIDA"),
        ({**order_body(), "pagamento": {}}, "CAMPO_OBRIGATORIO"),
        ({**order_body(), "pagamento": {"forma": 1}}, "ENTRADA_INVALIDA"),
    ],
)
async def test_pedido_com_campo_faltando_ou_de_tipo_errado_e_recusado(
    client: httpx.AsyncClient, upstream: UpstreamStub, body: dict[str, Any], code: str
) -> None:
    """Um pedido com campo faltando ou de tipo errado é recusado antes de chegar aos pagamentos."""

    # Arrange
    content = json.dumps(body)

    # Act
    response = await client.post(ORDERS_PATH, content=content, headers=order_headers())

    # Assert
    assert_standard_error(response, BAD_REQUEST, code)
    assert upstream.calls() == []


@pytest.mark.parametrize(
    ("body", "code"),
    [({}, "CAMPO_OBRIGATORIO"), ({"forma": 10}, "ENTRADA_INVALIDA")],
)
async def test_pagamento_de_pedido_sem_forma_ou_com_forma_de_tipo_errado_e_recusado(
    client: httpx.AsyncClient, upstream: UpstreamStub, body: dict[str, Any], code: str
) -> None:
    """Um pagamento sem a forma de pagamento, ou com ela no formato errado, é recusado."""

    # Arrange
    content = json.dumps(body)

    # Act
    response = await client.post(PAY_PATH, content=content, headers=order_headers())

    # Assert
    assert_standard_error(response, BAD_REQUEST, code)
    assert upstream.calls() == []


@pytest.mark.parametrize(
    "key", [None, "", "nao-e-uuid", "3f2504e0-4f89-11d3-9a0c-0305e82c3301", f"{IDEMPOTENCY_KEY}x"]
)
@pytest.mark.parametrize(
    ("path", "body"), [(ORDERS_PATH, order_body()), (PAY_PATH, {"forma": "PIX"})]
)
async def test_pedido_sem_chave_de_idempotencia_valida_e_recusado(
    client: httpx.AsyncClient,
    upstream: UpstreamStub,
    path: str,
    body: dict[str, Any],
    key: str | None,
) -> None:
    """Um pedido sem a chave de repetição segura, ou com uma chave que não é um UUID, é recusado."""

    # Arrange
    headers = json_headers({"Idempotency-Key": key} if key is not None else None)

    # Act
    response = await client.post(path, content=json.dumps(body), headers=headers)

    # Assert
    assert_standard_error(response, BAD_REQUEST, "CHAVE_IDEMPOTENCIA_INVALIDA")
    assert upstream.calls() == []


@pytest.mark.parametrize(
    "path",
    [
        f"{CONSULTA_PATH}/nao-e-uuid",
        f"{CONSULTA_PATH}/{PROTOCOL_ID}0",
        f"{CONSULTA_PATH}/{PROTOCOL_ID}/pagamentos".replace(PROTOCOL_ID, "123"),
        "/api/v1/pedidos/abc",
        "/webhooks/Gateway_Ruim",
        "/webhooks/" + "a" * 33,
        "/webhooks/-comeca-com-hifen",
    ],
)
async def test_identificador_com_formato_invalido_no_endereco_e_recusado(
    client: httpx.AsyncClient, upstream: UpstreamStub, path: str
) -> None:
    """Um identificador malformado no endereço, como um protocolo que não é UUID, é recusado."""

    # Arrange
    method = "POST" if path.startswith("/webhooks") else "GET"

    # Act
    response = await client.request(method, path)

    # Assert
    assert_standard_error(response, BAD_REQUEST, "ID_INVALIDO")
    assert upstream.calls() == []


async def test_mensagem_de_recusa_nunca_repete_o_que_o_cliente_enviou(
    client: httpx.AsyncClient,
) -> None:
    """A mensagem de recusa nunca repete os dados que o cliente enviou."""

    # Arrange
    body = json.dumps({"placa": SECRET})

    # Act
    response = await client.post(CONSULTA_PATH, content=body, headers=json_headers())

    # Assert
    assert response.status_code == BAD_REQUEST
    assert SECRET not in response.text


# --- TC-14: headers that cannot be sent, breaker stays closed -----------------------------------


@pytest.mark.parametrize(
    "header",
    [
        b"accept",
        b"content-type",
        b"idempotency-key",
        b"x-signature",
        b"x-timestamp",
    ],
)
@pytest.mark.parametrize("value", [b"caf\xe9", b"a\x00b", b"a\x7fb", b"a\x01b", "açaí".encode()])
async def test_cabecalho_repassado_com_caractere_invalido_e_recusado_sem_chamar_a_api(
    client: httpx.AsyncClient, upstream: UpstreamStub, header: bytes, value: bytes
) -> None:
    """Um cabeçalho com caractere que não pode ser enviado à API dona é recusado antes de qualquer
    chamada."""

    # Arrange
    headers = [(b"content-type", b"application/json"), (header, value)]

    # Act
    response = await client.post(CONSULTA_PATH, content=_consulta(), headers=headers)

    # Assert
    error = assert_standard_error(response, BAD_REQUEST, "ENTRADA_INVALIDA")
    assert header.decode() in error["erro"]["mensagem"]
    assert upstream.calls() == []


async def test_cabecalho_repetido_com_um_valor_invalido_tambem_e_recusado(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Se um cabeçalho aparece duas vezes e um dos valores é inválido, o pedido é recusado."""

    # Arrange
    headers = [
        (b"content-type", b"application/json"),
        (b"accept", b"application/json"),
        (b"accept", b"caf\xe9"),
    ]

    # Act
    response = await client.post(CONSULTA_PATH, content=_consulta(), headers=headers)

    # Assert
    assert_standard_error(response, BAD_REQUEST, "ENTRADA_INVALIDA")
    assert upstream.calls() == []


async def test_cabecalho_invalido_nao_abre_o_circuito_e_o_proximo_pedido_correto_passa(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Vários pedidos com cabeçalho inválido não derrubam o serviço: o pedido correto seguinte
    passa."""

    # Arrange
    bad = [(b"content-type", b"application/json"), (b"accept", b"caf\xe9")]
    good = [(b"content-type", b"application/json"), (b"accept", b"application/json")]

    # Act
    rejected = [
        await client.post(CONSULTA_PATH, content=_consulta(), headers=bad)
        for _ in range(BREAKER_THRESHOLD + 2)
    ]
    accepted = await client.post(CONSULTA_PATH, content=_consulta(), headers=good)

    # Assert
    assert {r.status_code for r in rejected} == {BAD_REQUEST}
    assert accepted.status_code == HTTPStatus.ACCEPTED
    assert len(upstream.calls()) == 1


async def test_cabecalho_nao_repassado_com_caractere_especial_nao_e_verificado(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Um cabeçalho que o gateway nem repassa, como o cookie, pode ter qualquer caractere."""

    # Arrange
    headers = [(b"content-type", b"application/json"), (b"cookie", b"nome=caf\xe9")]

    # Act
    response = await client.post(CONSULTA_PATH, content=_consulta(), headers=headers)

    # Assert
    assert response.status_code == HTTPStatus.ACCEPTED
    assert "cookie" not in upstream.calls(CONSULTA_PATH)[0].headers


# --- Webhooks and unknown routes ----------------------------------------------------------------


async def test_webhook_com_corpo_que_nao_e_json_passa_sem_ser_inspecionado(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """O aviso de um gateway de pagamento, mesmo que não seja JSON, segue sem ser inspecionado."""

    # Arrange
    raw = b"evento=pago&valor=10.00\x00\xff"

    # Act
    response = await client.post(WEBHOOK_PATH, content=raw)

    # Assert
    assert response.status_code == HTTPStatus.OK
    assert upstream.calls(WEBHOOK_PATH)[0].content == raw


async def test_rota_desconhecida_nao_e_validada_e_responde_nao_encontrado(
    client: httpx.AsyncClient, upstream: UpstreamStub
) -> None:
    """Um endereço que não existe responde como não encontrado, sem passar pela validação."""

    # Arrange
    headers = {"Content-Type": "text/plain"}

    # Act
    response = await client.post("/api/v1/inexistente", content=b"???", headers=headers)

    # Assert
    assert_standard_error(response, HTTPStatus.NOT_FOUND, "NAO_ENCONTRADO")
    assert upstream.calls() == []


# --- Middleware (direct) ------------------------------------------------------------------------


async def test_eventos_que_nao_sao_pedidos_http_passam_direto_pela_validacao() -> None:
    """Eventos que não são pedidos comuns, como o início do serviço, passam direto pela validação.
    Eventos que não são pedidos comuns, como o início do serviço, passam direto pela validação."""

    # Arrange
    seen: list[str] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    async def receive() -> Message:
        raise AssertionError("must not read")

    async def send(message: Message) -> None:
        raise AssertionError("must not write")

    # Act
    await ValidationMiddleware(inner)({"type": "lifespan"}, receive, send)

    # Assert
    assert seen == ["lifespan"]


async def test_cliente_que_desconecta_antes_de_enviar_o_corpo_nao_chega_a_aplicacao() -> None:
    """Se o cliente desiste antes de terminar de enviar o corpo, o pedido é descartado em silêncio.
    Se o cliente desiste antes de terminar de enviar o corpo, o pedido é descartado em silêncio."""

    # Arrange
    called: list[bool] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        called.append(True)

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        raise AssertionError("must not answer")

    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": CONSULTA_PATH,
        "headers": [(b"content-type", b"application/json")],
    }

    # Act
    await ValidationMiddleware(inner)(scope, receive, send)

    # Assert
    assert called == []


async def test_corpo_guardado_e_entregue_uma_vez_e_depois_os_eventos_originais_continuam() -> None:
    """A aplicação recebe o corpo já lido uma vez e, depois, os eventos originais da conexão."""

    # Arrange
    events = iter(
        [
            {"type": "http.request", "body": b'{"placa": "ABC1D23"}', "more_body": False},
            {"type": "http.disconnect"},
        ]
    )
    received: list[Message] = []

    async def receive() -> Message:
        return next(events)

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        received.append(await receive())
        received.append(await receive())

    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": CONSULTA_PATH,
        "headers": [(b"content-type", b"application/json")],
    }

    # Act
    await ValidationMiddleware(inner)(scope, receive, _ignore_send)

    # Assert
    assert received[0] == {
        "type": "http.request",
        "body": b'{"placa": "ABC1D23"}',
        "more_body": False,
    }
    assert received[1] == {"type": "http.disconnect"}


async def _ignore_send(message: Message) -> None:
    return None


async def test_limite_de_tamanho_do_corpo_pode_ser_configurado() -> None:
    """O tamanho máximo aceito para o corpo pode ser ajustado ao criar a validação."""

    # Arrange
    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        raise AssertionError("must be rejected")

    async def receive() -> Message:
        return {"type": "http.request", "body": b"0123456789", "more_body": False}

    scope: Scope = {"type": "http", "method": "POST", "path": "/x", "headers": []}
    middleware = ValidationMiddleware(inner, catalog=EndpointCatalog([]), max_body_bytes=5)

    # Act / Assert
    with pytest.raises(ApiError, match="CORPO_MUITO_GRANDE"):
        await middleware(scope, receive, _ignore_send)
