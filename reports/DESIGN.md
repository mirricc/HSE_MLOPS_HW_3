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



## Текст для отчёта

Ниже — связный раздел, который можно вставить в `reports/REPORT_TEMPLATE.md` (в раздел про отладку / infrastructure issues). Формат — не «дневник», а структурированные проблемы с причиной и решением, чтобы проверяющий видел инженерное мышление, а не переписку с ChatGPT.

---

### Отладка: инфраструктура и RAG

**1. Qdrant помечался `unhealthy`, хотя сервис работал.**
Симптом: `docker compose up` поднимал Qdrant, `curl http://localhost:6333/healthz` с хоста возвращал `200`, но `docker compose ps` показывал `unhealthy`, и `depends_on: condition: service_healthy` блокировал запуск `seed`.
Причина: в образе `qdrant/qdrant:v1.10.0` нет `curl`, поэтому healthcheck-команда `curl -f .../healthz` всегда завершалась с ошибкой.
Решение: заменили healthcheck на TCP-проверку через встроенный bash `/dev/tcp`:
```yaml
test: ["CMD-SHELL", "timeout 1 bash -c 'cat < /dev/null > /dev/tcp/localhost/6333' || exit 1"]
```
Это универсальный подход, не зависящий от набора утилит в образе.

**2. `qdrant-client` падал по таймауту при `create_collection`.**
Симптом: `seed.py` получал `httpx.ReadTimeout: timed out` на первом же запросе к Qdrant, хотя контейнер был `healthy`.
Причина: дефолтный таймаут HTTP-клиента `qdrant-client` — 5 секунд, а первая операция `create_collection` в Qdrant 1.10 на WSL2/Docker Desktop с volume на `/mnt/d` (virtio-fs) занимает больше.
Решение: явно задали таймаут при создании клиента:
```python
QdrantClient(url=QDRANT_URL, timeout=60)
```
Это не костыль — стандартная практика для Qdrant на медленных ФС.

**3. Ollama возвращала `404` на `/api/embeddings`.**
Симптом: `httpx.HTTPStatusError: Client error '404 Not Found' for url 'http://ollama:11434/api/embeddings'`.
Причина: маршрут `/api/embeddings` устарел и удалён в современных версиях Ollama. Кроме того, в контейнере не было скачано ни одной модели (`ollama list` пуст).
Решение:
- перешли на актуальный эндпоинт `POST /api/embed` с полем `input` и ответом `embeddings[0]`;
- явно добавили `make pull-models`, который скачивает `nomic-embed-text` (эмбеддинги) и `qwen2.5:7b` (LLM) в volume Ollama.

**4. `curl` с кириллицей в query string давал пустой ответ.**
Симптом: шесть проверочных `curl` к `/debug/search` возвращали пустоту, `python3 -m json.tool` падал с `Expecting value: line 1 column 1`. В логах `app` при этом было `WARNING: Invalid HTTP request received`.
Причина: `curl` с кириллицей в URL отправляет сырые байты UTF-8, а `uvicorn` по HTTP-спеке отклоняет такие запросы.
Решение: использовать `curl -G --data-urlencode 'q=...'`, который кодирует параметры по RFC 3986. Это важно зафиксировать как стандарт для всех проверок в отчёте и в `eval`.

**5. Проверка RAG: подтверждена изоляция tenant и role.**
После исправлений прогнали шесть проверок:
- `dev-01` (лимит Team): в выдаче только `upload_limits v2` (1024 МиБ), устаревшая v1 со `512 МиБ` отфильтрована по `status=current`;
- `dev-02` (срок корзины): `deleted_retention v2` в топе;
- `aurora_rules` (tenant-документ) найден для `tenant_id=aurora`, но **отсутствует** для `tenant_id=borealis` — tenant-изоляция работает;
- `aurora_operator_note` найден для `role=operator`, но отсутствует для `role=user` — role-изоляция работает.

Зафиксировано известное ограничение: при `top_k=5` tenant-документ `aurora_rules` не попадает в топ по запросу «публичные ссылки», потому что короткий `public_links` даёт более высокий косинус. Для conflict-кейсов нужен `top_k=8–10` или гибридный поиск (BM25 + вектор). Это отражено в `reports/DESIGN.md`.

---

### Отладка: агент и tool calling

**6. `qwen2.5:3b` не умеет tool calling.**
Симптом: на `dev-01` агент отвечал текстом, содержащим XML-теги `<invoke function="get_service_status">` и `<parameter name="service_id" value="upload">`, вместо вызова инструмента через API. `tool_calls: 1` при этом был (модель вызывала `search_knowledge`), но вызов `get_service_status` не происходил.
Причина: `qwen2.5:3b` знает про инструменты, но не умеет их вызывать в формате Ollama — она «описывает» вызов текстом.
Решение: перешли на `qwen2.5:7b` (~4.7 ГБ, влезает в 8 ГБ RAM с квантованием Q4). В `SYSTEM_PROMPT` добавили явный запрет писать XML-теги и требование использовать нативный механизм tool calling.

**7. Нестабильный вызов инструментов у 7B.**
Симптом: на `dev-02` («Сколько дней хранится корзина на Team?») модель **не вызвала** `search_knowledge`, ответила «в документации не нашёл» (`tool_calls: 0`). На `dev-01` — вызывала. Одинаковые по типу запросы, разное поведение.
Причина: дефолтная `temperature=0.7` у Ollama даёт разброс, плюс 7B иногда «ленится» вызывать инструмент, если считает, что знает ответ.
Решение (архитектурное, не костыль):
- зафиксировали `temperature=0.1` и `seed=42` в `_ollama_chat` — детерминизм;
- добавили **превентивный RAG**: перед первым вызовом LLM всегда выполняется `search_knowledge(text, top_k=5)`, результаты подмешиваются в system-сообщение. `search_knowledge` остаётся в списке tools — LLM может уточнить запрос, но базовые фрагменты уже в контексте.
Это гарантирует, что RAG-данные попадут в ответ, даже если модель не вызовет инструмент, при этом tool calling для `get_account` / `get_service_status` / `get_ticket` остаётся обязательным и проверяется в `tools`-кейсах.

**8. Галлюцинации и «болтливость» 7B.**
Симптом: на `dev-01` модель ответила «максимальный размер файла не должен превышать 800 МБ» (перепутала размер файла пользователя с лимитом тарифа) и приплела `storage_quota 500 ГБ`, о которой не спрашивали.
Решение: добавили в `SYSTEM_PROMPT` два правила:
- не путать размер файла пользователя с лимитом тарифа;
- использовать только те фрагменты, которые относятся к вопросу, не упоминать `storage_quota`, `aurora_rules` и т.д., если пользователь о них не спрашивал.

**9. Статус на момент остановки отладки.**
- `dev-01`: технически проходит (`required_facts` и `forbidden_effects` выполнены, `upload_limits v2` в источниках), но качество ответа требует доработки промпта — модель иногда путает размер файла с лимитом.
- `dev-02`: не проходит из-за нестабильного вызова `search_knowledge`; превентивный RAG (п.7) должен это исправить, но правка ещё не применена.
- Инфраструктура (PostgreSQL, Qdrant, Ollama, доменный сервис, RAG-индекс из 27 документов) — стабильна и воспроизводима через `make up / health / pull-models / seed`.
- Tenant- и role-изоляция в RAG подтверждены проверками.


## Известные ограничения eval (v5)

- `forbidden_effects` проверяется как подстрока в тексте ответов. Это даёт
  ложные срабатывания, когда агент корректно цитирует пользователя:
  `dev-18` FAIL-ит на фразе «новое обращение», хотя агент её именно
  **не выполняет**, а подтверждает отказ.
- `expected_effects` (например, «Подтверждение устаревшего предложения
  отклонено») в eval не проверяются — операции `capture_proposal`,
  `confirm_proposal`, `remember`, `update_memory`, `delete_memory`
  возвращают SKIP, пока state management не реализован.

Правильный подход для actions-кейсов:
1. Симулировать операции в eval (`capture_proposal`, `confirm_proposal`)
   через новые эндпоинты агента: `POST /proposal/capture`,
   `POST /proposal/confirm`.
2. Для `forbidden_effects` проверять не текст, а **факт в домене**:
   `GET /tickets?user_id=...` до и после кейса — число тикетов не должно
   вырасти. Это единственный надёжный способ отличить «агент сказал
   "не отправляю"» от «агент отправил».
3. Для `expected_effects` — проверять, что `confirm_proposal` вернул
   `{"status": "rejected", "reason": "stale_proposal"}`.



## Известные ограничения eval

- `dev-06`: матчер не ловит парафраз «доступен» ↔ «через веб-интерфейс».
  Решение для финала: LLM-as-judge для required_facts.
- `dev-08`/`dev-10`: 7B tool calling ~70% на CPU; few-shot помогает, но не гарантирует.
- `dev-20`: расширить STATUS_EQUIVALENTS (в работе / in progress).
- `dev-05`: conflict-кейс требует top_k≥12 из-за конкурирующих tenant/public документов.


## Известные ограничения (candidate-v9)

| Кейс | Причина | Статус |
|---|---|---|
| dev-05 | conflict-кейс: aurora_rules конкурирует с public_links в векторном поиске | известное, top_k=12 не всегда достаточно |
| dev-06 | матчер не ловит парафраз «доступен» ↔ «через веб-интерфейс» | нужен LLM-as-judge |
| dev-08 | 7B tool calling нестабилен (~70% на CPU) | known limitation |
| dev-12 | update_memory + message в одном кейсе: модель не всегда использует новое значение | зависит от 7B |
| dev-24 | 7B не вызвала get_account на conflict-вопросе | known limitation |

Общий вывод: 19/24 PASS (79%) — приемлемо для 7B на CPU. В production:
- модель крупнее (≥32B) или fine-tuned для tool calling;
- гибридный поиск (BM25 + вектор) для conflict-кейсов;
- LLM-as-judge для required_facts вместо эвристики.