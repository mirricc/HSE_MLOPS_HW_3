SHELL := /bin/bash
COMPOSE := docker compose
CONFIG ?= candidate
CONCURRENCY ?= 4
TOTAL ?= 30
CASES_PATH ?= data/cases_dev.jsonl
OUT_NAME ?=
TRACES_NAME ?=

.PHONY: up down clean health seed test eval load pull-models logs ps app-up

up:
	$(COMPOSE) --profile app up -d --build

down:
	$(COMPOSE) --profile app down

clean:
	$(COMPOSE) --profile app down -v
	rm -f data/tickets_state.json

ps:
	$(COMPOSE) ps

logs:
	$(COMPOSE) logs -f --tail=100

health:
	@echo "== postgres =="
	@$(COMPOSE) exec -T postgres pg_isready -U $${POSTGRES_USER:-nimbus} -d $${POSTGRES_DB:-nimbus}
	@echo "== qdrant =="
	@curl -fsS http://localhost:6333/healthz >/dev/null && echo OK
	@echo "== domain =="
	@curl -fsS http://localhost:8001/health && echo
	@echo "== app =="
	@curl -fsS http://localhost:8000/health && echo
	@echo "== LLM =="
	@curl -fsS http://localhost:11434/api/tags >/dev/null && echo "ollama reachable"

pull-models:
	$(COMPOSE) exec -T ollama ollama pull $${EMBED_MODEL:-nomic-embed-text}
	$(COMPOSE) exec -T ollama ollama pull $${LLM_MODEL:-qwen2.5:3b}

seed:
	$(COMPOSE) --profile app run --rm app python seed.py

app-up:
	$(COMPOSE) --profile app up -d --build app
	
test:
	$(COMPOSE) --profile app up -d app
	@for i in $$(seq 1 90); do curl -fsS http://localhost:8000/health >/dev/null 2>&1 && break; sleep 1; done
	docker compose --profile app run --rm \
	  -v "$(PWD)/tests:/app/tests:ro" \
	  -e APP_URL=http://app:8000 \
	  -e DOMAIN_URL=http://domain:8001 \
	  app sh -c "pip install -q pytest && pytest -q /app/tests"

eval:
	CONFIG=$(CONFIG) $(COMPOSE) --profile app up -d --force-recreate app
	@for i in $$(seq 1 90); do curl -fsS http://localhost:8000/health >/dev/null 2>&1 && break; sleep 1; done
	docker compose --profile app run --rm \
	  -v "$(PWD)/eval:/app/eval:ro" \
	  -v "$(PWD)/artifacts:/app/artifacts" \
	  -e APP_URL=http://app:8000 \
	  -e CONFIG=$(CONFIG) \
	  -e CASES_PATH=$(CASES_PATH) \
	  -e OUT_NAME=$(if $(OUT_NAME),$(OUT_NAME),eval_$(CONFIG).json) \
	  -e TRACES_NAME=$(if $(TRACES_NAME),$(TRACES_NAME),eval_traces_$(CONFIG).json) \
	  app python /app/eval/run_dev.py

eval-custom:
	docker compose --profile app run --rm \
	  -v "$(PWD)/eval:/app/eval:ro" \
	  -v "$(PWD)/data:/app/data:ro" \
	  -v "$(PWD)/artifacts:/app/artifacts" \
	  -e APP_URL=http://app:8000 \
	  app python /app/eval/run_dev.py --custom

load:
	CONFIG=$(CONFIG) $(COMPOSE) --profile app up -d --force-recreate app
	@for i in $$(seq 1 90); do curl -fsS http://localhost:8000/health >/dev/null 2>&1 && break; sleep 1; done
	docker compose --profile app run --rm \
	  -v "$(PWD)/eval:/app/eval:ro" \
	  -v "$(PWD)/artifacts:/app/artifacts" \
	  -e APP_URL=http://app:8000 \
	  -e CONFIG=$(CONFIG) \
	  -e OUT_NAME=$(if $(OUT_NAME),$(OUT_NAME),load_$(CONFIG).json) \
	  app python /app/eval/load_test.py --total $(TOTAL) --concurrency $(CONCURRENCY) --warmup 2