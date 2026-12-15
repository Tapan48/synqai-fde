# Synq AI FDE Take-Home: Build Plan

## Status (15 Dec 2026)

| Part | State |
|---|---|
| 1-7 Setup, schema, auth, /events, /answers, tests (95 passing), scripts | Done |
| 8 Neon: project `synqai-pilot`, rehearsal on branch `migration-rehearsal`, main migrated | Done |
| 9 Vercel: https://synqai-fde.vercel.app, smoke PASS, fixture replay PASS | Done |
| 10 README + OPERATIONS.md | Done |
| 11 Review, video, share repo, submit form | **Yours** (see checklist at the end) |

Not verified here: `docker compose up --build` (the Docker daemon wasn't running on this machine).

---

## 0. Context

**Source:** Gmail, "Fwd: You're through! Synq AI Junior FDE, Hacker Round". Attachments: `Synq AI - FDE Candidate Exercise.md` and `events.jsonl`.
**Deadline:** Fri 18 Dec 2026, 11:59 PM IST. Synq suggests about 4 hours of hands-on work.
**Submit via:** the Google Form linked in the email.

**What we're building:** a Python service for a manufacturer's procurement team. It does two things:
1. It **ingests a messy supplier-document feed** (`POST /events`). The feed has duplicates, out-of-order revisions, withdrawals, two companies with the same IDs and supplier names, and finance-only documents.
2. It **answers "What are the payment terms?"** (`POST /answers`) with exact cited lines. It must refuse to answer confidently when the evidence is missing, hidden, withdrawn or conflicting.

**How it's graded:** correctness on the hard cases comes first, then deployment evidence, tests (including a real concurrency test) and an operations note. In the live round you explain one transaction end to end, debug a failing case and change your own code without AI.

**Decisions so far**

| Topic | Choice |
|---|---|
| Language / framework | Python 3.12, FastAPI, Pydantic v2 |
| DB access / migrations | SQLAlchemy 2.x (Core-style SQL for transparency) + Alembic |
| Driver | psycopg 3 |
| Database | Neon Postgres (prod), Postgres 16 in Docker (local/tests) |
| Hosting | Vercel (Python serverless), plus a Dockerfile to meet "deployable from a container" |
| Tests | pytest + httpx against real Postgres |

---

## Part 1: Project setup (≈20 min)

**Goal:** a clean checkout runs locally against Docker Postgres.

Tasks
1. Save the brief to `docs/brief.md` and the fixture to `fixtures/events.jsonl`. Delete the empty `hi.txt`.
2. `git init`. Add a `.gitignore` covering `.env*` (except `.env.example`), `.secrets/`, `__pycache__`, `.venv`.
3. Add a pinned `requirements.txt`: fastapi, uvicorn, sqlalchemy, alembic, psycopg[binary], pydantic, httpx, pytest.
4. Add `docker-compose.yml` with `db` (postgres:16) and `app` (built from the Dockerfile).
5. Add a `Dockerfile`: python:3.12-slim, install requirements, run `uvicorn app.main:app`.
6. Add `.env.example` with `DATABASE_URL`, `DATABASE_URL_DIRECT` and `AUTH_TOKENS_JSON`. Placeholders only.

Folder layout
```
synqai/
├── plan.md  README.md  OPERATIONS.md
├── docs/brief.md  docs/evidence/
├── fixtures/events.jsonl  fixtures/concurrency_*.jsonl
├── app/  config.py db.py auth.py schemas.py ingest.py answers.py main.py
├── api/index.py            # Vercel entrypoint
├── migrations/  env.py  versions/0001_initial.py
├── scripts/ gen_credentials.py replay.py smoke.py
├── tests/  conftest.py test_ingest.py test_answers.py test_isolation.py test_concurrency.py test_fixture_replay.py
├── Dockerfile  docker-compose.yml  vercel.json  alembic.ini  requirements.txt  .env.example
```

**Done when:** `docker compose up -d db` starts and `uvicorn app.main:app` serves `/healthz`.

---

## Part 2: Database schema and migrations (≈25 min)

**Goal:** versioned SQL migrations that let the database itself enforce the rules wherever possible.

Tables (`migrations/versions/0001_initial.py`)

| Table | Key | Purpose |
|---|---|---|
| `events` | PK `(company, event_id)` | Append-only log of every accepted event: `document_id`, `revision`, `operation`, business fields, `canonical_payload jsonb`, `result_status`, `received_at`. Detects retries and changed-payload 409s. |
| `document_revisions` | PK `(company, document_id, revision)` | The first business content seen for each revision. Detects `duplicate_revision` and conflicting revisions, **even when the revision is stale**. |
| `documents` | PK `(company, document_id)` | Current state: `current_revision`, `is_withdrawn`, `supplier`, `supplier_norm`, `visibility`, `excerpt`, `updated_at`. Index on `(company, supplier_norm)`. |

Constraints: `revision > 0`; `operation IN ('upsert','withdraw')`; `visibility IN ('operations','finance')`; if `upsert`, then supplier, visibility and excerpt are NOT NULL.

**Done when:** `alembic upgrade head`, then `downgrade base`, then `upgrade head` runs cleanly on local Postgres.

---

## Part 3: Authentication and identities (≈20 min)

**Goal:** the server derives company and role from the credential alone.

1. `scripts/gen_credentials.py` creates 6 identities:
   - feeds: `alder_feed` → Alder, `birch_feed` → Birch
   - readers: `alder_ops`, `alder_finance`, `birch_ops`, `birch_finance`
   - It writes the plaintext tokens to `.secrets/demo_tokens.env` (gitignored).
   - It prints `AUTH_TOKENS_JSON` = `{sha256(token): {identity, company, role, scope}}`. Only hashes reach the server's environment.
2. `app/auth.py` provides two FastAPI dependencies, `require_feed` and `require_reader`:
   - missing or unknown bearer token → **401**
   - wrong role → **403**
   - The token comparison runs in constant time.
3. Logging never includes tokens, excerpts or other companies' data. Logs carry identity, event_id and status only.

**Done when:** each of the 6 tokens resolves to the right principal, and a reader is refused on `/events` with 403.

---

## Part 4: `POST /events` ingestion (≈60 min, the core)

**Goal:** apply each event in one atomic transaction that is safe under concurrency.

### 4a. Validation (`app/schemas.py`)
- Pydantic with `extra="forbid"` and strict types:
  - `event_id` and `document_id` are non-empty strings
  - `revision` is a strict positive int (bools and strings rejected)
  - `operation` is `upsert` or `withdraw`
- An `upsert` requires `supplier`, `visibility` and `excerpt`. A `withdraw` must not have them.
- A `company` field in the body, or any unknown field, is rejected.
- Malformed input returns **422** before the database is touched.

### 4b. Transaction algorithm (`app/ingest.py`)
```
BEGIN
 1. pg_advisory_xact_lock(hashtextextended(company || '/' || document_id, 0))
    -- transaction-scoped: works through Neon's pooled (PgBouncer) endpoint
 2. INSERT INTO events ... ON CONFLICT (company, event_id) DO NOTHING RETURNING
    - already exists + same canonical payload    -> ROLLBACK, return 200 {status: "retry", original result}
    - already exists + different payload         -> ROLLBACK, 409
 3. INSERT INTO document_revisions ... ON CONFLICT DO NOTHING
    - existing row, different business fields    -> ROLLBACK, 409 (even if stale)
    - existing row, same business fields         -> status = duplicate_revision
 4. SELECT documents ... FOR UPDATE
    - no row or revision > current               -> upsert/withdraw document, status = applied
    - revision <= current                        -> status = stale (document untouched)
 5. UPDATE events SET result_status = status
COMMIT -> 200 {status, event_id, document_id, revision}
```
- Canonical payload: `json.dumps(event, sort_keys=True, separators=(",", ":"))`, so key order doesn't matter.
- A withdrawal sets `is_withdrawn = true` and `current_revision = N`. That marker blocks older revisions, and a later higher `upsert` restores the document.
- Any DB exception rolls back the whole transaction, so the caller can safely retry.

### 4c. Expected fixture outcomes

| # | Feed | Event | Expected |
|---|---|---|---|
| 1 | alder | evt-001 terms-01 r1 | applied |
| 2 | birch | evt-001 terms-01 r1 | applied (separate company) |
| 3 | alder | evt-002 terms-01 r3 finance | applied |
| 4 | alder | evt-003 terms-01 r2 | stale |
| 5 | alder | evt-002 again | retry |
| 6 | alder | evt-004 terms-01 r2 (same as evt-003) | duplicate_revision |
| 7 | alder | evt-005 terms-02 r1 | applied |
| 8 | alder | evt-006 terms-03 r4 withdraw | applied |
| 9 | alder | evt-007 terms-03 r3 | stale (withdraw marker wins) |
| 10 | alder | evt-008 terms-04 | applied |
| 11 | alder | evt-009 terms-05 finance | applied |
| 12 | alder | evt-010 terms-01 r2, different excerpt | **409** |

**Done when:** a replay against local Postgres produces exactly this table.

---

## Part 5: `POST /answers` (≈35 min)

**Goal:** a deterministic, evidence-based answer that is conservative when it should be.

1. Request body `{supplier, question}`, with extra fields forbidden. The question must equal `what are the payment terms?` after trim and lowercase. Anything else gets **422**, documented.
2. The query reads only `documents`, i.e. the latest state:
   - `company = principal.company`
   - `supplier_norm = lower(trim(:supplier))`
   - `NOT is_withdrawn`
   - visibility in the reader's scope (finance sees both; operations sees only `operations`)

   Older revisions are never consulted, so falling back to a hidden or withdrawn document's history is impossible.
3. Split each excerpt into lines and match `^Payment terms: net ([1-9]\d*) days\.$`.
4. Response, always 200 with the same shape `{status, net_days, citations[]}`. Each citation is `{document_id, revision, line}`.
   - no supporting lines → `insufficient_evidence` (also for an unknown supplier or evidence the reader can't see)
   - all values equal → `answered` with `net_days`
   - values differ → `conflicting_evidence`, `net_days: null`, all citations

Expected answers after the fixture replay

| Reader | Supplier | Expected |
|---|---|---|
| alder_ops | Kite Bearings | answered, 30 (terms-02 r1 only; terms-01 r3 is finance-only) |
| alder_finance | Kite Bearings | conflicting_evidence (45 vs 30) |
| birch_ops / birch_finance | Kite Bearings | answered, 90 |
| alder_* | Finch Metals | insufficient_evidence (withdrawn) |
| alder_* | Cedar Components | insufficient_evidence (no valid line) |
| alder_ops | Wren Plastics | insufficient_evidence (same shape as unknown supplier) |
| alder_finance | Wren Plastics | answered, 75 |
| birch_* | Wren / Finch / Cedar | insufficient_evidence |

**Done when:** every row above matches through curl.

---

## Part 6: Tests (≈45 min)

**Goal:** executable proof against **real Postgres**, with no in-memory mocks.

- `conftest.py` gives each test a fresh database: truncate the tables, migrate with Alembic, generate test tokens.
- `test_ingest.py`:
  - higher-revision withdraw, then a stale upsert → still withdrawn; a higher upsert afterwards restores the document
  - retry with reordered keys → `retry`; same id with changed payload → 409
  - duplicate revision; a conflicting revision that is already stale → 409
  - malformed bodies (missing fields, `revision: 0`, `"1"`, `true`, extra `company` field, withdraw with excerpt) → 4xx with no state change
- `test_answers.py`: the line regex edge cases (`net 0 days`, missing period, embedded mid-line), case and whitespace in the question and supplier name, the answered, conflicting and insufficient cases.
- `test_isolation.py`:
  - a Birch reader never sees Alder data
  - an ops reader never sees finance evidence
  - a reader gets 403 on `/events` and a feed gets 403 on `/answers`
  - the same event_id in both companies stays independent
- `test_concurrency.py` starts uvicorn as a subprocess and fires requests from a `ThreadPoolExecutor`, so each request uses a separate pooled connection:
  - 20 shuffled revisions of one document → final `current_revision = 20`
  - 10 identical events → exactly 1 `applied` and 9 `retry`
  - 10 new IDs with the same revision and fields → 1 `applied` and 9 `duplicate_revision`
  - 10 conflicting bodies for the same revision → exactly 1 success and 9 × 409
  - The test prints the actual statuses and final rows as evidence.
- `test_fixture_replay.py` asserts the Part 4c table and the Part 5 answer table.

**Done when:** `pytest -v` is all green locally, and the output is saved to `docs/evidence/tests.txt`.

---

## Part 7: Scripts (≈15 min)

- `scripts/replay.py --base-url URL --tokens .secrets/demo_tokens.env fixtures/events.jsonl` sends each line's `event` with its feed's token, prints `line# feed event_id → HTTP status`, continues past expected errors and exits 0 when everything matches the expected table.
- `scripts/smoke.py --base-url URL` calls `/readyz` (runs `SELECT 1` on Neon and reports the Alembic version), then one `/answers` call, and prints PASS or FAIL.
- `/healthz` reports the process is alive. `/readyz` reports the DB is reachable and migrated to head.

---

## Part 8: Neon deployment (≈25 min)

1. Create the Neon project `synqai-pilot` (Neon MCP or the console). Record two URLs:
   - **pooled** (`-pooler` host): used by the app
   - **direct**: used by Alembic
2. **Migration rehearsal:** create the branch `migration-rehearsal` and run `alembic upgrade head`, then `downgrade -1`, then `upgrade head` against it. Capture the output to `docs/evidence/migration_rehearsal.txt`, then delete the branch.
3. Run `alembic upgrade head` on the main branch using the direct URL.
4. Connection choices, documented in the README:
   - The app uses the pooled endpoint, SQLAlchemy `NullPool` (suited to serverless) and psycopg `prepare_threshold=None` (PgBouncer transaction mode).
   - The transaction design **does not depend on session state**: only `pg_advisory_xact_lock` and row locks, both released at COMMIT.
   - Migrations use the direct URL because DDL and Alembic's version table need a real session.

---

## Part 9: Vercel deployment (≈25 min)

1. `api/index.py` exports `app`. `vercel.json` routes every path to it.
2. Vercel env vars are `DATABASE_URL` (pooled) and `AUTH_TOKENS_JSON` (hashes only), set as Sensitive.
3. Deploy (Vercel MCP or `vercel --prod`).
4. Run `scripts/smoke.py` and `scripts/replay.py` against the Vercel URL on a fresh Neon DB. Save the output to `docs/evidence/` with tokens redacted.
5. Fallback if Vercel is down or the demo is offline: `docker compose up`. The same image and the same commands work locally.

**Done when:** the smoke check passes on Vercel and the replay statuses match local.

---

## Part 10: Documentation (≈30 min)

**README.md**
- what the service does
- architecture diagram (request → auth → validation → transaction → tables)
- local setup commands
- credential generation and how secrets are supplied
- fixture replay command and test command
- Neon and Vercel deploy steps
- direct vs pooled connections
- curl examples for every status
- how to stop a bad release

**OPERATIONS.md** (short)
- **Readiness:** `/readyz` and the smoke script.
- **Repeated errors after a deploy:** Vercel logs filtered by status, `SELECT result_status, count(*) FROM events GROUP BY 1`, comparing against the previous deployment.
- **Stopping a bad release without losing data:** Vercel instant rollback to the previous deployment. Migrations are additive (expand/contract), so the old code runs on the new schema, and `events` is append-only, so newly ingested records survive.
- **Helping the customer verify an answer:** citation → `documents` and `document_revisions` row → original `events` row and when it was received.
- **Known gaps and next priority.** Example gaps: token rotation, rate limiting, observability.
- **One implementation decision:** advisory xact lock per document, chosen over SERIALIZABLE plus retry loops, and why.
- **One test that would catch my own mistake:** a conflicting revision that is already stale must still return 409.
- **AI disclosure notes**, to use in the video.

---

## Part 11: Final review and submission (≈20 min, partly yours)

- [ ] Fresh clone → follow the README word for word → tests pass
- [ ] `git grep` finds no secrets, and the evidence files are redacted
- [ ] Every brief requirement is checked off against `docs/brief.md`
- [ ] **You:** walk through one `/events` transaction aloud (live-round practice)
- [ ] **You:** record the short video on where AI helped and what you checked yourself
- [ ] **You:** push to a private GitHub repo and share it with Synq, or create a source archive
- [ ] **You:** submit the Google Form before Fri 18 Dec, 11:59 PM IST (optionally follow Synq on LinkedIn for bonus points)

---

## Timeline

| Day | Parts |
|---|---|
| Tue 15 Dec | 1, 2, 3, 4 (core ingestion working locally) |
| Wed 16 Dec | 5, 6, 7 (answers, full test suite, scripts) |
| Thu 17 Dec | 8, 9, 10 (Neon, Vercel, docs) |
| Fri 18 Dec | 11 (review, video, submit early) |

## End-to-end verification
1. `docker compose up -d db && alembic upgrade head && pytest -v` → all green, including concurrency.
2. `python scripts/replay.py --base-url http://localhost:8000 fixtures/events.jsonl` → matches the Part 4c table. Curl results match the Part 5 table.
3. The migration rehearsal on the Neon branch is captured, then `scripts/smoke.py` and `scripts/replay.py` pass against the Vercel URL.
