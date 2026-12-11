# SchoolSync. On a machine with only Python 3.11+ and PostgreSQL 16:
#   make setup migrate seed run     starts the service on http://localhost:8000
#   make test                       unit + database tests, then tests/public against the service
# Settings come from the environment, or from a .env file (copy .env.example). Real environment
# variables win over .env.

.PHONY: setup migrate seed seed-term2 run test test-unit test-db test-public lint

PYTHON ?= python3
HOST ?= 127.0.0.1
PORT ?= 8000
ifeq ($(OS),Windows_NT)
  VENV_PY := .venv/Scripts/python.exe
else
  VENV_PY := .venv/bin/python
endif
ENVRUN := $(VENV_PY) scripts/envrun.py

setup:    ## create a virtual environment and install dependencies
	$(PYTHON) -m venv .venv
	$(VENV_PY) -m pip install --quiet --upgrade pip
	$(VENV_PY) -m pip install --quiet -r requirements-dev.txt

migrate:  ## create every table the service needs (works on an empty database)
	$(ENVRUN) python -m alembic upgrade head

seed:     ## load the term 1 raw rows
	$(ENVRUN) python seed/load_seed.py

seed-term2: ## load the term 2 raw rows
	$(ENVRUN) python seed/load_seed.py --term 2

run:      ## start the API on http://localhost:8000 (override with HOST=... PORT=...)
	$(ENVRUN) python -m uvicorn --factory app.main:create_app --host $(HOST) --port $(PORT) --no-access-log

test: test-unit test-db test-public  ## everything

test-unit:   ## the rules, no database
	$(VENV_PY) -m pytest tests/unit -q

test-db:     ## the service in-process against TEST_DATABASE_URL (wiped and migrated each run)
	$(ENVRUN) python -m pytest tests/db -q

test-public: ## tests/public against BASE_URL; starts the service there if nothing is running
	$(ENVRUN) python scripts/public_tests.py -q

lint:        ## ruff (settings in ruff.toml)
	$(VENV_PY) -m ruff check .
