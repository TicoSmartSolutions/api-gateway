# api-gateway

## Resumo

Porta única de entrada das APIs. Todo pedido do site e dos webhooks dos gateways de pagamento passa por aqui. O `api-gateway` cuida da segurança de entrada (rate limit e validação) e não tem regra de negócio.

Arquitetura **planejada**: o repositório ainda está vazio. A visão global está no [AGENTS.md do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/AGENTS.md).

## Responsabilidades

Faz:

- **Rate limit** por IP, com o contador no Redis. Futuramente iremos colocar rate limit por usuário tb.
- **Validação básica** do pedido (formato, tamanho e campos obrigatórios), antes de chegar às APIs.
- Cria o **`trace_id`** (código que acompanha o pedido em todos os serviços) e o repassa no cabeçalho `traceparent` (padrão W3C). Também devolve o `trace_id` na resposta, para o app mostrar em caso de erro.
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
| Consulta de débitos e status do protocolo | `debts-search-api` e, quando há resultado, `payments-api` para a simulação |
| Simulação, gateway do cartão, pedido, pagamento e status do pedido | `payments-api` |
| Webhooks dos gateways | `payment-strategies` (deploy `checkout`) |

## Dados

| Banco | Uso |
|---|---|
| Redis | Contador do rate limit por IP, com prazo curto. |

## Padrões

| Problema | Padrão |
|---|---|
| Rate limit, validação e `trace_id` aplicados em sequência antes de rotear | **Chain of Responsibility** (middlewares) |
| Rotear cada pedido para a API dona | **Proxy** |
| Juntar consulta e simulação numa resposta só | **Aggregator** |

## Observabilidade

- Log de acesso com `trace_id`, rota, status e tempo de resposta. O corpo do pedido não vai para o log (dados pessoais e de cartão).
- Métricas por rota (volume, taxa de erro, tempo de resposta e pedidos bloqueados pelo rate limit) ficam para depois (ver [Melhorias futuras](https://github.com/TicoSmartSolutions/mcp/blob/main/README.md#melhorias-futuras)).

## A validar

Nenhum ponto em aberto no momento.

## Relacionados

- [AGENTS.md do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/AGENTS.md): visão global, eventos e padrões comuns.
- [infrastructure](https://github.com/TicoSmartSolutions/infrastructure/blob/main/AGENTS.md): ambiente local.
