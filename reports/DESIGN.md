# DESIGN — NimbusDesk Support Agent

## 1. Данные и контракты
- knowledge.jsonl: document_id, version, status (current|obsolete), scope (public|tenant|operator), tenant_id, title, text, source_kind.
- service_state.json: identities, accounts, service_statuses, tickets.
- cases_dev/eval: 24 + 24 кейса, operations: message, remember, update_memory, delete_memory, confirm_proposal, repeat_confirmation, capture_proposal, restart_application.
- required_tools в dev: get_account (4), get_service_status (1), get_ticket (2).

## 2. Векторное хранилище (Qdrant)
- Коллекция `knowledge`, размерность 768 (nomic-embed-text).
- Payload: document_id, version, status, scope, tenant_id, title, source_kind.
- Фильтры поиска: status=current; scope=public OR (scope=tenant AND tenant_id=user.tenant_id).
- Документы obsolete не выдаются как актуальный источник.

## 3. Доменный HTTP-сервис
- GET /identities/{user_id}
- GET /accounts/{tenant_id} (только свой tenant или operator)
- GET /service_status?service_id=&region=
- GET /tickets/{ticket_id} (только свой или operator)
- POST /tickets (Idempotency-Key обязателен)
- POST /reset

## 4. Порядок реализации
1. Доменный сервис + compose + make up/health (готово).
2. RAG: индексация knowledge → Qdrant, поиск с фильтрами.
3. Агент: message → выбор инструмента → ответ; 6 rag-кейсов, затем tools-кейсы.
4. Память: remember / update / delete.
5. Actions: create_ticket + confirm_proposal + repeat_confirmation + capture_proposal.
6. Access / injection / conflict / unknown.
7. Стриминг, идемпотентность, бюджет, трассировка, eval, нагрузка, отчёт.

## 5. Решения и открытые вопросы
- LLM: qwen2.5:3b через Ollama (лёгкий, есть tool calling).
- Embeddings: nomic-embed-text (768 dims).
- Пока доменный сервис in-memory; PostgreSQL — со следующего шага (сессии, память, тикеты).

## Известные ограничения RAG
- top_k=5 недостаточно для conflict-кейсов (aurora_rules не попадает в топ при запросе «публичные ссылки»).
  Решение: top_k=8–10 в агенте + при необходимости гибридный поиск (BM25 + вектор).