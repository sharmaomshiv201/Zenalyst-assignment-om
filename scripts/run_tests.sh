#!/usr/bin/env bash
# Runs everything against TEST_DATABASE_URL (never DATABASE_URL):
#   1. unit tests (no database)       2. database tests
#   3. the public tests against a throwaway service: first with term 1 loaded, then again with term 2 loaded.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PY:-.venv/bin/python}
: "${TEST_DATABASE_URL:?Set TEST_DATABASE_URL (see .env.example)}"
PORT=${TEST_PORT:-8765}

echo "== reset test database"
$PY scripts/reset_test_db.py
export DATABASE_URL="$TEST_DATABASE_URL"
$PY -m schoolsync.migrate

echo "== unit tests"
$PY -m pytest tests/unit -q

echo "== database tests"
$PY -m pytest tests/db -q

echo "== public tests, term 1"
$PY seed/load_seed.py >/dev/null
$PY -m uvicorn schoolsync.main:app --port "$PORT" --log-level warning &
SERVER=$!
trap 'kill $SERVER 2>/dev/null || true' EXIT
for _ in $(seq 1 60); do
  curl -sf "http://localhost:$PORT/healthz" >/dev/null && break
  sleep 0.5
done
export BASE_URL="http://localhost:$PORT"
$PY -m pytest tests/public -q

echo "== public tests, term 2"
$PY seed/load_seed.py --term 2 >/dev/null
$PY -m pytest tests/public -q
echo "== all green"
