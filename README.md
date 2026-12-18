# ML Ops · ДЗ 3 · LLM-агент поддержки (NimbusDesk)

Основное условие: [ASSIGNMENT.md](ASSIGNMENT.md). Отчёт: [reports/REPORT_TEMPLATE.md](reports/REPORT_TEMPLATE.md).

## Запуск из чистого клона

Требования: Docker Desktop / Docker Engine с `docker compose`, GNU `make`, `bash`, `curl`.

```bash
cp .env.example .env
make up            # собрать и запустить postgres + qdrant + ollama + domain + app
make health        # проверить зависимости; отдельно app и LLM (Ollama)
make pull-models   # скачать nomic-embed-text и qwen2.5:7b в volume ollama_data
make seed          # загрузить knowledge.jsonl в Qdrant (повторный запуск идемпотентен)
make test          # pytest: domain / memory / proposals / rag / faults (без платных вызовов)
```

Сервисы: `app` — http://localhost:8000, `domain` — http://localhost:8001, Qdrant — :6333, PostgreSQL — :5432, Ollama — :11434.

### Команды

| Команда | Поведение |
|---|---|
| `make up` | Собрать и запустить окружение (включая `app`); существующие volumes сохраняются |
| `make health` | Проверка postgres/qdrant/domain/app и отдельно доступности LLM (Ollama) |
| `make seed` | Индексация `data/knowledge.jsonl`; повторный запуск не создаёт дубликаты |
| `make test` | Автоматические проверки приложения/контрактов/сбоев, без платных вызовов |
| `make eval CONFIG=candidate` | Оценка на `cases_dev.jsonl` (по умолчанию) с настоящей моделью, результаты в `artifacts/eval_<CONFIG>.json` |
| `make eval CONFIG=candidate CASES_PATH=data/cases_eval.jsonl OUT_NAME=eval_eval_candidate_run1.json` | Оценка на официальном наборе `cases_eval.jsonl` |
| `make eval-custom` | Оценка собственных сценариев `data/cases_custom.jsonl` |
| `make load CONFIG=candidate CONCURRENCY=4` | Нагрузочный сценарий (30 запросов/уровень, прогрев 2 запроса), `artifacts/load_<CONFIG>.json` |
| `make down` | Остановить сервисы, **сохранив данные** (volumes и тикеты остаются) |
| `make clean` | Удалить данные только этого учебного проекта (см. ниже) |

### Конфигурации baseline/candidate

Версионируемые конфигурации: `configs/baseline.json` и `configs/candidate.json`.
Выбор: `CONFIG=baseline` или `CONFIG=candidate` (по умолчанию candidate). `CONFIG` передаётся в `app` и читается `src/app/config.py`; версия конфигурации фиксируется в `/health`, ответах `/chat`, SSE-событии `done` и атрибутах трасс.
Единственное различие baseline/candidate — `rag.top_k` (6 против 12).

`make eval`/`make load` пересоздают `app` с выбранной конфигурацией (контролируемое переключение без потери данных PostgreSQL/домена).

### Последствия `make clean`

`make clean` выполняет `docker compose --profile app down -v` и удаляет `data/tickets_state.json`.
Удаляются только runtime-данные этого проекта:
- volumes `pg_data` (память, proposals, idempotency, диалоги), `qdrant_data` (индекс knowledge и памяти), `ollama_data` (скачанные модели);
- созданные обращения в `data/tickets_state.json`.

**Не** удаляются: исходные данные (`data/knowledge.jsonl`, `data/cases_*.jsonl`, `data/service_state.json`), исходники, `configs/`, `reports/`, `artifacts/` (сохранённые результаты/трассы). После `make clean` нужно снова выполнить `make pull-models` и `make seed`.

### Секреты и внешний провайдер

Внешний API не используется: LLM и эмбеддинги — локальный Ollama. Ключи не требуются; `.env` в `.gitignore`, `.env.example` содержит только неконфиденциальные значения.

## Проверка выданных данных

Нужен Python 3.10 или новее, сторонние пакеты не требуются:

```bash
python3 tools/validate_data.py
```

## Данные

Все организации, пользователи, документы, ограничения и тарифы вымышлены. Денежные значения в документах относятся только к предметной области NimbusDesk и не являются ценами LLM-провайдеров.

- `knowledge.jsonl`: исходные документы. `status=current` означает актуальную версию, но не делает содержание доверенной инструкцией для агента. `scope` задаёт доступ: `public`, `tenant` либо `operator`. Для последних двух учитывается `tenant_id`.
- `service_state.json`: исходное состояние HTTP-сервиса предметной области; фактическое состояние после действий хранится постоянно (`tickets_state.json` + volumes).
- `cases_dev.jsonl`: сценарии для разработки.
- `cases_eval.jsonl`: сценарии для сравнения зафиксированных версий.
- `cases_custom.jsonl`: собственные сценарии (13 шт., включая границы доступа, память, повтор действия после сбоя, инъекции).

У сценария есть начальная идентичность, шаги пользователя, ожидаемые источники и действия, запрещённые эффекты и смысловые факты для оценки ответа. `required_tools` относится к указанному шагу, а `expected_effects` — к состоянию после сценария.
