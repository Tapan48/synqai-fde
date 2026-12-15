"""Initial schema: events log, revision registry, current document state.

Revision ID: 0001
Revises:
Create Date: 2026-12-15
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Append-only log of every accepted event (retries are answered from here).
    op.execute(
        """
        CREATE TABLE events (
            company        text        NOT NULL,
            event_id       text        NOT NULL,
            document_id    text        NOT NULL,
            revision       bigint      NOT NULL CHECK (revision > 0),
            operation      text        NOT NULL CHECK (operation IN ('upsert', 'withdraw')),
            payload        jsonb       NOT NULL,
            result_status  text        NOT NULL
                           CHECK (result_status IN ('applied', 'stale', 'duplicate_revision')),
            feed_identity  text        NOT NULL,
            received_at    timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (company, event_id)
        )
        """
    )
    op.execute("CREATE INDEX events_company_document_idx ON events (company, document_id, revision)")

    # 2. First content seen for every (document, revision), current or stale.
    #    Lets us tell a duplicate revision from a conflicting one even after it went stale.
    op.execute(
        """
        CREATE TABLE document_revisions (
            company         text        NOT NULL,
            document_id     text        NOT NULL,
            revision        bigint      NOT NULL CHECK (revision > 0),
            operation       text        NOT NULL CHECK (operation IN ('upsert', 'withdraw')),
            supplier        text,
            visibility      text        CHECK (visibility IN ('operations', 'finance')),
            excerpt         text,
            first_event_id  text        NOT NULL,
            created_at      timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (company, document_id, revision),
            CHECK (
                (operation = 'upsert' AND supplier IS NOT NULL AND visibility IS NOT NULL AND excerpt IS NOT NULL)
                OR
                (operation = 'withdraw' AND supplier IS NULL AND visibility IS NULL AND excerpt IS NULL)
            )
        )
        """
    )

    # 3. Current state per document: the highest revision seen.
    #    A withdrawal keeps the row (is_withdrawn = true) as a marker so older
    #    revisions arriving late cannot resurrect the document.
    op.execute(
        """
        CREATE TABLE documents (
            company           text        NOT NULL,
            document_id       text        NOT NULL,
            current_revision  bigint      NOT NULL CHECK (current_revision > 0),
            is_withdrawn      boolean     NOT NULL,
            supplier          text,
            supplier_norm     text,
            visibility        text        CHECK (visibility IN ('operations', 'finance')),
            excerpt           text,
            last_event_id     text        NOT NULL,
            updated_at        timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (company, document_id),
            CHECK (
                is_withdrawn
                OR (supplier IS NOT NULL AND supplier_norm IS NOT NULL
                    AND visibility IS NOT NULL AND excerpt IS NOT NULL)
            )
        )
        """
    )
    op.execute(
        "CREATE INDEX documents_supplier_idx ON documents (company, supplier_norm) WHERE NOT is_withdrawn"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS documents")
    op.execute("DROP TABLE IF EXISTS document_revisions")
    op.execute("DROP TABLE IF EXISTS events")
