# Synq AI: payment-terms evidence service (FDE exercise)

A small Python service for a manufacturer's procurement pilot. It ingests a messy supplier-document
feed and answers **"What are the payment terms?"** for a supplier, quoting the exact line it relied
on. When answering confidently would be wrong, it says so instead.

- `POST /events`: one feed event per request (feed credentials only).
- `POST /answers`: `{"supplier": "...", "question": "What are the payment terms?"}` (reader credentials only).
- `GET /healthz` (process up) and `GET /readyz` (database reachable and migrated).

**Stack:** Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2 (Core, plain SQL), Alembic, psycopg 3, Postgres (Neon in the cloud).
**Deployed:** Vercel (iad1) + Neon (aws-us-east-1). The same code also runs as a container (`Dockerfile`, `docker-compose.yml`).

---

## How one event is processed

```
POST /events  (Bearer token)
  │
  ├─ auth: sha256(token) → {identity, company, role}   401 unknown token / 403 reader token
  ├─ strict JSON validation (Pydantic)                   422, nothing touches the database
  │
  └─ ONE transaction ───────────────────────────────────────────────────────────────
       1. pg_advisory_xact_lock(company/document_id)      serialises writers of one document
       2. events[company, event_id] exists?                same payload → "retry" (not re-applied)
                                                           different    → 409 event_id_reused
       3. document_revisions[company, doc, revision]?      same content → "duplicate_revision"
                                                           different    → 409 revision_conflict (even if stale)
       4. documents.current_revision                       higher → "applied" (document replaced / withdrawn)
                                                           lower or equal → "stale" (document untouched)
       5. INSERT events (PK guards cross-document races)
     COMMIT  (any error → ROLLBACK → caller can simply retry)
```

| Table | Key | Role |
|---|---|---|
| `events` | (company, event_id) | Append-only log of accepted events with the canonical payload (jsonb, so key order is irrelevant) and the outcome. |
| `document_revisions` | (company, document_id, revision) | First content seen per revision. This is how a conflicting revision is caught **even after it went stale**. |
| `documents` | (company, document_id) | Current state. A withdrawal keeps the row with `is_withdrawn = true`, so late-arriving older revisions stay stale. |

`POST /answers` reads **only** `documents` (current revision per document), filtered by the reader's company and
visibility (`operations` sees operations, `finance` sees both) and excluding withdrawn documents. History is never
consulted, so a withdrawn or newly-restricted document cannot leak evidence through an older revision.
A line supports an answer only if the **whole line** is `Payment terms: net N days.` (N a positive integer without
leading zeros). All lines agree → `answered` + `net_days`; none → `insufficient_evidence`; they disagree →
`conflicting_evidence` with citations and `net_days: null`. An unknown supplier and evidence the reader can't see get
the same response, so the response never reveals that restricted documents exist.

Status codes: successful events → `200` with `status` ∈ `applied | stale | retry | duplicate_revision`;
conflicts → `409`; malformed → `422`; body > 64 KiB → `413`; no/unknown token → `401`; wrong role → `403`;
database unavailable → `503` with `"retryable": true`. Unsupported question → `422 unsupported_question`.

---

## Run it locally (from a clean checkout)

Prerequisites: Python 3.12 and a Postgres (local install **or** Docker).

```bash
# 1. dependencies (pinned in requirements*.txt)
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt
#   (or: python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt)

# 2. demo credentials -> .secrets/ (gitignored). Tokens are never printed.
.venv/bin/python scripts/gen_credentials.py

# 3. database + migrations
createdb synqai_dev && createdb synqai_test
DATABASE_URL_DIRECT=postgresql://localhost/synqai_dev .venv/bin/alembic upgrade head

# 4. run the API on :8000
DATABASE_URL=postgresql://localhost/synqai_dev \
AUTH_TOKENS_JSON="$(cat .secrets/auth_tokens.json)" \
.venv/bin/uvicorn app.main:app --port 8000
```

The `Makefile` wraps the same commands: `make setup creds dbs migrate run`.

**With Docker instead** (Postgres on host port 5433):

```bash
python3 scripts/gen_credentials.py
export AUTH_TOKENS_JSON="$(cat .secrets/auth_tokens.json)"
docker compose up --build          # db → migrate (alembic upgrade head) → app on :8000
```

### Fixture replay

```bash
# fresh database: replays fixtures/events.jsonl one line per request and asserts every
# status plus the answer table in fixtures/events.expected.json (exit 1 on any mismatch)
.venv/bin/python scripts/replay.py --base-url http://localhost:8000 --check

# any later run: same replay without assertions; continues past the expected 409
.venv/bin/python scripts/replay.py --base-url http://localhost:8000
```

Expected on a fresh database: `applied, applied, applied, stale, retry, duplicate_revision, applied, applied, stale,
applied, applied, 409`. On later runs every line is `retry` except the intentional `409`.

### Tests

```bash
.venv/bin/pytest -v                                  # 95 tests, real Postgres (TEST_DATABASE_URL, default synqai_test)
.venv/bin/pytest -s -v tests/test_concurrency.py     # prints the race statuses and final rows
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5433/synqai_test .venv/bin/pytest   # docker compose DB
```

| File | Covers |
|---|---|
| `tests/test_ingest.py` | withdraw → stale update → restore; retries with reordered keys; changed payload 409; duplicate revisions; conflicting revisions 409 **even when stale**; 21 malformed bodies → 4xx with no state change; DB error mid-transaction → 503, nothing persisted, retry succeeds |
| `tests/test_answers.py` | line-matching edge cases; latest-revision-only; no fallback after withdrawal or restriction; per-document replacement; conflicts; supplier/question normalisation |
| `tests/test_isolation.py` | wrong company, wrong role (reader → /events 403, feed → /answers 403), missing/bad tokens, `company` field rejected |
| `tests/test_concurrency.py` | **real concurrency**: a uvicorn subprocess with one Postgres connection per request, 20 threads released by a barrier: shuffled revisions keep the highest; identical retries apply once; duplicate revisions; conflicting revisions (1 winner, 19×409); same event_id on different documents; withdrawal racing older upserts |
| `tests/test_fixture_replay.py` | the supplied fixture end to end, plus a second replay |

Evidence of runs: `docs/evidence/tests.txt`, `docs/evidence/concurrency.txt` (local Postgres 18) and
`docs/evidence/concurrency_neon_pooled.txt` (the same race tests against **Neon through the pooled endpoint**).

---

## Deployment (Neon + Vercel)

| Setting | Where | Value |
|---|---|---|
| `DATABASE_URL` | Vercel env (sensitive) | Neon **pooled** connection string (`-pooler` host) |
| `AUTH_TOKENS_JSON` | Vercel env (sensitive) | contents of `.secrets/auth_tokens.json` (sha256 hashes only) |
| `DATABASE_URL_DIRECT` | your shell / CI only | Neon **direct** connection string, used by Alembic |

Secrets are never committed: `.env`, `.env.*` and `.secrets/` are gitignored, the repo contains only
`.env.example` placeholders, the server stores only token hashes, and logs carry identifiers and outcomes, never
tokens, excerpts or supplier names.

**Which connection does what, and why**

- **App → pooled endpoint.** Serverless functions open many short-lived connections; Neon's PgBouncer pooler
  (transaction mode) absorbs them. The app uses SQLAlchemy `NullPool` on Vercel (no idle connections left in frozen
  functions) and psycopg `prepare_threshold=None` (PgBouncer transaction mode can't keep prepared statements).
- **The transaction design does not depend on session state.** The only locks are `pg_advisory_xact_lock` and
  `SELECT … FOR UPDATE`, both released at COMMIT/ROLLBACK; there are no `SET`s, temp tables, session advisory
  locks or `LISTEN`. That is what makes it correct behind a transaction pooler, and the race tests were run
  through Neon's pooler to prove it (`docs/evidence/concurrency_neon_pooled.txt`).
- **Migrations → direct endpoint.** DDL and Alembic's version bookkeeping belong on a real session, not
  multiplexed through PgBouncer.

**Steps used**

```bash
# 1. Neon project "synqai-pilot" (aws-us-east-1, PG 17), database "synqai", branch "main".
# 2. Migration rehearsal on a disposable branch "migration-rehearsal" (direct endpoint):
REHEARSAL_DATABASE_URL_DIRECT='postgresql://…@ep-…(branch, direct)…' scripts/migration_rehearsal.sh
#    upgrade → probe write → constraint check → downgrade → upgrade   (docs/evidence/migration_rehearsal.txt)
# 3. Migrate main:
DATABASE_URL_DIRECT='postgresql://…(main, direct)…' .venv/bin/alembic upgrade head
# 4. Vercel project "synqai-fde" linked to this repo; framework FastAPI (entrypoint app/main.py), region iad1
#    (same AWS region as Neon); env vars as in the table above. Every push to main deploys.
# 5. Smoke check (read-only) and replay against the deployment:
.venv/bin/python scripts/smoke.py  --base-url https://synqai-fde.vercel.app
.venv/bin/python scripts/replay.py --base-url https://synqai-fde.vercel.app --check
```

`/readyz` runs `SELECT 1`, reads `alembic_version` and reports the database name, so a passing smoke check proves
the deployed function reads Neon and that the schema matches this build.

### Demo access

Demo tokens are shared privately (not in this repo). With a token:

```bash
BASE=https://synqai-fde.vercel.app
curl -s $BASE/readyz
curl -s -X POST $BASE/answers -H "Authorization: Bearer $ALDER_OPS_TOKEN" \
     -H 'content-type: application/json' \
     -d '{"supplier":"Kite Bearings","question":"What are the payment terms?"}'
# {"status":"answered","net_days":30,"citations":[{"document_id":"terms-02","revision":1,"line":"Payment terms: net 30 days."}]}
curl -s -X POST $BASE/events -H "Authorization: Bearer $ALDER_FEED_TOKEN" \
     -H 'content-type: application/json' \
     -d '{"event_id":"evt-100","document_id":"terms-09","revision":1,"operation":"withdraw"}'
# {"status":"applied","event_id":"evt-100","document_id":"terms-09","revision":1}
```

**Fallback if the demo is offline:** `docker compose up --build`, then run the same `replay.py` / `smoke.py` /
curl commands against `http://localhost:8000`. Nothing in the code is Vercel-specific.

### Stopping a bad release without losing newly ingested records

1. **Roll back the code, not the data:** Vercel → Deployments → previous deployment → *Instant Rollback* (or
   `vercel rollback`). This only swaps which code serves traffic. The database and every event ingested in the meantime
   stay untouched.
2. Migrations are **additive (expand → migrate → contract)**: a release only adds columns/tables that the previous
   release ignores; anything is dropped one release later. So the previous code keeps working on the newer schema,
   and rollback never needs `alembic downgrade` (which could drop data). Downgrades exist for rehearsal branches.
3. `events` is append-only, so whatever the bad release accepted is still auditable and can be re-derived.
4. If the feed must pause, revoke only the feed token (remove its hash from `AUTH_TOKENS_JSON` and redeploy). Callers
   get 401, retry later, and retries are idempotent.

---

## Repository layout

```
app/            config.py · db.py · auth.py · schemas.py · ingest.py · answers.py · main.py
migrations/     Alembic env + versions/0001_initial.py (plain SQL)
scripts/        gen_credentials.py · replay.py · smoke.py · migration_rehearsal.sh
tests/          real-Postgres tests (see table above)
fixtures/       events.jsonl (supplied) · events.expected.json
docs/           brief.md · evidence/
OPERATIONS.md   operations note
plan.md         build plan
```

## Evidence index

| File | What it shows |
|---|---|
| `docs/evidence/smoke_vercel.txt` | read-only smoke check against the Vercel deployment (proves it reads Neon) |
| `docs/evidence/replay_vercel_neon.txt` | fixture replay with assertions on the live deployment + a second replay + final rows read from Neon |
| `docs/evidence/migration_rehearsal.txt` | upgrade / probe / constraint / downgrade / upgrade on the disposable Neon branch `migration-rehearsal` |
| `docs/evidence/tests.txt` | full `pytest -v` run (95 tests) on local Postgres |
| `docs/evidence/concurrency.txt` | race tests with printed statuses and final rows (local Postgres) |
| `docs/evidence/concurrency_neon_pooled.txt` | the same race tests against Neon **through the pooled endpoint** |
