# Operations note: payment-terms pilot

Audience: whoever runs the pilot day to day (FDE on call, customer IT contact).
Deployment: Vercel project `synqai-fde` (iad1) → Neon project `synqai-pilot` (aws-us-east-1), database `synqai`.

## 1. Is it ready?

From the repository root, with dependencies installed and demo credentials supplied privately:

```bash
BASE=https://synqai-fde.vercel.app
```

| Check | Command | Healthy looks like |
|---|---|---|
| Process up | `curl -sS -w '\nHTTP %{http_code}\n' "$BASE/healthz"` | HTTP 200 and `{"status":"ok"}` |
| Database reachable **and** schema matches this build | `curl -sS -w '\nHTTP %{http_code}\n' "$BASE/readyz"` | HTTP 200 and `{"status":"ready","database":"synqai","schema_version":"0001",…}`. A `503` means a database query failed or the schema version does not match. |
| End to end, read-only | `.venv/bin/python scripts/smoke.py --base-url "$BASE"` | `SMOKE PASS` (checks health, readiness, 401, 403 and a real answer query) |

The smoke script loads `.secrets/demo_tokens.env`; matching token environment variables override that file.
Run it after every deploy and migration. It writes nothing. `/healthz` alone does not prove the database works.

## 2. Repeated errors after a deploy: how to diagnose

1. **Which status?** Inspect deployment request logs for the affected endpoint and time window, grouped by HTTP status.
   Application logs add context, for example:
   `event company=alder feed=alder_feed event_id=… document_id=… revision=… status=applied`.
   They are not a complete request audit, and ingestion success messages are emitted before commit. Confirm the HTTP
   response and persisted state. Before sharing logs, filter to the customer's company and redact unrelated identifiers;
   never share credentials, connection strings or restricted document content.
2. **Read the status:**
   - `503 database_unavailable`: Neon is unreachable or the pooled URL is wrong. Check `/readyz`, the Neon console
     (compute suspended or over quota?) and `DATABASE_URL` in Vercel. Callers can retry safely.
   - Schema mismatch from `/readyz`: compare the deployed code's expected version with the database version. If the
     database is behind, rehearse and apply the release's migration with `DATABASE_URL_DIRECT`. If it is ahead, use
     compatible code; running `upgrade head` for an older checkout will not fix that mismatch.
   - `401`: check for missing, revoked, rotated or incorrect credentials. `403`: check feed versus reader role.
   - `409`: inspect the response reason (`event_id_reused` or `revision_conflict`) and compare the submitted event
     with accepted history for that company. Count rejected requests using HTTP request logs, not the `events` table.
     Confirm the cause before asking the upstream owner to correct IDs or issue a higher revision.
   - `422`: inspect the validation problems or unsupported-question response and compare the request with the API schema.
     `413`: reduce the request body to the 64 KiB limit.
3. **Compare accepted events against the database** (replace `alder` with the affected company):
   ```sql
   SELECT result_status, count(*) FROM events
   WHERE company = 'alder' AND received_at > now() - interval '1 hour'
   GROUP BY result_status;
   ```
   This counts `applied`, `stale` and `duplicate_revision` records. Retries do not add rows; rejected conflicts and failed
   transactions add none. Compare with the previous release's time window. A rise in `stale` can indicate delayed feed data.
4. **Suspected bad release:** pause the upstream feed if writes may be incorrect, retain the failing request identifiers,
   and restore a known-good application release compatible with the current schema. Preserve the database and accepted
   events; do not run a schema downgrade or reset production data. Readiness currently requires an exact schema-version
   match, so check it after rollback. For future migrations, use additive changes and explicitly support the versions needed
   for rollback. Resume the feed after smoke checks pass; callers can safely retry the same accepted event IDs and payloads.

## 3. Helping the customer verify an answer

Every citation quotes `document_id`, `revision` and the exact supporting line. Reproduce the question using the same
company and reader scope. For an Operations citation such as Alder's `terms-02` revision 1, an authorized operator can check:

```sql
-- Confirm the cited revision is still current and visible to Operations.
SELECT document_id, current_revision, visibility, excerpt
FROM documents
WHERE company = 'alder' AND document_id = 'terms-02'
  AND current_revision = 1 AND NOT is_withdrawn AND visibility = 'operations';
-- Accepted event history for internal diagnosis; not a reader-authorized API.
SELECT event_id, revision, operation, result_status, received_at
FROM events WHERE company = 'alder' AND document_id = 'terms-02' ORDER BY received_at;
```

If the current-state query returns no row, the document may have changed, been withdrawn or become restricted; rerun
the answer under the reader's credential. Authorized internal staff can find the cited revision in `document_revisions`,
but must recheck company and visibility before sharing any content. Historical storage does not grant reader access.

How to explain the three outcomes in plain language:

- **answered**: "All matching payment-term lines in the current documents you can see agree on net N days; here are the sources."
- **conflicting_evidence**: "The payment-term lines you can see disagree. Procurement should confirm which governs."
  Conflicting lines can occur within one document or across documents.
- **insufficient_evidence**: "No current document you can see states the terms in the standard form." This
  response is identical whether the supplier is unknown or the evidence is restricted. That's deliberate, so the
  answer never reveals that finance-only documents exist. A finance user can ask the same question to check.

## 4. Known gaps

- **Token management is static:** hashes live in an env var, and rotation means a redeploy. Next step: a `credentials`
  table with expiry and revocation, plus per-token rate limits.
- **No metrics or alerting:** logs only. Add a counter per `result_status` and an alert on 5xx or `409` rate.
- **Lock hold time grows with database latency:** ingestion makes several SQL round trips while holding a document lock,
  so simultaneous updates to one document queue. The recorded pooled-Neon concurrency run is in
  `docs/evidence/concurrency_neon_pooled.txt`. Measure endpoint latency before moving ingestion into a SQL function
  to reduce round trips; preserve the same transaction and conflict semantics.
- **Answers match one sentence shape only** ("Payment terms: net N days."). Anything else is reported as insufficient
  evidence. That is conservative by design, but it can under-answer. We don't yet handle a supplier being renamed
  across revisions (the latest name wins).
- **Demo availability:** use `https://synqai-fde.vercel.app`; preview access depends on deployment protection settings.
  If hosting is unavailable, follow the README's local container setup and use `http://localhost:8000`.
- **Container verification:** configuration is included, but the recorded build plan notes that Docker startup was not
  verified because the daemon was unavailable. Treat the container fallback as unverified until it is exercised.

**Next priority:** observability (status counters and alerts), then the single-round-trip ingest function.

## 5. One implementation decision

**Per-document `pg_advisory_xact_lock`.** Locking the company/document key serializes cooperating writers even before
a document row exists. Different document keys can proceed independently. SERIALIZABLE isolation is another option,
but serialization failures would need transaction retries. The chosen lock is released at COMMIT/ROLLBACK, so it does
not require session state. The `events` primary key also guards event IDs reused across different documents; a losing
transaction rolls back before resolving the conflict. The conditional upsert adds a highest-revision safeguard.

## 6. A test that would catch an implementation mistake

`tests/test_ingest.py::test_conflicting_revision_is_409_even_when_stale` receives revision 3, then a stale revision 2
saying 60 days, then a new event claiming revision 2 says 61 days. It asserts `409 revision_conflict` and only two stored
events. Checking staleness before revision consistency would incorrectly accept that last event; this test catches it.

The concurrency suite starts a real server and releases 20 requests together using separate Postgres connections.
It checks retries, duplicate and conflicting revisions, highest-revision ordering, cross-document event-ID reuse,
and withdrawals racing older updates. Saved statuses and final states are in `docs/evidence/concurrency.txt` and
`docs/evidence/concurrency_neon_pooled.txt`; these are recorded runs, not a claim of a new run with this documentation edit.

## 7. Coding-assistant disclosure and verification evidence

- **Assistance:** coding assistants supported implementation, test and script preparation, documentation, and code
  explanations, including ingestion ordering, transactions and visibility rules.
- **Recorded evidence:** `docs/evidence/tests.txt` reports 95 passing tests. The evidence directory also contains
  fixture replay, deployed smoke, migration rehearsal and real concurrency results. These artifacts establish what
  the recorded checks reported; they do not establish which checks the candidate personally performed.
- **Personal verification:** the accompanying video should identify the checks actually performed by the candidate.
  The prepared retry demonstration sends one fresh event twice and expects `applied` followed by `retry`; describe it
  as personally verified only after observing those responses. A database row-count check is separate from this API demo.
