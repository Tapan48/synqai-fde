# Operations note: payment-terms pilot

Audience: whoever runs the pilot day to day (FDE on call, customer IT contact).
Deployment: Vercel project `synqai-fde` (iad1) → Neon project `synqai-pilot` (aws-us-east-1), database `synqai`.

## 1. Is it ready?

| Check | Command | Healthy looks like |
|---|---|---|
| Process up | `curl -s $BASE/healthz` | `{"status":"ok"}` |
| Database reachable **and** schema matches this build | `curl -s $BASE/readyz` | `200 {"status":"ready","database":"synqai","schema_version":"0001",…}`. A `503` means the DB is unreachable or a migration is missing. |
| End to end, read-only | `python scripts/smoke.py --base-url $BASE` | `SMOKE PASS` (checks health, readiness, 401, 403 and a real answer query) |

Run the smoke check after every deploy and after every migration. It writes nothing, so it is safe in production.

## 2. Repeated errors after a deploy: how to diagnose

1. **Which status?** Vercel → project → Logs, filter by status code. Application logs are one line per request:
   `event company=alder feed=alder_feed event_id=… document_id=… revision=… status=applied`. They contain no tokens,
   excerpts or supplier names, so they are safe to share with the customer.
2. **Read the status:**
   - `503 database_unavailable`: Neon is unreachable or the pooled URL is wrong. Check `/readyz`, the Neon console
     (compute suspended or over quota?) and `DATABASE_URL` in Vercel. Callers can retry safely.
   - `503` from `/readyz` with `schema_version` ≠ expected: the code was deployed before the migration ran. Run
     `alembic upgrade head` with `DATABASE_URL_DIRECT`.
   - `401` spike: a feed is using a rotated or old token.
   - `409` spike: the upstream feed is reusing event IDs or rewriting revisions. Count them with the query below.
     This is a feed-side data problem, not ours; send the `event_id`/`document_id` pairs to the customer.
   - `422`: the payload shape changed upstream. The response lists the failing fields (never the values).
3. **Compare against the database:**
   ```sql
   SELECT result_status, count(*) FROM events WHERE received_at > now() - interval '1 hour' GROUP BY 1;
   ```
   Compare with the previous deployment's rate. A jump in `stale` usually means the feed is replaying old data.
4. **Still unclear, or customer-facing:** roll back first (Vercel → Deployments → previous → *Instant Rollback*), then
   investigate. Rollback never touches data, and migrations are additive (see README). Every event ingested by the bad
   release stays in `events`.

## 3. Helping the customer verify an answer

Every answer quotes `document_id`, `revision` and the exact line. To show a procurement user where it came from:

```sql
-- current state the answer used
SELECT document_id, current_revision, visibility, excerpt
FROM documents WHERE company = 'alder' AND document_id = 'terms-02';
-- full history of that document: every revision we received, in what order, and what we did with it
SELECT event_id, revision, operation, result_status, received_at
FROM events WHERE company = 'alder' AND document_id = 'terms-02' ORDER BY received_at;
```

How to explain the three outcomes in plain language:
- **answered**: "Every current document you're allowed to see says net N days; here are the lines."
- **conflicting_evidence**: "Two current documents disagree (for example a finance amendment says 45 and the
  schedule says 30). We won't pick one; procurement should confirm which governs."
- **insufficient_evidence**: "No current document you can see states the terms in the standard form." This
  response is identical whether the supplier is unknown or the evidence is restricted. That's deliberate, so the
  answer never reveals that finance-only documents exist. A finance user can ask the same question to check.

## 4. Known gaps

- **Token management is static:** hashes live in an env var, and rotation means a redeploy. Next step: a `credentials`
  table with expiry and revocation, plus per-token rate limits.
- **No metrics or alerting:** logs only. Add a counter per `result_status` and an alert on 5xx or `409` rate.
- **Lock hold time grows with database latency:** one event takes about 9 round trips while holding its document lock.
  That costs ~ms in-region (Vercel iad1 ↔ Neon us-east-1), but from far away (my laptop in India → us-east, ~250ms)
  20 simultaneous writes to *one* document took about 30s in total. Next step: move the five statements into one
  SQL function, so each event is a single round trip.
- **Answers match one sentence shape only** ("Payment terms: net N days."). Anything else is reported as insufficient
  evidence. That is conservative by design, but it can under-answer. We don't yet handle a supplier being renamed
  across revisions (the latest name wins).
- **Deployment protection:** per-deployment URLs require Vercel login; `https://synqai-fde.vercel.app` is the public
  production domain.

**Next priority:** observability (status counters and alerts), then the single-round-trip ingest function.

## 5. One implementation decision

**Per-document `pg_advisory_xact_lock` instead of SERIALIZABLE isolation.** SERIALIZABLE would also be correct,
but concurrent writes to the same document would fail with serialization errors, so every caller (or the server)
would need a retry loop, and the 409-vs-duplicate decision would depend on which transaction lost. A transaction-scoped
advisory lock on `(company, document_id)` makes same-document writers queue in order instead, while different
documents still run in parallel. Because the lock is *transaction*-scoped, it is released at COMMIT/ROLLBACK and
stays correct behind Neon's PgBouncer transaction pooler. Session-level locks would not. Two database constraints
back it up: the `events` primary key (same `event_id` sent for two *different* documents at once) and the
`documents.current_revision < EXCLUDED.current_revision` guard on the upsert.

## 6. A test that caught my own mistake

The concurrency tests in `tests/test_concurrency.py` (real server, one Postgres connection per request, 20 threads
released together). As a check, I deleted the advisory-lock line and reran them: **3 of 6 failed.** Identical retries
were applied more than once, duplicate revisions crashed with unique-key errors, and conflicting revisions didn't all
get a 409. An in-memory or single-connection test passes either way.

A second test guards a rule that is easy to get wrong: `test_conflicting_revision_is_409_even_when_stale`. A natural
first implementation checks "is this revision older than the current one?" first and returns `stale`. That silently
accepts conflicting data for an old revision, which the brief says must be a 409 (the fixture's last event is exactly
this case).

## 7. Where coding assistants helped (DRAFT for the video note: edit so it matches what you personally verified)

- **Helped:** scaffolding (FastAPI wiring, Alembic env, Dockerfile/compose), drafting the long list of malformed
  inputs and answer-matching edge cases, the replay/smoke scripts, and first drafts of these docs.
- **Checked myself:** the ingest decision order (retry → revision conflict/duplicate → stale/applied) against every
  sentence of the brief; the expected result of each fixture line worked out by hand *before* running it; that
  answers never fall back to older revisions; the lock-removal experiment above; that no logs or evidence files
  contain tokens or connection strings (`grep` for `npg_` / `sq_`); and the pooled-endpoint run on Neon.
