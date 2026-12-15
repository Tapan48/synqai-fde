"""Test setup: a real Postgres database, migrated with the real Alembic migrations.

TEST_DATABASE_URL defaults to a local database called synqai_test:
  createdb synqai_test                       # Homebrew/apt Postgres
  # or with docker compose (port 5433):
  TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5433/synqai_test pytest
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app.config import normalize_db_url  # noqa: E402
from app.db import reset_engine  # noqa: E402
from gen_credentials import generate  # noqa: E402

TEST_DB = normalize_db_url(os.environ.get("TEST_DATABASE_URL", "postgresql://localhost/synqai_test"))
TOKENS, HASHED = generate()
QUESTION = "What are the payment terms?"


@pytest.fixture(scope="session")
def db_url() -> str:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["url"] = TEST_DB
    # Exercise the downgrade too, so every test run is also a migration rehearsal.
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")

    os.environ["DATABASE_URL"] = TEST_DB
    os.environ["AUTH_TOKENS_JSON"] = json.dumps(HASHED)
    os.environ.pop("DB_POOL", None)
    reset_engine()
    return TEST_DB


@pytest.fixture(scope="session")
def raw_engine(db_url):
    eng = create_engine(db_url, connect_args={"prepare_threshold": None})
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def clean_tables(raw_engine):
    with raw_engine.begin() as conn:
        conn.execute(text("TRUNCATE events, document_revisions, documents"))
    yield


@pytest.fixture
def client(db_url):
    from app.main import app

    with TestClient(app) as c:
        yield c


# ---------- helpers used by the tests --------------------------------------------


def hdr(identity: str) -> dict:
    return {"Authorization": f"Bearer {TOKENS[identity]}"}


def upsert(event_id, document_id, revision, supplier="Kite Bearings", visibility="operations",
           excerpt="Schedule.\nPayment terms: net 30 days."):
    return {"event_id": event_id, "document_id": document_id, "revision": revision, "operation": "upsert",
            "supplier": supplier, "visibility": visibility, "excerpt": excerpt}


def withdraw(event_id, document_id, revision):
    return {"event_id": event_id, "document_id": document_id, "revision": revision, "operation": "withdraw"}


def send(client, feed, event):
    return client.post("/events", json=event, headers=hdr(feed))


def ask(client, reader, supplier, question=QUESTION):
    return client.post("/answers", json={"supplier": supplier, "question": question}, headers=hdr(reader))


def doc_state(engine, company, document_id):
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT current_revision, is_withdrawn, supplier, visibility, excerpt "
                 "FROM documents WHERE company = :c AND document_id = :d"),
            {"c": company, "d": document_id},
        ).first()
    return None if row is None else dict(row._mapping)


def counts(engine):
    with engine.connect() as conn:
        return {
            t: conn.execute(text(f"SELECT count(*) FROM {t}")).scalar_one()
            for t in ("events", "document_revisions", "documents")
        }
