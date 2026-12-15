"""POST /events: apply one feed event in a single transaction.

Order of checks (all inside one transaction, holding a per-document lock):

  1. lock (company, document_id)          pg_advisory_xact_lock, released at COMMIT/ROLLBACK
  2. event_id seen before?                same payload -> "retry"; different -> 409
  3. (document, revision) seen before?    same business fields -> "duplicate_revision";
                                          different -> 409 (even if that revision is stale)
  4. compare with the current revision    higher -> "applied" (document updated)
                                          lower/equal -> "stale" (document untouched)
  5. record the event + COMMIT            the event row and the document change commit together

On a 409 or any database error nothing is written, so the caller can retry safely.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

from sqlalchemy import Connection, text

from app.config import Principal
from app.db import get_engine
from app.schemas import EventIn

log = logging.getLogger("synqai.ingest")


class ConflictError(Exception):
    """Maps to HTTP 409. Nothing has been written when this is raised."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass
class IngestResult:
    status: str  # applied | stale | retry | duplicate_revision
    event_id: str
    document_id: str
    revision: int
    extra: dict = field(default_factory=dict)

    def body(self) -> dict:
        return {
            "status": self.status,
            "event_id": self.event_id,
            "document_id": self.document_id,
            "revision": self.revision,
            **self.extra,
        }


def _lock_document(conn: Connection, company: str, document_id: str) -> None:
    # Serialises all writers of one document. Transaction-scoped, so it is safe
    # through a transaction-mode connection pooler (no session state).
    conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"{company}\x1f{document_id}"},
    )


def _existing_event(conn: Connection, company: str, event_id: str):
    return conn.execute(
        text("SELECT payload, result_status FROM events WHERE company = :c AND event_id = :e"),
        {"c": company, "e": event_id},
    ).first()


def _as_retry_or_conflict(existing, event: EventIn) -> IngestResult:
    stored_payload = existing.payload
    if isinstance(stored_payload, str):
        stored_payload = json.loads(stored_payload)
    if stored_payload == event.canonical():
        return IngestResult(
            "retry",
            event.event_id,
            event.document_id,
            event.revision,
            {"original_status": existing.result_status},
        )
    raise ConflictError(
        "event_id_reused",
        "event_id was already used with different contents",
    )


def ingest_event(principal: Principal, event: EventIn) -> IngestResult:
    company = principal.company
    engine = get_engine()

    with engine.begin() as conn:  # BEGIN ... COMMIT, or ROLLBACK on any exception
        _lock_document(conn, company, event.document_id)

        # 2. Retry detection.
        existing = _existing_event(conn, company, event.event_id)
        if existing is not None:
            result = _as_retry_or_conflict(existing, event)
            _log(principal, event, result.status)
            return result

        # 3. Duplicate / conflicting revision detection.
        rev = conn.execute(
            text(
                """
                SELECT operation, supplier, visibility, excerpt
                FROM document_revisions
                WHERE company = :c AND document_id = :d AND revision = :r
                """
            ),
            {"c": company, "d": event.document_id, "r": event.revision},
        ).first()

        biz = event.business()
        if rev is not None:
            if dict(rev._mapping) != biz:
                _log(principal, event, "conflict_revision")
                raise ConflictError(
                    "revision_conflict",
                    "this document revision was already received with different contents",
                )
            status = "duplicate_revision"
        else:
            conn.execute(
                text(
                    """
                    INSERT INTO document_revisions
                        (company, document_id, revision, operation, supplier, visibility, excerpt, first_event_id)
                    VALUES (:c, :d, :r, :operation, :supplier, :visibility, :excerpt, :e)
                    """
                ),
                {"c": company, "d": event.document_id, "r": event.revision, "e": event.event_id, **biz},
            )

            # 4. Highest revision wins.
            current = conn.execute(
                text(
                    """
                    SELECT current_revision FROM documents
                    WHERE company = :c AND document_id = :d
                    FOR UPDATE
                    """
                ),
                {"c": company, "d": event.document_id},
            ).scalar_one_or_none()

            if current is None or event.revision > current:
                _apply(conn, company, event)
                status = "applied"
            else:
                status = "stale"

        # 5. Record the event. The primary key is the final guard: if another
        #    transaction committed the same event_id (for a different document)
        #    in the meantime, nothing is inserted and we roll everything back.
        inserted = conn.execute(
            text(
                """
                INSERT INTO events
                    (company, event_id, document_id, revision, operation, payload, result_status, feed_identity)
                VALUES (:c, :e, :d, :r, :op, CAST(:payload AS jsonb), :status, :who)
                ON CONFLICT (company, event_id) DO NOTHING
                RETURNING event_id
                """
            ),
            {
                "c": company,
                "e": event.event_id,
                "d": event.document_id,
                "r": event.revision,
                "op": event.operation,
                "payload": json.dumps(event.canonical(), sort_keys=True),
                "status": status,
                "who": principal.identity,
            },
        ).first()

        if inserted is None:
            raise _EventIdRace()

        _log(principal, event, status)
        return IngestResult(status, event.event_id, event.document_id, event.revision)


class _EventIdRace(Exception):
    """Raised inside the transaction to force a rollback; handled by the caller."""


def ingest_event_with_race_check(principal: Principal, event: EventIn) -> IngestResult:
    """ingest_event, plus resolution of the rare cross-document event_id race."""
    try:
        return ingest_event(principal, event)
    except _EventIdRace:
        # Transaction rolled back. The other writer has committed by now, so
        # look the event up again and answer as retry or conflict.
        with get_engine().begin() as conn:
            existing = _existing_event(conn, principal.company, event.event_id)
        if existing is None:  # pragma: no cover - should be impossible
            raise
        result = _as_retry_or_conflict(existing, event)
        _log(principal, event, result.status)
        return result


def _apply(conn: Connection, company: str, event: EventIn) -> None:
    if event.operation == "withdraw":
        params = {"supplier": None, "supplier_norm": None, "visibility": None, "excerpt": None, "w": True}
    else:
        params = {
            "supplier": event.supplier,
            "supplier_norm": normalize_supplier(event.supplier),
            "visibility": event.visibility,
            "excerpt": event.excerpt,
            "w": False,
        }
    conn.execute(
        text(
            """
            INSERT INTO documents
                (company, document_id, current_revision, is_withdrawn,
                 supplier, supplier_norm, visibility, excerpt, last_event_id, updated_at)
            VALUES (:c, :d, :r, :w, :supplier, :supplier_norm, :visibility, :excerpt, :e, now())
            ON CONFLICT (company, document_id) DO UPDATE SET
                current_revision = EXCLUDED.current_revision,
                is_withdrawn     = EXCLUDED.is_withdrawn,
                supplier         = EXCLUDED.supplier,
                supplier_norm    = EXCLUDED.supplier_norm,
                visibility       = EXCLUDED.visibility,
                excerpt          = EXCLUDED.excerpt,
                last_event_id    = EXCLUDED.last_event_id,
                updated_at       = now()
            WHERE documents.current_revision < EXCLUDED.current_revision
            """
        ),
        {"c": company, "d": event.document_id, "r": event.revision, "e": event.event_id, **params},
    )


def normalize_supplier(name: str) -> str:
    """Case-insensitive exact match after trimming."""
    return name.strip().casefold()


def _log(principal: Principal, event: EventIn, status: str) -> None:
    # Never log excerpts, suppliers or tokens: identifiers and outcome only.
    log.info(
        "event company=%s feed=%s event_id=%s document_id=%s revision=%s status=%s",
        principal.company,
        principal.identity,
        event.event_id,
        event.document_id,
        event.revision,
        status,
    )
