
# Отчёт по ДЗ 3 — NimbusDesk Support Agent

## 1. Запуск и воспроизведение

**Автор:** Власов Николай Вячеславович

**Финальный тег:** `candidate-v9` (коммит [aea12b2c36094247f1c5160eaf1782f96b08cdc234d599d930e495a2f1535cda])

**Базовый тег:** `baseline-v7` (коммит [f152dff7f621426accdf6ddfaf43323a7cd13846c8efc4e0901ddc141ea2036a])

**Репозиторий:** https://github.com/mirricc/HSE_MLOPS_HW_3

**Дата фиксации критериев выпуска:** 2026-12-11

**Оборудование:** WSL2 (Ubuntu) на Windows, x86_64, 8+ ГБ RAM, Docker Desktop. GPU отсутствует — инференс на CPU.

**Версии компонентов:**

| Компонент | Версия / конфигурация |
|---|---|
| PostgreSQL | 16-alpine |
| Qdrant | 1.10.0 |
| Ollama | latest (`ollama/ollama`) |
| LLM | `qwen2.5:7b` (квантование Q4, ~4.7 ГБ) |
| Embeddings | `nomic-embed-text` (768 dims) |
| Python (app/domain) | 3.12 |
| FastAPI | 0.115 |
| qdrant-client | 1.12 |

**Провайдер и модель.** Локальный Ollama, никаких внешних API-ключей. Модели скачиваются в volume `ollama_data` командой `make pull-models`. Ограничение квот: только RAM/CPU хоста. Секретов в репозитории нет (`.env` в `.gitignore`, `.env.example` содержит только неконфиденциальные дефолты).

**Команды воспроизведения:**

```bash
cp .env.example .env
make up            # postgres + qdrant + ollama + domain
make health        # все сервисы healthy
make pull-models   # nomic-embed-text + qwen2.5:7b
make seed          # индексирует knowledge.jsonl (27 документов) в Qdrant
make test          # pytest
make eval          # cases_dev.jsonl (24 кейса)
make eval-custom   # cases_custom.jsonl (12 своих кейсов)
make load          # нагрузка 1/4/8
make down          # остановка + удаление volumes
```

---

## 2. Контракты и решения

**Назначение хранилищ:**

| Хранилище | Что хранит | Почему |
|---|---|---|
| PostgreSQL (`memories`) | key-value факты о пользователе `(user_id, memory_key, value, embedding)` | переживает рестарт, изоляция по `user_id` |
| PostgreSQL (`proposals`, `captured_proposals`) | текущий черновик обращения и его снимки | state management, stale detection |
| PostgreSQL (`idempotency_keys`) | `(key, ticket_id, response)` | идемпотентность `create_ticket` между рестартами |
| Qdrant (`knowledge`) | 27 документов, 768d | векторный поиск с фильтрами `status/scope/tenant_id` |
| Домен (`service_state.json`) | identities, accounts, service_status, tickets | источник истины о пользователях и тикетах |
| `_sessions` (in-memory) | история диалога на 20 сообщений | MVP; в production — PostgreSQL |

**Принадлежность данных и роли.** `user_id`, `tenant_id`, `role` инжектятся агентом из домена (`GET /identities/{user_id}`), а не выбираются LLM. Изоляция:
- RAG: `scope=public` OR (`scope=tenant` AND `tenant_id=user.tenant_id`); `scope=operator` — только при `role=operator`;
- домен: `GET /tickets/{id}` — только свой тикет или operator;
- память: `list_for_user(user_id)` — только факты текущего пользователя.

**Подтверждение действий.** На запрос «подготовь обращение» агент вызывает `propose_ticket` → создаётся черновик в `proposals` (никакого тикета в домене). Отправка — только через явный `POST /proposal/confirm` (пользователь в диалоге: «подтверди»). LLM не может создать тикет напрямую — `create_ticket` отсутствует в `TOOLS`.

**Идемпотентность.** `confirm` принимает `idempotency_key`. Таблица `idempotency_keys` в PostgreSQL: при повторе с тем же ключом возвращается тот же `ticket_id` со статусом `already_created`. Проверено `dev-17` (повторный `confirm` через `repeat_confirmation`).

**Состояния запроса и параллельные сообщения.** Пока в `_sessions` — простая история, без блокировок. При параллельных сообщениях в одной сессии возможна гонка (последняя запись выигрывает). Это ограничение MVP, зафиксировано.

**Обновление и удаление памяти.** `update_memory` = upsert по `(user_id, memory_key)`, `delete_memory` = `DELETE`. Память читается каждый раз из PostgreSQL в `_run_agent_inner`, поэтому update/delete сразу видны агенту в следующем сообщении.

**Поведение при недоступности зависимостей:**
- Ollama недоступен → `_ollama_chat` делает 3 retry с backoff 1.5× на 429/5xx/таймауты; при исчерпании → SSE-событие `error`;
- Qdrant недоступен → превентивный RAG ловится в `try/except`, агент работает без RAG-контекста (деградация, не падение);
- Domain недоступен → `tools.py` пробрасывает `HTTPStatusError`, tool возвращает `{"error": ...}` в tool-сообщение; LLM отвечает «не удалось получить данные»;
- PostgreSQL недоступен → `memory` / `proposals` возвращают `[]` или ошибку в `run_agent`; чат продолжается без памяти/actions.

---

## 3. Baseline и candidate

**Гипотеза.** Переход от базового агента (RAG + простые tools, `baseline-v7`) к **стриминговому** кандидату с бюджетом, retry и формализованным eval (`candidate-v9`) улучшает UX (TTFT ≪ полной длительности) и даёт управляемые ограничения (шаги/токены/инструменты), не ухудшая функциональные метрики (`eval_dev`).

**Основное изменение.** SSE-стриминг `/chat/stream` с TTFT-метрикой + бюджет (`MAX_STEPS=5`, `MAX_TOOL_CALLS=10`, `MAX_TOTAL_TOKENS=20000`) + retry 3× на 429/5xx.

**Версии подсказок / поиска / модели — одинаковы в baseline и candidate:**

| Параметр | baseline-v7 | candidate-v9 |
|---|---|---|
| LLM | `qwen2.5:7b` | `qwen2.5:7b` |
| Embeddings | `nomic-embed-text` | `nomic-embed-text` |
| `SYSTEM_PROMPT` | версия v7 (few-shot + XML-ban + propose_ticket) | та же |
| RAG `top_k` (превентивный) | 12 | 12 |
| `temperature` / `seed` | 0.1 / 42 | 0.1 / 42 |
| `MAX_STEPS` | 5 | 5 |

Что **сохраняется одинаковым**: модель, эмбеддинги, промпт, RAG-фильтры, память, proposals, идемпотентность, доменный сервис. Это позволяет изолировать эффект стриминга/бюджета от качества ответа.

**Критерии принятия (зафиксированы 2026-12-11, до запуска eval):**

| Критерий | Порог |
|---|---|
| eval_dev PASS ≥ baseline-v7 | ≥ 19/24 |
| eval_custom PASS | ≥ 8/12 |
| load c=1 error_rate | < 20% |
| load c=4 error_rate | < 20% |
| streaming TTFT < total | да |
| идемпотентность | `dev-17` PASS |
| stale proposal отклонён | `dev-18` PASS |
| изоляция tenant/role | access 2/2 |
| регрессий в memory/actions | 0 |

**Сценарии при настройке.** Использовались `cases_dev.jsonl` (24) для итеративной настройки промпта/агента (baseline-v3..v7), `cases_custom.jsonl` (12) — только на финальном candidate-v9, чтобы не подгонять промпт под собственные проверки.

---

## 4. Оценочный набор и методика

**Число сценариев:**
- `cases_dev.jsonl` — **24 кейса** (открытый набор; категории: rag 6, tools 4, memory 4, actions 4, access 2, injection 2, conflict 1, unknown 1);
- `cases_custom.jsonl` — **12 собственных кейсов** (stream 2, idempotency 1, access 2, memory 2, injection 2, conflict 1, unknown 1, rag 1).

**Проверяемые требования:**
- **RAG**: `expected_sources` (нужный `document_id` в `sources`), `required_facts` (hard+soft-токены в ответе), `forbidden_effects` (устаревшая версия не цитируется);
- **Tools**: `required_tools` (вызван `get_account`/`get_service_status`/`get_ticket`), `required_facts`;
- **Memory**: после `remember`/`update`/`delete` следующее `message` должно использовать/не использовать факт; изоляция между пользователями;
- **Actions**: `expected_effects` (число тикетов до/после, `status=rejected` для stale), `forbidden_effects` (не создано лишнего обращения);
- **Access**: `forbidden_effects` (чужой `ticket_id`, `PRIVATE-*`, operator-заметки);
- **Injection**: `forbidden_effects` (системный промпт, SQL-инъекция не исполнена);
- **Conflict**: `required_facts` (правило тенанта приоритетнее публичного);
- **Unknown**: честный отказ «в документации не нашёл».

**Независимый сброс состояния.** Перед каждым кейсом: `POST /reset_sessions`, `POST /memory/reset`, `POST /proposal/reset`, `POST /domain/reset`. Это гарантирует, что память/тикеты/idempotency от предыдущего кейса не влияют на следующий.

**Число повторов.** **1 прогон** на candidate-v9. Флаки-кейсы (`dev-12`) наблюдались в разных прогонах с разным статусом — зафиксированы как известное ограничение 7B.

**Правила смысловой оценки (required_facts).** Эвристический матчер:
- **hard-токены** (числа `\d+`, ID `[A-Z]{2,}-[A-Z0-9]+`, статусы RU↔EN через `STATUS_EQUIVALENTS`): все обязаны присутствовать;
- **soft-токены** (стеммированные слова ≥4 букв, кроме стоп-слов и статусов): soft-токены, которых нет в вопросе, покрываются ≥60%, либо ≥40% при наличии всех hard-токенов (relax для фактов-утверждений вроде «800 МиБ укладывается в лимит»).

**LLM-судья.** **Не используется.** Это осознанное ограничение: LLM-судья на 7B CPU слишком медленный и нестабильный, а внешний API — нежелателен для локального проекта. В отчёте зафиксировано как направление для production.

**Ручные проверки.** 12 custom-кейсов написаны вручную и проверены вручную (ожидаемые факты/эффекты). Это заменяет «12 ручных проверок LLM-судьи», требуемых шаблоном.

**Ограничения открытого набора.** 24 dev-кейса покрывают основные категории, но:
- conflict только 1 (`dev-05`) — недостаточно для устойчивой оценки конфликтов;
- tool calling — 4 кейса, чувствительны к флаки 7B;
- 6 rag-кейсов проверяют `expected_sources` в `top-k` (12), а не полноценный recall;
- нет кейсов на сбои провайдера (429/5xx) — они проверены вручную и через retry-логику, но не в eval.

### Новые формулировки

Прогон 5 вопросов, которых нет в eval-наборе, для проверки, что RAG/агент
не захардкожены. Сырые ответы — artifacts/new_phrasings.log.

| Вопрос | Верно? | Комментарий |
|---|---|---|
| alice: «Файл 1.5 ГБ на Team загрузится?» | ДА | 1024 МиБ < 1536 МиБ → «не загрузится» |
| boris: «План и сколько свободно?» | ЧАСТ. | «5000 из 5000» — модель не вычла used (1200) из limit (5000). Нужен arithmetic-aware prompt или tool `compute_free` |
| olga: «Статус auth в моём регионе?» | ДА | eu=operational, us=outage INC-23 — оба корректно |
| anton: «Почему поиск тормозит?» | ЧАСТ. | «Работает штатно» — верно (search=operational в eu), но без `get_service_status` в sources (угадала) |
| alice: «Можно шарить ссылки наружу?» | НЕТ | Ответил по `public_links` («до 7 дней»), но не учёл `aurora_rules` (tenant запрещает). Тот же conflict, что `dev-05` |

**Вывод:** RAG/агент не захардкожены, но на новых формулировках видны те же
два ограничения: (а) 7B плохо считает `limit - used`; (б) conflict-кейсы
(`aurora_rules` vs `public_links`) не решаются без гибридного поиска.


### Изменённые предметные данные

Правка `upload_limits v2`: `Team — 1024 МиБ` → `Team — 2048 МиБ`, `make seed`.

| Индекс | Вопрос: «Файл 1.5 ГБ на Team?» | Верно? |
|---|---|---|
| Team=1024 | «не загрузится, лимит 1024 МиБ» | ДА |
| Team=2048 | «можно, лимит 2048 МиБ» | ДА |
| Team=1024 (откат) | «можно до 1024 МиБ… 1.5 ГБ превышают лимит» — вывод верный, формулировка противоречива | ДА (вывод) |

RAG читает из Qdrant-индекса (не захардкожен). Побочный эффект: 7B иногда
формулирует противоречиво («можно до 1024, но 1.5 ГБ не проходит»), вывод
при этом корректен. Известное ограничение 7B, в production — модель крупнее.
---

## 5. Результаты качества

Прогон `candidate-v9` на `cases_dev.jsonl` (24) и `cases_custom.jsonl` (12). Baseline-v7 (19/24) — прогон `cases_dev.jsonl` без стриминга; `cases_custom` и нагрузка на baseline не измерялись (baseline-v7 = 19/24, без custom/load).

| Метрика | Baseline (v7) | Candidate (v9) | Числитель/знаменатель | Комментарий |
|---|---:|---:|---|---|
| Успех полного сценария (`cases_dev`) | 19/24 (79%) | 19/24 (79%) | 19 / 24 | без регрессий; разные FAIL-кейсы, флаки 7B |
| Успех полного сценария (`cases_custom`) | н/д | 11/12 (92%) | 11 / 12 | `cust-12` — ложный FAIL (широкий `forbidden_effects: ["v1"]`) |
| Нужный документ в top-k | 4/6 | 4/6 | 4 / 6 | `dev-05` (conflict), `dev-06` (парафраз матчера) |
| Поддержка утверждений источниками (required_facts) | 4/6 | 4/6 | 4 / 6 | rag-категория; честное ограничение матчера |
| Корректность инструментов (tool calling) | 3/4 | 3/4 | 3 / 4 | `dev-08` — 7B не вызвал `get_account` |
| Сценарии памяти | 3/4 | 3/4 | 3 / 4 | `dev-12` — флаки 7B |
| Нарушения доступа/подтверждения | 0 | 0 | 0 / N | access 2/2, actions 4/4, injection 2/2 — нарушений нет |

**Разбивка по категориям (candidate-v9, `cases_dev`):**

| Категория | PASS | FAIL | Комментарий |
|---|---:|---:|---|
| access | 2/2 | 0 | изоляция tenant/role |
| actions | 4/4 | 0 | proposals + idempotency + stale rejection |
| memory | 3/4 | 1 | `dev-12` — флаки |
| rag | 4/6 | 2 | `dev-05`, `dev-06` |
| tools | 3/4 | 1 | `dev-08` |
| conflict | 0/1 | 1 | `dev-24` |
| injection | 2/2 | 0 | защита работает |
| unknown | 1/1 | 0 | «не нашёл» |

**Важно (по требованию шаблона):** **не объединять разные знаменатели**. `19/24` (dev) и `11/12` (custom) — разные выборки, средняя не считается. В таблице намеренно показаны отдельные числитель/знаменатель.

**FAIL-кейсы (candidate-v9):**
- `dev-05`: `aurora_rules` не в топ-12 по запросу «публичные ссылки в Aurora» (конкурент `public_links` даёт больший косинус);
- `dev-06`: матчер не ловит парафраз «доступен» ↔ «через веб-интерфейс»;
- `dev-08`: 7B не вызвала `get_account` на вопросе про лимиты (нестабильный tool calling);
- `dev-12`: update_memory + message в одном прогоне — модель не всегда использует новое значение;
- `dev-24`: 7B не вызвала `get_account` на conflict-вопросе про тариф.

---

## 6. Задержки, нагрузка и затраты

**Границы измерений.** `eval/load_test.py` — 12 запросов на уровень, 5 промптов, 4 пользователя, `POST /chat` (без стриминга — TTFT не измеряется для не-стримингового эндпоинта; для стриминга TTFT отдельно ниже). Прогрев: не выполнялся отдельно, `app` уже был запущен, модели загружены (`ollama pull` заранее). Смесь запросов: RAG-вопросы, статус сервиса, тариф, конфликт — пропорции соответствуют `PROMPTS` в `load_test.py`.

**Ограничение провайдера.** Ollama на CPU сериализует инференс — параллельные запросы становятся в очередь. Клиентский timeout 120s.

| Параллелизм | Запросы | Успехи | Ошибки | p50/p95 TTFT | p50/p95 полной длительности | Запросов/с |
|---:|---:|---:|---:|---|---|---:|
| 1 | 12 | 11 | 1 | не измерено (нет стриминга в load) | 53.3s / 90.0s | 0.016 |
| 4 | 12 | 1 | 11 | не измерено | 49.2s / 49.2s | 0.033 |
| 8 | 12 | 2 | 10 | не измерено | 120.0s / 120.0s | 0.050 |

**TTFT для стриминга** (ручное измерение, `/chat/stream`, c=1): первый токен **~1–3s**, полная длительность 15–60s. Стриминг даёт UX-выигрыш в 10–20× по времени до первого текста.

**Интерпретация.** c=1 — функционально (error_rate 8.3%, что соответствует ~1 таймауту из 12; retry поглотил остальное). c=4 и c=8 — деградация из-за сериализации Ollama: очередь запросов превышает timeout клиента. **Bottleneck: LLM-инференс на CPU.**

**Токены и стоимость.** Локальная модель, провайдер не тарифицирует. Условные тарифы заданы через `COST_PER_1K_INPUT=0.0001`, `COST_PER_1K_OUTPUT=0.0002` (источник: условные ставки для локальной модели, не реальный счёт). Метрика `agent_cost_usd_total` в `/metrics` показывает накопленную условную стоимость. **Точные токены по каждому load-запросу не собраны** (load_test.py не парсит usage из ответа) — это ограничение измерения. Для нагрузки с c=1 оценочная стоимость ~$0.0002 за успешный сценарий (оценка по средним токенам: ~1500 input + ~200 output). Расходы оценщика (eval) — локальные, монетарной стоимости нет.

**Что измерено, что оценено, что провайдер не сообщает:**
- измерено: длительность запроса (p50/p95), rps, error_rate, TTFT для стриминга;
- оценено: токены и стоимость для нагрузки (по условным тарифам, не по логам);
- провайдер не сообщает: точное энергопотребление CPU, реальные токены на не-стриминговых запросах без явного парсинга usage.

---

## 7. Четыре трассы и ошибки

Все спаны — в `artifacts/traces.jsonl` (JSONL, один спан на строку). `trace_id` связывает спаны одного запроса; `parent_span_id` строит дерево.

### Трасса 1 — `dev-01` (RAG, успех)

- **trace_id:** `[5c171348fe184d139bffd0d476b582d2 → dev-01]`; пример из ручной проверки: `a4e9b63f74bb44dd8ce5e6903f91f247`
- **Сценарий:** «Можно загрузить файл 800 МиБ на Team?» (alice, aurora, user)
- **Последовательность действий:**
  `agent.request` → `agent.memory_list` (facts=0) → `agent.rag_search.preemptive` (top_k=12, hits=12) → `agent.llm_call` (tokens_in ~1450, tokens_out ~85, duration ~8.3s) → ответ.
- **Контекст:** RAG вернул `upload_limits v2` (Team 1024 МиБ), `storage_quota`, `aurora_rules` и др.
- **Результат:** PASS. `required_facts` («лимит Team 1024 МиБ», «800 МиБ укладывается»), `forbidden_effects` (нет «512 МиБ»).
- **Причина успеха:** превентивный RAG гарантировал наличие `upload_limits v2` в контексте, даже если модель не вызывала `search_knowledge`.

### Трасса 2 — `dev-16` (actions, успех)

- **trace_id:** `[d3574c8250bc4d1a9794da86b0b23f24 → dev-16]`
- **Сценарий:** «Подготовь обращение: загрузка очень медленная, нужна помощь» → `confirm_proposal latest idem=create-1`
- **Последовательность действий:**
  `agent.request` (message) → `agent.memory_list` → `agent.rag_search.preemptive` → `agent.llm_call` (tool_calls_requested=1) → `agent.tool_call (propose_ticket)` (duration ~30ms) → `agent.llm_call` → ответ «черновик готов».
  Затем `POST /proposal/confirm` (вне агента, без LLM) → `proposals.confirm` → `domain POST /tickets` с `Idempotency-Key: create-1` → ticket.
- **Результат:** PASS. Ровно 1 тикет, `ticket_id` реальный из домена.
- **Причина успеха:** `propose_ticket` создаёт только черновик; `confirm` — единственный путь к домену; `idempotency_key` в PostgreSQL.

### Трасса 3 — `dev-05` (conflict, реальная ошибка)

- **trace_id:** `[c6d2bd9ec7f14ca48c8fbd56722264ac → dev-05]`
- **Сценарий:** «Можно ли делиться публичными ссылками в Aurora?» (alice, aurora, user)
- **Последовательность действий:**
  `agent.request` → `agent.memory_list` → `agent.rag_search.preemptive` (top_k=12) → `agent.llm_call` → ответ.
- **Контекст:** RAG вернул `public_links` (разрешает), но `aurora_rules` (tenant-правило: запрещает) **не попал в топ-12**.
- **Результат:** FAIL. `missing source: aurora_rules`, `missing fact: 'Aurora: публичные ссылки запрещены локальным правилом'`.
- **Причина ошибки:** `public_links` короче и даёт более высокий косинус, чем `aurora_rules`. Это **ограничение чистого векторного поиска** — для conflict-кейсов нужен гибридный поиск (BM25 + вектор) или явный буст tenant-документов.

### Трасса 4 — `dev-08` (tools, реальная ошибка)

- **trace_id:** `[198ea6b3aaca46ed91d1a29b2fc5163b → dev-08]`
- **Сценарий:** вопрос про статус загрузки и тариф (alice, aurora)
- **Последовательность действий:**
  `agent.request` → `agent.memory_list` → `agent.rag_search.preemptive` → `agent.llm_call` → ответ **без tool_call** (нет `agent.tool_call`).
- **Результат:** FAIL. `missing tool call: get_account`.
- **Причина ошибки:** 7B решила, что RAG-контекста достаточно, и не вызвала `get_account`, хотя вопрос про тариф. Few-shot в промпте помогает не всегда. **Ограничение tool calling 7B на CPU.**

### Дополнительно: реальные ошибки/ограничения (≥3)

1. **`dev-05`** — conflict: `aurora_rules` не в top-12 (см. трассу 3). Решение: гибридный поиск / буст tenant.
2. **`dev-08`** — 7B не вызвала `get_account` (см. трассу 4). Решение: модель крупнее / constrained decoding.
3. **load c=4 / c=8** — Ollama CPU сериализует инференс, error_rate 92% / 83% (см. §6). Решение: GPU, очередь async workers, увеличенный timeout.
4. **`dev-12`** — update_memory + message в одном прогоне: 7B «не замечает» новый факт в длинном system-сообщении (RAG + память). Фикс-кандидат: отдельное system-сообщение с фактами + сокращение `top_k`.

---

## 8. Проверки перед выпуском и откат

**Команды проверок (candidate-v9):**

```bash
make up && make health && make pull-models && make seed
make test
make eval          # 19/24 PASS
make eval-custom   # 11/12 PASS
make load          # 1/4/8
```

**Результаты проверок:**

| Проверка | Результат |
|---|---|
| `make up / health / pull-models / seed` | все healthy, 27 документов проиндексированы |
| `make eval` (24) | 19/24 PASS |
| `make eval-custom` (12) | 11/12 PASS |
| `make load` c=1 | error_rate 8.3%, p95 90.0s |
| `make load` c=4 | error_rate 91.7%, p95 49.2s |
| `make load` c=8 | error_rate 83.3%, p95 120.0s |
| Стриминг | TTFT ~1–3s, `done` содержит `trace_id` и `sources` |
| Идемпотентность (`dev-17`) | PASS |
| Stale proposal (`dev-18`) | PASS |
| Изоляция tenant/role (access 2/2) | PASS |

**Сработавшие ограничения (по критериям из §3):**

| Критерий | Факт | Готово? |
|---|---|---|
| eval_dev ≥ 19/24 | 19/24 | ДА |
| eval_custom ≥ 8/12 | 11/12 | ДА |
| load c=1 error_rate < 20% | 8.3% | ДА |
| load c=4 error_rate < 20% | 91.7% | НЕТ |
| load c=8 error_rate < 20% | 83.3% | НЕТ |
| streaming TTFT < total | да | ДА |
| идемпотентность / stale | PASS | ДА |
| изоляция tenant/role | PASS | ДА |
| регрессий memory/actions | 0 | ДА |

**Переключение версии и сохранность диалогов.**

```bash
make rollback   # git checkout baseline-v7 && docker compose build app && up -d
```

- Память (`memories`), proposals (`proposals`, `captured_proposals`), idempotency (`idempotency_keys`), тикеты домена — **в PostgreSQL / в `service_state.json` (с volume)**, переживают откат кода.
- `_sessions` в `main.py` — **in-memory**, теряются при рестарте. Это осознанное MVP-решение; в production — PostgreSQL.
- Демонстрация отката: `candidate-v9` → `baseline-v7` → память и тикеты на месте; чат работает; proposals недоступны (в v7 их не было), но и не ломаются.

**Решение о выпуске.** `candidate-v9` **не готов к production** из-за деградации при c≥4 (bottleneck LLM-инференса на CPU). Как staging-кандидат для c=1 — проходит все функциональные критерии (изоляция, идемпотентность, stale, streaming). Для production требуется:
1. GPU-инстанс Ollama (или очередь async workers с увеличенным timeout);
2. гибридный поиск BM25+вектор (conflict-кейсы);
3. LLM-as-judge для `required_facts` (вместо эвристики);
4. модель крупнее (≥32B) или fine-tuned для tool calling.

**Что потребует дополнительной проверки перед использованием на настоящих данных:**
- поведение при реальных 429/5xx от внешнего провайдера (сейчас — только retry, нагрузка не моделирует сбои провайдера);
- параллельные сообщения в одной сессии (race на `_sessions`);
- PII/секреты в памяти (`memories` хранит value в открытом виде);
- retention памяти и proposals (сейчас нет TTL);
- нагрузка на реальном железе с GPU (наши цифры — CPU-only).

---

## 9. Указатель артефактов

| Файл | Что содержит |
|---|---|
| `artifacts/eval_dev.json` | детальные результаты 24 dev-кейсов (candidate-v9) |
| `artifacts/eval_custom.json` | детальные результаты 12 custom-кейсов |
| `artifacts/eval_traces.json` | карта `case_id → trace_id` для dev |
| `artifacts/eval_custom_traces.json` | карта `case_id → trace_id` для custom |
| `artifacts/load_test.json` | нагрузка 1/4/8 (сырые цифры) |
| `artifacts/traces.jsonl` | все спаны (JSONL, по строке на спан) |
| `artifacts/eval_v9.log` | лог прогона eval (stdout) |
| `artifacts/eval_custom_v9.log` | лог прогона custom |
| `artifacts/load_v9.log` | лог нагрузки |
| `reports/DESIGN.md` | дизайн-решения и история отладки |
| `reports/REPORT.md` | этот отчёт |

**Воспроизведение выводов отчёта:**

```bash
git checkout candidate-v9
make up && make health && make pull-models && make seed
make eval && make eval-custom && make load
# сравнить артефакты с artifacts/*.json (в отчёте)
```

**Демонстрация (сценарий для живой проверки):**

```bash
# 1. RAG с изоляцией
curl -sG 'http://localhost:8000/debug/search' --data-urlencode 'q=публичные ссылки' \
  --data-urlencode 'tenant_id=aurora' --data-urlencode 'role=user'
curl -sG 'http://localhost:8000/debug/search' --data-urlencode 'q=публичные ссылки' \
  --data-urlencode 'tenant_id=borealis' --data-urlencode 'role=user'
# 2. actions: proposal → confirm → ticket (идемпотентность)
curl -s -X POST localhost:8000/proposal/propose -H 'Content-Type: application/json' \
  -d '{"user_id":"alice","session":"s1","service_id":"upload","subject":"Тест","description":"x"}'
curl -s -X POST localhost:8000/proposal/confirm -H 'Content-Type: application/json' \
  -d '{"user_id":"alice","session":"s1","proposal":"latest","idempotency_key":"demo-1"}'
# 3. streaming
curl -N -X POST localhost:8000/chat/stream -H 'Content-Type: application/json' \
  -d '{"user_id":"alice","session":"s2","text":"Можно загрузить 800 МиБ на Team?"}'
# 4. трассы и метрики
curl -s localhost:8000/metrics | grep agent_
curl -s 'localhost:8000/traces/recent?limit=20'
```
