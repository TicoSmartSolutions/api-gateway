# api-gateway

Porta única de entrada das APIs de débitos veiculares. Recebe os pedidos do site e os webhooks dos gateways de pagamento, aplica rate limit e validação, cria o `trace_id` da jornada e encaminha cada pedido à API dona. Não tem regra de negócio nem banco de dados (o Redis guarda só o contador do rate limit). Detalhes de arquitetura: [AGENTS.md](AGENTS.md).

## Requisitos

- Python 3.13 ou superior.
- Redis (contador do rate limit; se cair, os pedidos passam e o gateway loga um aviso).
- Biblioteca comum em `../vehicle-debts-common` (sem registro de pacotes).

## Como rodar

```bash
python3 -m venv .venv
.venv/bin/pip install -e ../vehicle-debts-common -e '.[dev]'
.venv/bin/uvicorn app.main:app --port 8000 --no-access-log --no-proxy-headers
```

Docker (a biblioteca comum entra como contexto nomeado):

```bash
docker build --build-context common=../vehicle-debts-common -t api-gateway .
```

No Docker Compose, use `build.additional_contexts: {common: ../../vehicle-debts-common}`.

## Variáveis de ambiente

| Variável | Padrão | Uso |
|---|---|---|
| `REDIS_URL` | `redis://localhost:6379/0` | Contador do rate limit. |
| `DEBTS_SEARCH_URL` | `http://localhost:8001` | `debts-search-api`. |
| `PAYMENTS_URL` | `http://localhost:8002` | `payments-api`. |
| `CHECKOUT_URL` | `http://localhost:8004` | `payment-strategies` (deploy `checkout`), destino dos webhooks. |
| `FRONTEND_ORIGIN` | `http://localhost:5173` | Única origem aceita pelo CORS. |
| `RATE_LIMIT_PER_MINUTE` | `120` | Limite por IP nas rotas da API. |
| `WEBHOOK_RATE_LIMIT_PER_MINUTE` | `600` | Limite por IP em `/webhooks/*`. |

Valor inválido impede a subida do serviço.

## Rotas públicas

| Rota | Destino | Resposta |
|---|---|---|
| `POST /api/v1/consultas` | `debts-search-api` + `payments-api` | 200 `{protocolo, placa, debitos, resumo, pagamentos}`; 202 `{protocolo, mensagem}`; 400; 429; 502 |
| `GET /api/v1/consultas/{protocolo}` | `debts-search-api` + `payments-api` | igual; 404 |
| `GET /api/v1/consultas/{protocolo}/pagamentos` | `payments-api` | 200 `{opcoes}`; 404; 409 |
| `GET /api/v1/pagamentos/gateway-cartao` | `payments-api` | 200 `{gateway}` |
| `POST /api/v1/pedidos` | `payments-api` | 201 `Pedido`; 400; 409; 422 |
| `POST /api/v1/pedidos/{id}/pagamentos` | `payments-api` | 200 `Pedido`; 400; 409; 422 |
| `GET /api/v1/pedidos/{id}` | `payments-api` | 200 `Pedido`; 404 |
| `POST /webhooks/{gateway}` | `checkout` | 200; 401 |
| `GET /health` | — | 200 `{"status": "ok"}` |

Os dois `POST` de pedidos exigem o cabeçalho `Idempotency-Key` com um UUID; sem ele, o gateway responde 400 `CHAVE_IDEMPOTENCIA_INVALIDA`.

Qualquer outra rota, inclusive `/internal/*`, responde 404. Todo erro segue o formato padrão:

```json
{"erro": {"codigo": "SERVICO_LENTO", "mensagem": "..."}, "trace_id": "...", "protocolo": "..."}
```

`protocolo` só aparece quando existe. O `trace_id` também volta no cabeçalho `X-Trace-Id`.

### Rastreio por jornada

O `trace_id` (32 caracteres hexadecimais) é código de **depuração**; o `protocolo` é o identificador do **usuário final**. Os dois são independentes e um leva ao outro: toda linha de log ligada a um protocolo traz `trace_id` e `protocol_id`.

- Uma consulta nova começa uma jornada: o `trace_id` dela vale da consulta ao pagamento e à liquidação. Quem já tem um protocolo (acompanhamento, simulação, pedido, pagamento, webhook) chega com um `trace_id` provisório. Assim que a API dona responde, o gateway entra na jornada pelos cabeçalhos internos `X-Trace-Id` e `X-Protocol-Id`, e a resposta ao cliente traz o `X-Trace-Id` da jornada (as linhas seguintes do log guardam o código provisório em `request_trace_id`). `X-Protocol-Id` nunca vai ao cliente.
- O protocolo do caminho (`/consultas/{protocolo}`) e o do corpo do `POST /api/v1/pedidos` entram nos logs depois da validação, mesmo com a API dona fora do ar. Protocolo inválido continua dando 400, com o `trace_id` do próprio pedido.
- `traceparent` e `X-Protocol-Id` enviados pelo cliente são ignorados.
- Rotas sem protocolo (`gateway-cartao`, rotas inexistentes, pedidos barrados pelo rate limit ou pela validação) ficam com o `trace_id` do próprio pedido.

### Logs de entrada

Cada pedido gera `request_received` (método e rota modelo, sem ids nem corpo) assim que chega, antes dos logs das APIs, e `request_completed` ao terminar (status e duração). `/health` só aparece em `DEBUG`. Os pedidos barrados pelo rate limit ou pela validação também têm `request_received`.

### Junção da consulta e da simulação

Com a consulta pronta (200), o gateway pede as opções à `payments-api` e devolve tudo junto em `pagamentos`. Se só a simulação falhar, a resposta é 200 com `pagamentos: null`, e o app tenta de novo por `GET /api/v1/consultas/{protocolo}`. Em andamento, a resposta é 202 com `protocolo` e `mensagem`, repassados sem mudança. Os valores em dinheiro passam exatamente como as APIs donas escreveram (sem conversão para `float`).

### Erros de upstream e timeouts

| Situação | Resposta |
|---|---|
| API fora do ar ou circuito aberto | 502 `SERVICO_INDISPONIVEL` |
| API lenta (estourou o timeout) | 504 `SERVICO_LENTO` |
| 2xx da consulta sem `protocolo` | 502 `RESPOSTA_INVALIDA` |
| Erro da API dona (400, 404, 409, 422, 429...) | Mesmo status e corpo, com o `trace_id` do pedido |

Timeouts: consultas e leituras 10 s, pedidos (`POST`) 18 s, simulação dentro da junção 5 s, webhooks 10 s; o navegador aborta em 20 s. Não há retry: `POST` nunca é repetido pelo gateway.

## Webhooks

`POST /webhooks/{gateway}` repassa ao `checkout` o corpo **bruto** (os mesmos bytes, para o HMAC) e os cabeçalhos `X-Signature` e `X-Timestamp`. A assinatura é conferida no `payment-strategies`, não aqui.

## Exemplo

```bash
curl -i -X POST http://localhost:8000/api/v1/consultas \
  -H 'Content-Type: application/json' \
  -d '{"placa": "ABC1234"}'
```

## Validação do código

```bash
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/python -c "import app.main"
```

## Testes

Os testes não usam rede nem Docker: as APIs internas são simuladas com `httpx.MockTransport` e o Redis com `fakeredis`. Instale a biblioteca comum (`pip install ../vehicle-debts-common`) e o extra de desenvolvimento (`pip install -e ".[dev]"`).

```bash
.venv/bin/pytest --cov=app --cov-branch --cov-report=term-missing
```

## Dependências travadas

`requirements.lock` fixa, com hashes, as dependências de terceiros do serviço e da `vehicle-debts-common` (mais o `setuptools`, usado no build). O Dockerfile instala com `pip install --require-hashes`. Depois de mudar o `pyproject.toml` ou as dependências da biblioteca comum, regenere com o [uv](https://docs.astral.sh/uv/):

```bash
printf 'vehicle-debts-common @ file://%s/../vehicle-debts-common\nsetuptools>=68\n' "$PWD" \
  | uv pip compile - pyproject.toml --generate-hashes --universal --python-version 3.13 \
    --no-emit-package vehicle-debts-common --custom-compile-command "see README.md" -o requirements.lock
```
