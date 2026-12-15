# Convenience targets. Every target is a plain command you can also run by hand.
PY ?= .venv/bin/python
DEV_DB ?= postgresql://localhost/synqai_dev
BASE_URL ?= http://localhost:8000

.PHONY: setup creds dbs migrate run test test-concurrency replay replay-fresh smoke

setup:            ## create venv and install pinned deps
	uv venv --python 3.12 .venv || python3.12 -m venv .venv
	uv pip install --python $(PY) -r requirements-dev.txt || $(PY) -m pip install -r requirements-dev.txt

creds:            ## generate demo tokens into .secrets/
	$(PY) scripts/gen_credentials.py

dbs:              ## create local dev + test databases (local Postgres)
	-createdb synqai_dev
	-createdb synqai_test

migrate:          ## apply migrations to the dev database
	DATABASE_URL_DIRECT=$(DEV_DB) .venv/bin/alembic upgrade head

run:              ## run the API locally on :8000
	DATABASE_URL=$(DEV_DB) AUTH_TOKENS_JSON="$$(cat .secrets/auth_tokens.json)" .venv/bin/uvicorn app.main:app --port 8000

test:             ## full test suite against real Postgres (TEST_DATABASE_URL)
	.venv/bin/pytest -v

test-concurrency: ## concurrency tests with printed statuses
	.venv/bin/pytest -s -v tests/test_concurrency.py

replay:           ## replay fixtures/events.jsonl (any database state)
	$(PY) scripts/replay.py --base-url $(BASE_URL)

replay-fresh:     ## replay and assert expected results (fresh database only)
	$(PY) scripts/replay.py --base-url $(BASE_URL) --check

smoke:            ## read-only smoke check of a running deployment
	$(PY) scripts/smoke.py --base-url $(BASE_URL)
