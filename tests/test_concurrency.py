"""Real concurrency: a uvicorn server process, many threads, separate Postgres connections.

The server runs with DB_POOL=null, so every request opens its own database
connection. A threading.Barrier releases all requests at the same instant.
Run with `pytest -s tests/test_concurrency.py` to see the printed statuses.
"""

from __future__ import annotations

import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from sqlalchemy import text

from conftest import HASHED, ROOT, TOKENS, doc_state, upsert, withdraw

WORKERS = 20
# Generous: against a remote database each request waits behind the per-document lock.
TIMEOUT = float(os.environ.get("CONCURRENCY_TIMEOUT", "180"))


@pytest.fixture(scope="module")
def server(db_url):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "DATABASE_URL": db_url, "AUTH_TOKENS_JSON": json.dumps(HASHED), "DB_POOL": "null"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--log-level", "warning"],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        proc.kill()
        raise RuntimeError("server did not start: " + proc.stderr.read().decode())
    yield base
    proc.terminate()
    proc.wait(timeout=10)


def fire(base: str, feed: str, events: list[dict]) -> list[tuple[int, str]]:
    """Send all events at the same moment, each from its own thread and HTTP connection."""
    barrier = threading.Barrier(len(events))
    headers = {"Authorization": f"Bearer {TOKENS[feed]}"}

    def one(event):
        with httpx.Client(base_url=base, timeout=TIMEOUT) as c:
            barrier.wait()
            r = c.post("/events", json=event, headers=headers)
            body = r.json()
            return r.status_code, body.get("status") or body.get("reason")

    with ThreadPoolExecutor(max_workers=len(events)) as pool:
        return list(pool.map(one, events))


def report(title, results, final):
    print(f"\n[{title}] statuses={dict(Counter(results))}\n  final={final}")


def test_shuffled_revisions_keep_the_highest(server, raw_engine):
    events = [upsert(f"r{n}", "race-doc", n, excerpt=f"Payment terms: net {n} days.") for n in range(1, WORKERS + 1)]
    random.shuffle(events)
    results = fire(server, "alder_feed", events)
    final = doc_state(raw_engine, "alder", "race-doc")
    report("shuffled revisions", results, final)

    assert all(code == 200 for code, _ in results)
    assert {s for _, s in results} <= {"applied", "stale"}
    assert final["current_revision"] == WORKERS
    assert final["excerpt"] == f"Payment terms: net {WORKERS} days."


def test_simultaneous_identical_retries_apply_once(server, raw_engine):
    results = fire(server, "alder_feed", [upsert("same-evt", "d1", 1)] * WORKERS)
    report("identical retries", results, doc_state(raw_engine, "alder", "d1"))
    assert Counter(results) == Counter({(200, "applied"): 1, (200, "retry"): WORKERS - 1})
    with raw_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM events")).scalar_one() == 1


def test_simultaneous_duplicate_revisions(server, raw_engine):
    results = fire(server, "alder_feed", [upsert(f"dup-{i}", "d1", 1) for i in range(WORKERS)])
    report("duplicate revisions", results, doc_state(raw_engine, "alder", "d1"))
    assert Counter(results) == Counter({(200, "applied"): 1, (200, "duplicate_revision"): WORKERS - 1})


def test_simultaneous_conflicting_revisions(server, raw_engine):
    events = [upsert(f"c-{i}", "d1", 1, excerpt=f"Payment terms: net {i + 1} days.") for i in range(WORKERS)]
    results = fire(server, "alder_feed", events)
    final = doc_state(raw_engine, "alder", "d1")
    report("conflicting revisions", results, final)
    assert Counter(code for code, _ in results) == Counter({200: 1, 409: WORKERS - 1})
    with raw_engine.connect() as conn:
        winner = conn.execute(text("SELECT payload->>'excerpt' FROM events")).scalar_one()
    assert final["excerpt"] == winner


def test_same_event_id_for_different_documents(server, raw_engine):
    # different documents do not share the advisory lock: the events primary key decides
    events = [upsert("shared-id", f"doc-{i}", 1) for i in range(WORKERS)]
    results = fire(server, "alder_feed", events)
    report("same event_id, different documents", results, None)
    assert Counter(code for code, _ in results) == Counter({200: 1, 409: WORKERS - 1})
    with raw_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM events")).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM documents")).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM document_revisions")).scalar_one() == 1


def test_withdrawal_racing_older_upserts(server, raw_engine):
    events = [upsert(f"u{n}", "w-doc", n) for n in range(1, WORKERS)] + [withdraw("wd", "w-doc", WORKERS)]
    random.shuffle(events)
    results = fire(server, "alder_feed", events)
    final = doc_state(raw_engine, "alder", "w-doc")
    report("withdrawal vs older upserts", results, final)
    assert final["is_withdrawn"] is True and final["current_revision"] == WORKERS
