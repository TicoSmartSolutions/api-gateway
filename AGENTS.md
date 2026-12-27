# api-gateway

## Resumo

Porta única de entrada das APIs. Todo pedido do site e dos webhooks dos gateways de pagamento passa por aqui. O `api-gateway` cuida da segurança de entrada (rate limit e validação) e não tem regra de negócio.

Python (FastAPI). A visão global está no [AGENTS.md do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/AGENTS.md). Como rodar, variáveis e exemplos: [README.md](README.md).

## Estrutura

| Arquivo | Papel |
|---|---|
| `app/main.py` | `create_app`: monta a cadeia de middlewares, o router e, no `lifespan`, o cliente HTTP (`build_http_client`, que propaga o `traceparent`) e os serviços. |
| `app/settings.py` | Variáveis de ambiente validadas (`REDIS_URL`, `DEBTS_SEARCH_URL`, `PAYMENTS_URL`, `CHECKOUT_URL`, `FRONTEND_ORIGIN`, limites de rate limit). |
| `app/endpoints.py` | **Única lista das rotas públicas** (`PUBLIC_ENDPOINTS`): método, caminho, campos obrigatórios, `Idempotency-Key` e de onde sai o protocolo (`protocol_source`: caminho ou corpo). Lida pelos middlewares e pelo router. |
| `app/routes.py` | `APIRouter` com uma rota por `PUBLIC_ENDPOINTS` (sem prefixo aberto: `/internal/*` e o que não está na lista dão 404). Rotas de consulta usam o Aggregator; as demais, o Proxy. |
| `app/proxy.py` | Tabela `DESTINATIONS` (chave = `Endpoint.name` → API dona, caminho e timeout) e `ProxyService`. |
| `app/aggregator.py` | `ConsultaAggregator`: consulta + simulação. |
| `app/errors.py` | Formato padrão de erro, `ErrorCode` e handlers. |
| `app/middlewares/` | Trace → log de acesso (`request_received` e `request_completed`) → CORS → fronteira de erro → rate limit → validação → jornada (liga o protocolo validado aos logs). |

Rota nova = uma entrada em `PUBLIC_ENDPOINTS` e uma em `DESTINATIONS` (o gateway não sobe se as duas listas divergirem). Cabeçalhos repassados à API dona: `Content-Type`, `Accept`, `Idempotency-Key`, `X-Signature`, `X-Timestamp`, mais o `traceparent` do pedido atual. `Cookie`, `Authorization` e `X-Forwarded-For` nunca são repassados, nem a query string.

## Responsabilidades

Faz:

- **Rate limit** por IP, com o contador no Redis. Futuramente iremos colocar rate limit por usuário tb.
- **Validação básica** do pedido (formato, tamanho e campos obrigatórios), antes de chegar às APIs.
- Cria o **`trace_id`** (código que acompanha o pedido em todos os serviços, só para desenvolvedores) e o repassa no cabeçalho `traceparent` (padrão W3C). O `protocolo` é o identificador do usuário final; os dois são independentes e um leva ao outro (ver [Rastreio por jornada](#rastreio-por-jornada)). Também devolve o `trace_id` na resposta, para o app mostrar em caso de erro.
- **Roteia** os pedidos para a API dona.
- **Junta a consulta e a simulação** numa resposta só: pede os débitos à `debts-search-api` e as opções de pagamento à `payments-api`, e devolve `placa`, `debitos`, `resumo` e `pagamentos`, mais a extensão `protocolo`. Se a consulta ainda estiver em andamento, devolve só o protocolo, e a resposta completa vem quando o app acompanhar o protocolo.
- **Encaminha os webhooks** dos gateways simulados ao `payment-strategies`, que confere a assinatura.

Não faz:

- Autenticação: a primeira entrega não tem login. Conferir o token de login dos clientes e o SSO do time interno é melhoria futura (ver [Melhorias futuras](https://github.com/TicoSmartSolutions/mcp/blob/main/README.md#melhorias-futuras)).
- Regra de negócio, cálculo ou consulta a banco de dados (usa o Redis só para o contador do rate limit). Na junção, só monta a resposta, sem calcular nada.
- Conferência da assinatura dos webhooks (fica no Adapter de cada gateway, no `payment-strategies`).

## Comunicação

É o único serviço das APIs aberto para fora do Docker Compose. Load Balancer e Cloud Armor ficam para a produção (melhoria futura).

| Rota | Destino |
|---|---|
| `POST /api/v1/consultas` e `GET /api/v1/consultas/{protocolo}` | `debts-search-api` e, quando há resultado (200), `payments-api` para a simulação |
| `GET /api/v1/consultas/{protocolo}/pagamentos`, `GET /api/v1/pagamentos/gateway-cartao`, `POST /api/v1/pedidos`, `POST /api/v1/pedidos/{id}/pagamentos`, `GET /api/v1/pedidos/{id}` | `payments-api` |
| `POST /webhooks/{gateway}` | `payment-strategies` (deploy `checkout`), com o corpo bruto e os cabeçalhos `X-Signature` e `X-Timestamp` |
| `/internal/*` e qualquer outra rota | 404, nunca roteadas |

### Regras da junção (RF-1, RF-2)

- Consulta 200: devolve o corpo da `debts-search-api` mais `pagamentos`, que é o `{opcoes}` da `payments-api`. Nada é calculado nem inventado.
- Consulta 202 (em andamento) ou erro: repassado como veio, sem chamar a simulação. O 202 traz `protocolo` e `mensagem` (texto da `debts-search-api`), e o gateway não altera nenhum dos dois.
- Só a simulação falha (fora, lenta, 409, corpo inválido): 200 com `pagamentos: null`; o app tenta de novo pelo `GET`. O motivo vai para o log (`payment_simulation_unavailable`).
- **Dinheiro sem perda de precisão:** os corpos nunca viram `float`. Respostas 2xx passam byte a byte e `pagamentos` é acrescentado como texto JSON, então o número chega como a API dona escreveu.
- **Erros das APIs donas** passam com o mesmo status e corpo; o `trace_id` é sempre o do pedido atual. Corpo fora do padrão vira erro padrão (4xx mantém o status, 5xx vira 502). `Retry-After` é repassado.
- **API fora ou com circuito aberto:** 502 `SERVICO_INDISPONIVEL`. **Lenta:** 504 `SERVICO_LENTO`. Ambos com `trace_id` e, quando conhecido, `protocolo`. Resposta 2xx da consulta sem `protocolo`: 502 `RESPOSTA_INVALIDA`.

### Resiliência e timeouts (RNF-7)

Cada chamada passa por `with_logging` → `with_circuit_breaker` (um por API, 3 falhas seguidas abrem por 30 s; só falha de rede e timeout contam, resposta HTTP não) → `with_timeout`. **Sem retry**: `POST` nunca é repetido pelo gateway (o cliente repete com a mesma `Idempotency-Key`) e o orçamento de 20 s do navegador não comporta uma segunda tentativa de leitura.

| Chamada | Timeout |
|---|---|
| Consulta (`debts-search-api`, responde na hora) | 10 s |
| Simulação dentro da junção | 5 s (total da junção ≤ 15 s) |
| Leituras da `payments-api` | 10 s |
| `POST /pedidos` e `/pedidos/{id}/pagamentos` (a `payments-api` espera o `checkout` por ~15 s) | 18 s |
| Webhooks | 10 s |

O frontend aborta em 20 s, então todo timeout do gateway é menor que isso e maior que o de quem ele chama.

## Dados

| Banco | Uso |
|---|---|
| Redis | Contador do rate limit por IP, com prazo curto. |

## Padrões

| Problema | Padrão |
|---|---|
| Rate limit, validação, `trace_id` e protocolo aplicados em sequência antes de rotear | **Chain of Responsibility** (middlewares); o que cada rota lê (protocolo no caminho ou no corpo) é dado no catálogo, sem `if` por rota |
| Rotear cada pedido para a API dona | **Proxy** com tabela de rotas (`DESTINATIONS`): rotas como dados, sem classe por rota |
| Juntar consulta e simulação numa resposta só | **Aggregator** (`ConsultaAggregator`) |
| Timeout, circuit breaker e log em toda chamada às APIs | **Decorator** (biblioteca comum) |

## Rastreio por jornada

Um `trace_id` por jornada (consulta → pagamento → liquidação), usado só por desenvolvedores; o `protocolo` é o identificador do usuário final. Os dois são independentes e cada um leva ao outro: toda linha de log ligada a um protocolo traz `trace_id` e `protocol_id`. A regra de entrar na jornada fica na biblioteca comum (`join_journey`, `join_from_response`); o gateway só a chama.

- **Borda pública**: `TraceMiddleware(accept_incoming=False)` ignora `traceparent` e `X-Protocol-Id` do cliente (RNF-1). Cada pedido começa com um `trace_id` próprio, que vira o da jornada quando a API dona responde.
- **Protocolo antes da resposta**: o `JourneyMiddleware` (depois da validação) liga ao log o protocolo do caminho (`consulta.get`, `consulta.payment_options`) ou do corpo (`pedido.create`), conforme `protocol_source` do catálogo. Só entra protocolo já validado (UUID v4) e o `trace_id` não muda. Assim, com a API dona fora do ar, os logs ainda trazem o `protocol_id`. Protocolo inválido dá 400 antes, com o `trace_id` do próprio pedido.
- **Jornada depois da resposta**: `ProxyService` chama `join_from_response` em toda resposta da API dona (sucesso ou erro, também na junção, antes da simulação), lendo `X-Trace-Id` e `X-Protocol-Id` antes de `pick_headers` descartá-los. O cliente HTTP do gateway é criado com `propagate_protocol=True`, porque todos os destinos são APIs internas nossas. Acompanhamento, pedido, pagamento e webhook respondem com o `X-Trace-Id` da consulta original; a linha de chegada ficou com o código provisório, guardado em `request_trace_id` nas linhas seguintes. `X-Protocol-Id` nunca vai ao cliente.
- **Sem protocolo** (`gateway-cartao`, rota inexistente, barrado pelo rate limit ou pela validação): fica o `trace_id` do próprio pedido.

## Observabilidade

- `request_received` (método e rota como modelo, sem ids nem corpo) assim que o pedido chega, **antes** dos logs das APIs chamadas (o gateway só gravava ao terminar e aparecia depois delas). Também sai para pedidos barrados pelo rate limit ou pela validação, e `/health` só em `DEBUG`.
- Log de acesso (`request_completed`) com `trace_id`, rota (como modelo, sem ids), status e tempo de resposta; o `protocol_id` e o `request_trace_id` vêm do contexto do log, nenhum id é escrito à mão na rota. O corpo do pedido não vai para o log (dados pessoais e de cartão).
- Log de cada chamada às APIs donas (`operation=gateway.<endpoint>`, resultado, duração e tipo do erro, sem corpo nem mensagem).
- Métricas por rota (volume, taxa de erro, tempo de resposta e pedidos bloqueados pelo rate limit) ficam para depois (ver [Melhorias futuras](https://github.com/TicoSmartSolutions/mcp/blob/main/README.md#melhorias-futuras)).

## A validar

Nenhum ponto em aberto no momento.

## Relacionados

- [AGENTS.md do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/AGENTS.md): visão global, eventos e padrões comuns.
- [infrastructure](https://github.com/TicoSmartSolutions/infrastructure/blob/main/AGENTS.md): ambiente local.
