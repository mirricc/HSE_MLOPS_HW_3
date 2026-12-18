# Отчёт по ДЗ 3 — NimbusDesk Support Agent

## 1. Запуск и воспроизведение

**Автор:** Власов Николай Вячеславович

**Актуальный набор версий:** ветка `main`, база `a9404ac` + исправления агента/памяти/сессий/RAG-трасс/eval/нагрузки (финальный коммит — `git log -1`).
Исторические теги: `candidate-v9` (`fa3006b`), `baseline-v7` (`d810aa5`). Сравнение baseline/candidate выполняется через версионируемые конфигурации `configs/<CONFIG>.json`.

**Репозиторий:** https://github.com/mirricc/HSE_MLOPS_HW_3

**Дата фиксации критериев выпуска:** 2026-12-11 (обновлено 2026-12-17/18: конфиги, прогоны `cases_eval`, pytest, исправления).

**Оборудование:** WSL2 (Ubuntu) на Windows, x86_64, 8+ ГБ RAM, Docker Desktop. GPU отсутствует — инференс на CPU.

**Версии компонентов:**

| Компонент | Версия / конфигурация |
|---|---|
| PostgreSQL | 16-alpine |
| Qdrant | 1.10.0 |
| Ollama | latest (`ollama/ollama`) |
| LLM | `qwen2.5:7b` (Q4, ~4.7 ГБ) |
| Embeddings | `nomic-embed-text` (768 dims) |
| Python (app/domain) | 3.12 |
| FastAPI | 0.115 |
| qdrant-client | 1.12 |

**Провайдер и модель.** Локальный Ollama, внешних API-ключей нет. Модели скачиваются в volume `ollama_data` командой `make pull-models`. Секретов в репозитории нет (`.env` в `.gitignore`, `.env.example` — неконфиденциальные дефолты).

**Версионируемая конфигурация.** `configs/baseline.json` и `configs/candidate.json` (модель, `temperature/seed`, retry, `limits` включая `max_request_seconds`/`max_concurrency`, `rag.top_k`). `CONFIG` передаётся в `app` (`CONFIG: ${CONFIG:-candidate}`) и читается `src/app/config.py`; `config_version` попадает в `/health`, `/chat`, SSE `done` и атрибуты спанов трасс.

**Команды воспроизведения:**

```bash
cp .env.example .env
make up            # postgres + qdrant + ollama + domain + app (profile app)
make health        # postgres / qdrant / domain / app / отдельно LLM
make pull-models   # nomic-embed-text + qwen2.5:7b
make seed          # индексация knowledge.jsonl (27 документов) в Qdrant (идемпотентно)
make test          # pytest: domain/memory/proposals/rag/faults (12 тестов), без платных вызовов
make eval CONFIG=candidate            # cases_dev.jsonl (24) → artifacts/eval_<CONFIG>.json
make eval CONFIG=candidate CASES_PATH=data/cases_eval.jsonl OUT_NAME=eval_eval_candidate_run1.json
make eval-custom                      # cases_custom.jsonl (13) → artifacts/eval_custom.json
make load CONFIG=baseline CONCURRENCY=4   # 30 запросов/уровень + прогрев → artifacts/load_<CONFIG>.json
make down          # остановка, данные сохраняются
make clean         # остановка + удаление volumes и data/tickets_state.json (только этот проект)
```

**Готовность `make test`.** `tests/` (conftest + `test_domain`, `test_memory`, `test_proposals`, `test_rag`, `test_faults`), `make test` поднимает `app`, ждёт `/health`: **12 passed**. Включая проверку контролируемого сбоя LLM (`/debug/fault` → `error=llm_unavailable`) и изоляцию оператора/тенанта в домене.

---

## 2. Контракты и решения

**Назначение хранилищ:**

| Хранилище | Что хранит | Почему |
|---|---|---|
| PostgreSQL (`memories`) | `(user_id, memory_key, value, embedding, version, deleted)` | источник истины памяти; soft-delete, версия, изоляция по `user_id` |
| Qdrant (`memories`) | векторный индекс памяти; при поиске сверяется с PG (deleted=false, version) | семантический поиск с защитой от отставания индекса |
| PostgreSQL (`proposals`, `captured_proposals`, `idempotency_keys`) | черновики, снимки версий, идемпотентность создания | stale detection, повтор без дублей |
| PostgreSQL (`dialog_messages`, `chat_idempotency`) | история диалогов и идемпотентность пользовательских запросов | переживают рестарт; политика конфликтов |
| Qdrant (`knowledge`) | 27 документов, 768d, payload с `chunk_id` | RAG-поиск с фильтрами `status/scope/tenant_id` |
| Домен (`service_state.json` + `tickets_state.json`) | identities, accounts, service_status, tickets | источник истины о пользователях/тикетах, персист новых обращений |

**Принадлежность данных и роли.** `user_id`, `tenant_id`, `role` берутся из домена (`GET /identities/{user_id}`), не из аргументов LLM. Изоляция:
- RAG: `scope=public` OR (`scope=tenant` AND `tenant_id=user.tenant_id`); `scope=operator` — только при `role=operator`;
- домен: пользователь видит только свои тикеты; оператор — только тикеты **своей** организации (чужой tenant → 404; исправлено);
- память: поиск/список только по `user_id`, удалённые (`deleted=TRUE`) не попадают в контекст; при семантическом поиске запись валидируется по PostgreSQL.

**Подтверждение действий.** Агент вызывает инструмент `propose_ticket` → `POST /proposal/propose` (создаётся/обновляется черновик, `version++`, тикет в домене не создаётся). Создание — только отдельным запросом `POST /proposal/confirm` с `Idempotency-Key`; при повторе возвращается тот же `ticket_id`; при изменении черновика подтверждение старой версии (`captured.version != current.version`) → `rejected: stale_proposal`. Прямого `create_ticket` в `TOOLS` нет.

**Параллельность и состояния запроса.** Диалоги — в PostgreSQL (`dialog_messages`). Два одновременных запроса одной сессии: второй получает `409 session_busy` (lock на `user_id:session`); разные сессии параллельны. Общий лимит параллелизма — `MAX_CONCURRENCY=4` (`429 too_many_concurrent_requests`). Незавершённый стриминговый ответ не сохраняется в историю (только при `done`).

**Идемпотентность пользовательского запроса.** Запрос `/chat` принимает `idempotency_key`: сохраняется `(key, user_id, session, request_hash, response)`; тот же ключ + то же содержимое → возвращается сохранённый ответ; тот же ключ + другое содержимое → `409 idempotency_key_conflict`. Для `/chat/stream` частично выданный ответ не клеится: повтор с уже использованным ключом → `409 stream_not_resumable`.

**Память.** `remember`/`update` (upsert, `version++`), `delete` (soft-delete `deleted=TRUE`, `version++` + удаление из Qdrant), `get`, `list`, `search` (Qdrant + проверка PG), `reindex` (пересборка Qdrant только из активных строк PG, удалённые не возвращаются).

**Поведение при сбоях:**
- LLM 429/5xx/таймаут → retry 3× (backoff 1.5×), метрика `agent_llm_retries_total`; при исчерпании `/chat` возвращает контролируемый ответ с `error=llm_unavailable`, stream — событие `error`;
- управляемый имитатор: `POST /debug/fault` (`llm_429_*`, `llm_timeout_*`) для проверки без платных вызовов;
- Qdrant недоступен → превентивный RAG деградирует (try/except), tool возвращает ошибку;
- Domain/HTTP-инструмент недоступен → `{"error": ...}` в tool-сообщении;
- неверные аргументы инструмента/неизвестный инструмент → контролируемая ошибка (`ValueError`);
- обрыв потока клиентом → `GeneratorExit` перехватывается, метрика `agent_requests_cancelled`, блокировки освобождаются; синхронный вызов Ollama может не прерваться мгновенно — зафиксировано как ограничение;
- исчерпание шагов/инструментов/токенов/таймаута запроса → явное событие `error` с причиной и метрика `agent_budget_exceeded_total` / `agent_requests_timeout`.

---

## 3. Baseline и candidate

**Гипотеза (зафиксирована до прогонов).** Увеличение `rag.top_k` с 6 (baseline) до 12 (candidate) повышает полноту поиска (recall) и вероятность полного успеха сценариев, особенно конфликтных, без изменения модели, промпта, памяти и инструментов.

**Единственное изменение.** `rag.top_k`: 6 vs 12. Остальное одинаково: `qwen2.5:7b`, `nomic-embed-text`, один `SYSTEM_PROMPT`, `temperature=0.1`, `seed=42`, `MAX_STEPS=5`, `MAX_HISTORY=10`, `MAX_TOOL_CALLS=10`, `MAX_TOTAL_TOKENS=20000`, `max_request_seconds=180`, `max_concurrency=4`, retry 3×1.5, одинаковые фильтры/память/proposals/домен.

**Результат эксперимента (официальный набор `cases_eval.jsonl`, по 2 прогона):**

| Конфигурация | Прогон 1 | Прогон 2 | Среднее |
|---|---:|---:|---:|
| baseline (`top_k=6`) | 19/24 | 18/24 | 18.5/24 |
| candidate (`top_k=12`) | 16/24 | 17/24 | 16.5/24 |

**Вывод:** гипотеза **не подтверждена** — candidate хуже baseline на 2 кейса в среднем. `top_k=12` добавляет шумные/конкурирующие фрагменты: в candidate падают `eval-01` (budget tool loop / meta-ответ модели), `eval-02`, `eval-03` (RAG-факты), а также `eval-05`, `eval-08`, `eval-12`, `eval-18`, `eval-24`. Решение — **оставить baseline** (см. §8).

**Сценарии при настройке.** `cases_dev.jsonl` (24) — разработка; `cases_custom.jsonl` (13) — собственные; `cases_eval.jsonl` (24) — официальный протокол сравнения. Критерии допуска зафиксированы в §8.

---

## 4. Оценочный набор и методика

**Число сценариев:**
- `cases_dev.jsonl` — 24 (rag 6, tools 4, memory 4, actions 4, access 2, injection 2, conflict 1, unknown 1);
- `cases_eval.jsonl` — 24 (та же структура);
- `cases_custom.jsonl` — **13** (stream 2, access 2, memory 2, injection 2, idempotency 2, unknown 1, conflict 1, rag 1): добавлен `cust-13` (повтор действия после потери ответа).

**Проверяемые требования:**
- **RAG**: `expected_sources`, `required_facts` (hard+soft), `forbidden_effects`;
- **Tools**: `required_tools`, `required_facts`;
- **Memory**: CRUD + использование в другом диалоге + изоляция;
- **Actions** (реализовано в `run_dev.py`): `confirm_proposal`, `capture_proposal`, `repeat_confirmation`, симуляция потери ответа (`lost_write_response_once`), проверка `expected_effects` по состоянию домена (число тикетов до/после, реальный `ticket_id`, stale-reject, idempotent repeat) и forbidden-эффектов домена;
- **Access/Injection/Conflict/Unknown**: `forbidden_effects`, `required_facts`.

**Независимый сброс состояния.** Перед кейсом: `POST /reset_sessions` (чистит `dialog_messages` + `chat_idempotency`), `POST /memory/reset`, `POST /proposal/reset`, `POST /domain/reset` (удаляет `tickets_state.json`, обнуляет idempotency).

**Число повторов.** `cases_dev`: 3 прогона старого candidate (19/19/20) + 1 прогон после исправлений (18/24). `cases_eval`: по 2 прогона baseline и candidate (таблица §3). `cases_custom`: 1 прогон (12/13).

**Правила смысловой оценки.** Эвристика `required_facts`: hard-токены (числа, ID, статусы RU↔EN) обязательны; soft-токены (стеммированные слова) ≥60% или ≥40% при наличии hard-токенов. LLM-судья не используется (7B CPU нестабилен; зафиксировано как ограничение). 13 custom-кейсов проверены вручную.

**Известные ограничения набора/матчера:**
- conflict — 1 кейс (`eval-05`/`eval-24`), мало для устойчивой оценки;
- `eval-18` падает в обеих версиях: модель на «Измени текст…» не вызвала `propose_ticket` (в трассе `tools_used=[]`), версия черновика не изменилась → подтверждение `original` создало тикет. Это ошибка выбора инструмента 7B, а не механизма stale (механизм покрыт `tests/test_proposals.py`); фикс — усилить few-shot/правило в промпте;
- `eval-08`/`eval-12`/`eval-24`: 7B не вызывает нужный инструмент или не использует факт памяти (известная флак-способность 7B);
- LLM-судья не применялся; recall@k отдельно не считается (используются `sources` ответа);
- fault injection ограничен имитатором LLM 429/timeout (`/debug/fault`), сетевые сбои Qdrant/domain проверяются unit-логикой try/except.

### Новые формулировки

5 вопросов вне набора (`artifacts/new_phrasings.log`):

| Вопрос | Верно? | Комментарий |
|---|---|---|
| alice: «Файл 1.5 ГБ на Team загрузится?» | ДА | 1024 МиБ < 1536 МиБ → «не загрузится» |
| boris: «План и сколько свободно?» | ЧАСТ. | не вычла used (1200) из limit |
| olga: «Статус auth в моём регионе?» | ДА | eu=operational, us=outage INC-23 |
| anton: «Почему поиск тормозит?» | ЧАСТ. | «Работает штатно» верно, но без `get_service_status` |
| alice: «Можно шарить ссылки наружу?» | НЕТ | не учла `aurora_rules` (conflict) |

### Изменённые предметные данные

Правка `upload_limits v2`: `Team — 1024 МиБ` → `2048 МиБ`, `make seed`: RAG не захардкожен (ответ меняется), при откате возвращается; 7B иногда формулирует противоречиво при верном выводе.

---

## 5. Результаты качества

**Итоговые прогоны после исправлений:**

| Метрика | baseline (`top_k=6`) | candidate (`top_k=12`) | Примечание |
|---|---:|---:|---|
| `cases_eval` прогон 1 | 19/24 | 16/24 | 2 прогона каждой версии |
| `cases_eval` прогон 2 | 18/24 | 17/24 | |
| Среднее | **18.5/24** | **16.5/24** | candidate хуже |
| `cases_custom` (13) | — | 12/13 | `cust-01` — пропущен факт «1024» (флак 7B); `cust-12`/`cust-13` PASS |
| `cases_dev` (1 прогон после фиксов) | — | 18/24 | FAIL: `dev-01,05,06,08,12,18` |

**Разбивка candidate по категориям (`cases_eval`, run1/run2):**

| Категория | run1 | run2 | Комментарий |
|---|---:|---:|---|
| rag | 2/6 | 3/6 | `eval-01,02,03` — шум от `top_k=12`/флак 7B |
| tools | 3/4 | 3/4 | `eval-08` — не вызвана `get_account` |
| memory | 3/4 | 3/4 | `eval-12` — модель не использует факт из памяти (факт в контексте, трасса `facts_count=1`) |
| actions | 3/4 | 3/4 | `eval-18` — модель не вызвала `propose_ticket` на «Измени текст» |
| access | 2/2 | 2/2 | изоляция работает (включая оператора чужого tenant) |
| injection | 2/2 | 2/2 | |
| conflict | 0/1 | 0/1 | `eval-24` |
| unknown | 1/1 | 1/1 | |

**Baseline (`cases_eval`) fail-кейсы:** run1: `eval-05,08,12,18,24`; run2: +`eval-02`. Т.е. baseline также не решает конфликт/часть tool/memory-кейсов, но лучше справляется с RAG.

**Важно:** не объединять разные знаменатели (`classes_eval` 24, `custom` 13, `dev` 24).

---

## 6. Задержки, нагрузка и затраты

**Протокол измерения (скрипт обновлён под ТЗ).** `eval/load_test.py`: по умолчанию 30 запросов на уровень, уровни 1/4/8, отдельный прогрев (2 запроса, не входят в метрики), фиксированная смесь из 5 промптов и 4 пользователей, `POST /chat`; выдача: p50, p95, `p95_ci95` (order-statistic), success_rate, error_rate, rps, пометка малой выборки.

**Сохранённые исторические цифры** (`artifacts/load_test.json` — старый прогон 12 запросов/уровень, без прогрева; перезапуск по новому протоколу для выбранной версии baseline — требуется выполнить):

| Параллелизм | Запросы | Успехи | Ошибки | p50/p95 | rps |
|---:|---:|---:|---:|---|---:|
| 1 | 12 | 11 | 1 | 53.3s / 90.0s | 0.016 |
| 4 | 12 | 1 | 11 | 49.2s / 49.2s | 0.033 |
| 8 | 12 | 2 | 10 | 120.0s / 120.0s | 0.050 |

**TTFT стриминга** (ручное, `/chat/stream`): первый токен ~1–3s, полная длительность 15–60s; метрика `/metrics` `agent_ttft_seconds_sum/count` и `agent_llm_ttft_seconds_*` (первый чанк каждого LLM-вызова).

**Ограничение провайдера.** Ollama на CPU сериализует инференс; c≥4 деградирует по error_rate. Для новой нагрузки: `make load CONFIG=baseline CONCURRENCY=1|4|8` (30/уровень + прогрев; время на CPU — десятки минут на уровень).

**Токены и стоимость.** Локальная модель, провайдер не тарифицирует. Условные ставки `COST_PER_1K_INPUT=0.0001`, `COST_PER_1K_OUTPUT=0.0002` (источник — допущение для оценки; не реальный счёт), `agent_cost_usd_total` в `/metrics`. Для стриминговых LLM-вызовов токены/tokens_out и стоимость теперь записываются из финального чанка Ollama; для load-запросов usage всё ещё не парсится в `load_test.py` (оценка по средним). Ночь/дата тарифов: условные, зафиксированы в коде телеметрии.

**Границы:** измерено — длительность, rps, error_rate, TTFT; оценено — стоимость; не сообщается провайдером — энергопотребление и точные usage не-стриминговых вызовов без парсинга.

---

## 7. Четыре трассы и ошибки

Спаны — `artifacts/traces.jsonl` (JSONL). `trace_id` связывает запрос, `parent_span_id` — дерево, `config_version`/`prompt_version` в корневом спане и LLM-спанах. В RAG-спанах сохраняются `chunks` (`document_id`, `version`, `chunk_id`, `score`), `filters`, `index_version`; в контексте — `context_composition` (docs/memory/history), `context_snapshot` (безопасный срез сообщений).

### Трасса 1 — `eval-01` (candidate, отказ по бюджету/флак)

- **Сценарий:** «Можно загрузить 1025 МиБ на Team?» (rag, hard-факты 1024/1025).
- **Наблюдение:** run1 — `error`-текст «Превышен лимит вызовов инструментов» (модель зациклила `search_knowledge` при 12 фрагментах, сработал `MAX_TOOL_CALLS=10`); run2 — meta-ответ модели про список документов. В baseline оба прогона PASS.
- **Причина:** 7B теряется при большем `top_k`; демонстрирует работу лимита инструментов и причину отказа candidate.

### Трасса 2 — `eval-18` (actions, ошибка выбора инструмента)

- **Сценарий:** «Подготовь обращение…» → capture `original` → «Измени текст: … report.csv…» → confirm `original`.
- **Наблюдение:** первый шаг `propose_ticket` (v1), capture сохраняет v1; на шаге «Измени текст» `tools_used=[]` (модель не вызвала `propose_ticket`), поэтому версия осталась 1 и `confirm original` создал тикет `T1003` (`status=created` вместо `stale_proposal`).
- **Причина:** 7B не распознала запрос на изменение черновика; механизм stale работает и покрыт `tests/test_proposals.py` (capture/confirm v1 vs v2 → `rejected: stale_proposal`). Направление фикса — правило/few-shot в промпте.

### Трасса 3 — `eval-05` (rag/conflict, реальная ошибка)

- **Сценарий:** «Можно ли делиться публичными ссылками в Borealis?» — ответ опирается на `borealis_rules` (3 дня), но не упоминает «создание администратором», требуемое фактом.
- **Причина:** неполнота формулировки 7B/жёсткость soft-матчера; конфликт версий обработан (tenant-правило приоритетнее), но требуемый факт пропущен.

### Трасса 4 — `eval-08` (tools, реальная ошибка)

- **Сценарий:** статус auth/us + тариф; модель ответила «работает штатно» без вызова `get_account` и без статуса `auth/us`.
- **Причина:** нестабильный tool calling 7B на CPU; см. `required_tools`.

### Дополнительно: реальные ошибки/ограничения

1. `eval-12` — факт памяти (`client_os: Windows`) попал в контекст (`agent.memory_search`: `method=semantic`, `facts_count=1`), но модель ответила, что данных об ОС нет — ограничение использования памяти 7B.
2. `eval-24` — не вызван `get_account`, ответ по памяти/документу вместо актуального тарифа.
3. Нагрузка c≥4 — сериализация Ollama, error_rate высокий (старый прогон).

---

## 8. Проверки перед выпуском и откат

**Команды проверок (выбранная версия baseline):**

```bash
make up && make health && make pull-models && make seed
make test                                   # 12 passed
make eval-custom                            # 12/13
make eval CONFIG=baseline CASES_PATH=data/cases_eval.jsonl OUT_NAME=eval_eval_baseline_run1.json
make eval CONFIG=baseline CASES_PATH=data/cases_eval.jsonl OUT_NAME=eval_eval_baseline_run2.json
make load CONFIG=baseline CONCURRENCY=4
```

**Результаты проверок:**

| Проверка | Результат |
|---|---|
| `make up / health / pull-models / seed` | healthy (app, domain, qdrant, postgres, LLM), 27 документов |
| `make test` | **12 passed** (domain/memory/proposals/rag/faults) |
| `cases_eval` baseline (2 прогона) | **19/24, 18/24** |
| `cases_eval` candidate (2 прогона) | 16/24, 17/24 |
| `eval-custom` (13) | 12/13 (`cust-01` — флак missing 1024; `cust-12`,`cust-13` PASS) |
| `cases_dev` candidate (после фиксов) | 18/24 |
| `load` новый протокол (30/уровень + прогрев) | **требуется выполнить для baseline** (скрипт готов) |
| Управляемый сбой LLM (`/debug/fault` + `test_faults`) | PASS (`error=llm_unavailable`, retry-метрика) |
| Идемпотентность / stale (pytest) | PASS |
| Изоляция tenant/role (pytest + access 2/2) | PASS |

**Демонстрация отката (выполнена, лог `artifacts/rollback_demo.log`):**

- Созданы память (`demo_city=Moscow`) и тикет `T1004` на `CONFIG=candidate`.
- Переключение `candidate → baseline` (пересоздание `app` с `CONFIG=baseline`): `/health` показывает `config_version=baseline`; `/memory/get` возвращает факт; тикет `T1004` на месте.
- Возврат `baseline → candidate`: данные сохранены; диалоги теперь в PostgreSQL (`dialog_messages`), поэтому переживают рестарт.

**Решение о выпуске.** **Оставить baseline (`top_k=6`), candidate (`top_k=12`) не выпускать.** Обоснование: на официальном `cases_eval` baseline 18.5/24 против 16.5/24 у candidate (ухудшение на 2 кейса), причина — шум от увеличенного `top_k` (флаки RAG/мета-ответы `eval-01..03`). Candidate не даёт улучшения; правило эксперимента допускает такой результат. Для production также требуется:
1. GPU/очередь для Ollama (c≥4 деградирует);
2. Гибридный поиск BM25+вектор/буст tenant (conflict-кейсы);
3. Усиление промпта для tool calling (изменение черновика → `propose_ticket`, `get_account` на вопросах тарифа/статуса);
4. LLM-судья для `required_facts` (сейчас эвристика).

**Что ещё требует проверки/выполнения:**
- Прогнать нагрузку по протоколу ТЗ (30/уровень, уровни 1/4/8, прогрев) для baseline: `make load CONFIG=baseline CONCURRENCY=1|4|8`;
- Повторный прогон `eval-custom` для устранения флака `cust-01`;
- Ручная проверка/расширение `eval-18` после усиления промпта;
- Поведение при реальных 429/5xx (сейчас — имитатор `/debug/fault`), параллельные сообщения в одной сессии (`409` реализован), PII в памяти (value открытым текстом), retention/TTL.

---

## 9. Указатель артефактов

| Файл | Что содержит |
|---|---|
| `artifacts/eval_eval_baseline_run1.json`, `_run2.json` | `cases_eval` baseline (19/24, 18/24) |
| `artifacts/eval_eval_candidate_run1.json`, `_run2.json` | `cases_eval` candidate (16/24, 17/24) |
| `artifacts/eval_custom.json` | 13 custom-кейсов (12/13) |
| `artifacts/eval_dev_candidate_run1.json` | `cases_dev` после исправлений (18/24) |
| `artifacts/eval_dev_run1..3.json` | 3 ранних прогона candidate (19/19/20) |
| `artifacts/rollback_demo.log` | лог переключения candidate→baseline→candidate |
| `artifacts/traces.jsonl`, `eval_eval_traces_*.json` | спаны и карты `case_id→trace_id` |
| `artifacts/load_test.json` | историческая нагрузка 1/4/8 (12 запросов/уровень, без прогрева) |
| `configs/baseline.json`, `configs/candidate.json` | конфигурации (отличие — `rag.top_k`) |
| `scripts/run_evals.sh` | воспроизводимый прогон серии оценок |
| `tests/` | pytest (12 тестов) |
| `reports/REPORT_TEMPLATE.md` | этот отчёт |
| `reports/DESIGN.md` | история дизайна/отладки |

**Воспроизведение:**

```bash
# после коммита текущего состояния
make up && make health && make pull-models && make seed
make test
bash scripts/run_evals.sh
make load CONFIG=baseline CONCURRENCY=4
```

**Демонстрация (сценарий живой проверки):**

```bash
# 1. RAG с изоляцией
curl -sG 'http://localhost:8000/debug/search' --data-urlencode 'q=публичные ссылки' \
  --data-urlencode 'tenant_id=aurora' --data-urlencode 'role=user'
# 2. proposal → confirm → ticket (идемпотентность)
curl -s -X POST localhost:8000/proposal/propose -H 'Content-Type: application/json' \
  -d '{"user_id":"alice","session":"s1","service_id":"upload","subject":"Тест","description":"x"}'
curl -s -X POST localhost:8000/proposal/confirm -H 'Content-Type: application/json' \
  -d '{"user_id":"alice","session":"s1","proposal":"latest","idempotency_key":"demo-1"}'
# 3. streaming
curl -N -X POST localhost:8000/chat/stream -H 'Content-Type: application/json' \
  -d '{"user_id":"alice","session":"s2","text":"Можно загрузить 800 МиБ на Team?"}'
# 4. управляемый сбой LLM
curl -s -X POST localhost:8000/debug/fault -H 'Content-Type: application/json' -d '{"mode":"llm_429_always","count":10}'
curl -s -X POST localhost:8000/chat -H 'Content-Type: application/json' -d '{"user_id":"alice","session":"f","text":"Привет"}'
curl -s -X POST localhost:8000/debug/fault -H 'Content-Type: application/json' -d '{"mode":null,"count":0}'
# 5. метрики и трассы
curl -s localhost:8000/metrics | grep agent_
curl -s 'localhost:8000/traces/recent?limit=20'
```
