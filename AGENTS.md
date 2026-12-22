# api-gateway

## Resumo

Porta única de entrada das APIs. Todo pedido do app, do site, do backoffice e dos webhooks dos gateways de pagamento passa por aqui. O `api-gateway` cuida de toda a segurança de entrada e não tem regra de negócio.

Arquitetura **planejada**: o repositório ainda está vazio. A visão global está no [AGENTS.md do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/AGENTS.md).

## Responsabilidades

Faz:

- **Autenticação** do cliente nas rotas do app e do site, e do time interno nas rotas do backoffice (SSO).
- **Rate limit** por usuário e por IP, com o contador no Redis. O Cloud Armor também barra excesso de pedidos por IP antes de chegar aqui.
- **Validação básica** do pedido (formato, tamanho e campos obrigatórios), antes de chegar às APIs.
- Cria o **`trace_id`** (código que acompanha o pedido em todos os serviços) e o repassa no cabeçalho `traceparent`.
- **Roteia** os pedidos para a API dona.
- **Junta a consulta e a simulação** numa resposta só: pede os débitos à `debts-search-api` e as opções de pagamento à `payments-api`, e devolve `placa`, `debitos`, `resumo` e `pagamentos`, mais as extensões `protocolo` e `regras_selecao`. Se a consulta ainda estiver em andamento, devolve só o protocolo, e a resposta completa vem quando o app acompanhar o protocolo.
- **Encaminha os webhooks** dos gateways ao `payment-strategies`, que confere a assinatura.

Não faz:

- Regra de negócio, cálculo ou consulta a banco de dados (usa o Redis só para o contador do rate limit). Na junção, só monta a resposta, sem calcular nada.
- Conferência da assinatura dos webhooks (fica no Adapter de cada gateway, no `payment-strategies`).

## Comunicação

Fica atrás do Load Balancer com Cloud Armor, que bloqueia ataques antes de chegar aqui. É o único serviço exposto à internet.

| Rota | Destino |
|---|---|
| Consulta de débitos e status do protocolo | `debts-search-api` e, quando há resultado, `payments-api` para a simulação |
| Simulação, pedido e pagamento | `payments-api` |
| Outros serviços do veículo (ex.: CRLV) | `vehicle-service-api` |
| Painel interno (só SSO) | `backoffice-api` |
| Webhooks dos gateways | `payment-strategies` (deploy `checkout`) |

## Dados

| Banco | Uso |
|---|---|
| Redis | Contador do rate limit por usuário e por IP, com prazo curto. |

## Padrões

| Problema | Padrão |
|---|---|
| Autenticação, rate limit, validação e trace aplicados em sequência antes de rotear | **Chain of Responsibility** (middlewares) |
| Rotear cada pedido para a API dona | **Proxy** |
| Juntar consulta e simulação numa resposta só | **Aggregator** |

## Observabilidade

- Log de acesso com `trace_id`, rota, status e tempo de resposta. O corpo do pedido não vai para o log (dados pessoais e de cartão).
- Métricas por rota: volume, taxa de erro, tempo de resposta e pedidos bloqueados pelo rate limit.

## A validar

- **Login no Firebase:** para as regras de segurança do Firestore saberem quem é o usuário, o `frontend-web` precisa entrar no Firebase Authentication. Proposta: o `api-gateway` devolve um token personalizado (custom token) do Firebase no login. Mesmo ponto do [AGENTS.md do frontend-web](https://github.com/TicoSmartSolutions/frontend-web/blob/main/AGENTS.md#a-validar).

## Relacionados

- [AGENTS.md do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/AGENTS.md): visão global, eventos e padrões comuns.
- [infrastructure](https://github.com/TicoSmartSolutions/infrastructure/blob/main/AGENTS.md): Load Balancer e Cloud Armor.
