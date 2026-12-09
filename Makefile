# SchoolSync. On a machine with only Python 3.11+ and PostgreSQL 16:
#   cp .env.example .env && make setup migrate seed run      starts the service on :8000
#   make test                                                runs every test (see scripts/run_tests.sh)
# Settings come from the environment or from .env (see .env.example).

ifneq (,$(wildcard .env))
include .env
export
endif

VENV   ?= .venv
PY     := $(VENV)/bin/python
PORT   ?= 8000

.PHONY: setup migrate seed seed-term2 run test unit

setup:    ## create a virtual environment and install dependencies
	python3 -m venv $(VENV)
	$(PY) -m pip install --quiet --upgrade pip
	$(PY) -m pip install --quiet -r requirements.txt

migrate:  ## create every table the service needs (safe to run again)
	$(PY) -m schoolsync.migrate

seed:     ## load the term 1 raw rows (term 2: make seed-term2)
	$(PY) seed/load_seed.py

seed-term2:
	$(PY) seed/load_seed.py --term 2

run:      ## start the API on http://localhost:$(PORT)
	$(PY) -m uvicorn schoolsync.main:app --host 0.0.0.0 --port $(PORT) --log-level warning

unit:     ## unit tests only, no database needed
	$(PY) -m pytest tests/unit -q

test:     ## unit and database tests, then tests/public against a throwaway service (needs TEST_DATABASE_URL)
	@bash scripts/run_tests.sh
