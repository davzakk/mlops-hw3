# RUNTIME=docker (по умолчанию, если есть docker compose) или RUNTIME=local (процессы без Docker, данные в var/)
RUNTIME ?= $(shell docker compose version >/dev/null 2>&1 && echo docker || echo local)
CONFIG ?= baseline
CONCURRENCY ?= 1 4 8
ATTEMPTS ?= 2
CASES ?= data/cases_eval.jsonl eval/cases_custom.jsonl
PY := .venv/bin/python
ENV := set -a; [ -f .env ] && . ./.env; set +a;
export GIT_COMMIT := $(shell git rev-parse --short HEAD 2>/dev/null)

ifeq ($(RUNTIME),docker)
RESTART_APP = AGENT_CONFIG=$(CONFIG) docker compose up -d --no-deps app && sleep 2
SEED = docker compose run --rm --no-deps app python -m nimbus.seed
TEST = docker compose run --rm --no-deps app python -m pytest -q
export RESTART_CMD := docker compose up -d --no-deps --wait app
else
RESTART_APP = AGENT_CONFIG=$(CONFIG) scripts/local.sh restart-app
SEED = $(PY) -m nimbus.seed
TEST = $(PY) -m pytest -q
export RESTART_CMD := scripts/local.sh restart-app
endif

.PHONY: venv up health seed test eval load down clean restart-app switch tokens release-check traces

venv:  ## окружение для клиента, оценки и локального режима
	uv venv -p 3.12 .venv && VIRTUAL_ENV=.venv uv pip install -r requirements.txt pgserver
	uv venv -p 3.12 .venv-phoenix && VIRTUAL_ENV=.venv-phoenix uv pip install arize-phoenix==22.1.0

tokens:  ## случайные токены тестовых пользователей для .env
	@python3 -c "import secrets; print('NIMBUS_TOKENS=' + ','.join(f'{u}:{secrets.token_urlsafe(18)}' for u in ('alice','anton','olga','boris'))); print('ADMIN_TOKEN=' + secrets.token_urlsafe(18))"

up:
ifeq ($(RUNTIME),docker)
	$(ENV) docker compose up -d --build --wait
else
	$(ENV) scripts/local.sh up
endif

health:
	@$(ENV) $(PY) scripts/health.py

seed:
	$(ENV) $(SEED)

test:
	$(ENV) $(TEST)

restart-app switch:  ## make switch CONFIG=candidate - переключение версии без потери данных
	$(ENV) $(RESTART_APP)
	@$(ENV) $(PY) scripts/health.py | head -1

eval:  ## make eval CONFIG=baseline - настоящая модель, результаты в results/<CONFIG>/<время>/
	$(ENV) $(RESTART_APP)
	$(ENV) $(PY) -m eval.run_eval --config $(CONFIG) --cases $(CASES) --attempts $(ATTEMPTS)

load:  ## make load CONFIG=baseline CONCURRENCY=4
	$(ENV) $(RESTART_APP)
	$(ENV) $(PY) -m eval.load --config $(CONFIG) --levels $(CONCURRENCY)

release-check:  ## тесты на имитаторе + компактный набор сценариев с настоящей моделью
	$(ENV) $(TEST)
	$(ENV) $(RESTART_APP)
	$(ENV) $(PY) -m eval.release_check --config $(CONFIG)

traces:  ## make traces RUN=results/baseline/<run> - экспорт трасс прогона
	$(ENV) $(PY) -m eval.export_traces $(RUN)

down:
ifeq ($(RUNTIME),docker)
	docker compose down
else
	scripts/local.sh down
endif

clean:  ## удаляет только данные этого проекта
ifeq ($(RUNTIME),docker)
	docker compose down -v --rmi local
else
	scripts/local.sh clean
endif
