"""Replay the supplied fixture and check every event status and the answer table."""

from __future__ import annotations

import json
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from app.config import EXPECTED_SCHEMA_VERSION
from conftest import ROOT, QUESTION, hdr


def test_fixture_replay_matches_expected(client):
    expected = json.loads((ROOT / "fixtures" / "events.expected.json").read_text())
    lines = Path(ROOT / "fixtures" / "events.jsonl").read_text().splitlines()

    actual = []
    for raw in lines:
        row = json.loads(raw)
        r = client.post("/events", json=row["event"], headers=hdr(row["feed"]))
        actual.append({"http": r.status_code, "status": r.json().get("status")})
    assert actual == [{"http": e["http"], "status": e["status"]} for e in expected["events"]]

    for case in expected["answers"]:
        r = client.post("/answers", json={"supplier": case["supplier"], "question": QUESTION},
                        headers=hdr(case["reader"]))
        body = r.json()
        assert r.status_code == 200
        assert body["status"] == case["status"], case
        assert body["net_days"] == case["net_days"], case
        assert [[c["document_id"], c["revision"]] for c in body["citations"]] == case["cited"], case

    # second replay: everything accepted before is a retry, the 409 stays a 409
    second = [client.post("/events", json=json.loads(raw)["event"], headers=hdr(json.loads(raw)["feed"]))
              for raw in lines]
    assert [r.status_code for r in second] == [200] * 11 + [409]
    assert all(r.json()["status"] == "retry" for r in second[:11])


def test_citations_quote_the_exact_line(client):
    for raw in (ROOT / "fixtures" / "events.jsonl").read_text().splitlines():
        row = json.loads(raw)
        client.post("/events", json=row["event"], headers=hdr(row["feed"]))
    body = client.post("/answers", json={"supplier": "Wren Plastics", "question": QUESTION},
                       headers=hdr("alder_finance")).json()
    assert body["citations"] == [{"document_id": "terms-05", "revision": 2, "line": "Payment terms: net 75 days."}]


def test_app_expects_the_latest_migration():
    cfg = Config(str(ROOT / "alembic.ini"))
    assert ScriptDirectory.from_config(cfg).get_current_head() == EXPECTED_SCHEMA_VERSION


def test_index_lists_endpoints_without_auth(client):
    r = client.get("/")
    assert r.status_code == 200 and "POST /answers" in r.json()["endpoints"]


def test_readyz_reports_ready(client):
    r = client.get("/readyz")
    assert r.status_code == 200 and r.json()["status"] == "ready"
