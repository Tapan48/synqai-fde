"""POST /events rules: ordering, withdrawals, retries, duplicates, conflicts, validation, atomicity."""

from __future__ import annotations

import json

import pytest
from sqlalchemy.exc import OperationalError

from conftest import counts, doc_state, hdr, send, upsert, withdraw


def test_higher_withdrawal_then_stale_update_then_restore(client, raw_engine):
    assert send(client, "alder_feed", upsert("e1", "d1", 1)).json()["status"] == "applied"
    assert send(client, "alder_feed", withdraw("e2", "d1", 4)).json()["status"] == "applied"

    # A delayed older revision must not bring the document back.
    r = send(client, "alder_feed", upsert("e3", "d1", 3, excerpt="Payment terms: net 60 days."))
    assert (r.status_code, r.json()["status"]) == (200, "stale")
    state = doc_state(raw_engine, "alder", "d1")
    assert state["is_withdrawn"] is True and state["current_revision"] == 4 and state["excerpt"] is None

    # A newer upsert may restore it.
    r = send(client, "alder_feed", upsert("e4", "d1", 5, excerpt="Payment terms: net 15 days."))
    assert r.json()["status"] == "applied"
    state = doc_state(raw_engine, "alder", "d1")
    assert state["is_withdrawn"] is False and state["current_revision"] == 5
    assert state["excerpt"] == "Payment terms: net 15 days."


def test_withdrawal_of_unknown_document_leaves_marker(client, raw_engine):
    assert send(client, "alder_feed", withdraw("w1", "d9", 2)).json()["status"] == "applied"
    assert send(client, "alder_feed", upsert("u1", "d9", 1)).json()["status"] == "stale"
    assert doc_state(raw_engine, "alder", "d9")["is_withdrawn"] is True


def test_lower_revision_is_stale_and_recorded(client, raw_engine):
    send(client, "alder_feed", upsert("e1", "d1", 2, excerpt="Payment terms: net 20 days."))
    r = send(client, "alder_feed", upsert("e2", "d1", 1, excerpt="Payment terms: net 10 days."))
    assert r.json()["status"] == "stale"
    assert doc_state(raw_engine, "alder", "d1")["excerpt"] == "Payment terms: net 20 days."
    assert counts(raw_engine)["events"] == 2  # stale events are still recorded


def test_retry_ignores_key_order_and_does_not_reapply(client, raw_engine):
    event = upsert("e1", "d1", 1)
    assert send(client, "alder_feed", event).json()["status"] == "applied"

    reordered = json.dumps(dict(reversed(list(event.items()))))
    r = client.post("/events", content=reordered, headers={**hdr("alder_feed"), "content-type": "application/json"})
    assert r.status_code == 200
    assert r.json() == {"status": "retry", "event_id": "e1", "document_id": "d1", "revision": 1,
                        "original_status": "applied"}
    assert counts(raw_engine) == {"events": 1, "document_revisions": 1, "documents": 1}


def test_retry_of_stale_event_reports_original_status(client):
    send(client, "alder_feed", upsert("e1", "d1", 2))
    send(client, "alder_feed", upsert("e2", "d1", 1, excerpt="older"))
    r = send(client, "alder_feed", upsert("e2", "d1", 1, excerpt="older"))
    assert r.json()["status"] == "retry" and r.json()["original_status"] == "stale"


def test_same_event_id_with_changed_contents_is_409(client, raw_engine):
    send(client, "alder_feed", upsert("e1", "d1", 1))
    before = doc_state(raw_engine, "alder", "d1")
    r = send(client, "alder_feed", upsert("e1", "d1", 1, excerpt="Payment terms: net 99 days."))
    assert r.status_code == 409 and r.json()["reason"] == "event_id_reused"
    # even a change in a non-business field (revision/document) counts
    assert send(client, "alder_feed", upsert("e1", "d2", 1)).status_code == 409
    assert doc_state(raw_engine, "alder", "d1") == before
    assert counts(raw_engine)["events"] == 1


def test_new_id_same_revision_same_fields_is_duplicate_revision(client, raw_engine):
    send(client, "alder_feed", upsert("e1", "d1", 1))
    r = send(client, "alder_feed", upsert("e2", "d1", 1))
    assert (r.status_code, r.json()["status"]) == (200, "duplicate_revision")
    assert counts(raw_engine)["events"] == 2


def test_duplicate_of_a_stale_revision_is_duplicate_revision(client):
    send(client, "alder_feed", upsert("e1", "d1", 3))
    assert send(client, "alder_feed", upsert("e2", "d1", 2, excerpt="x")).json()["status"] == "stale"
    assert send(client, "alder_feed", upsert("e3", "d1", 2, excerpt="x")).json()["status"] == "duplicate_revision"


def test_conflicting_revision_is_409_even_when_stale(client, raw_engine):
    send(client, "alder_feed", upsert("e1", "d1", 3))
    send(client, "alder_feed", upsert("e2", "d1", 2, excerpt="Payment terms: net 60 days."))
    r = send(client, "alder_feed", upsert("e3", "d1", 2, excerpt="Payment terms: net 61 days."))
    assert r.status_code == 409 and r.json()["reason"] == "revision_conflict"
    assert counts(raw_engine)["events"] == 2  # the rejected event is not recorded


@pytest.mark.parametrize("field,value", [
    ("supplier", "Other Supplier"), ("visibility", "finance"), ("excerpt", "Payment terms: net 31 days."),
])
def test_each_business_field_counts_for_conflict(client, field, value):
    send(client, "alder_feed", upsert("e1", "d1", 1))
    changed = upsert("e2", "d1", 1)
    changed[field] = value
    assert send(client, "alder_feed", changed).status_code == 409


def test_withdraw_and_upsert_at_same_revision_conflict(client):
    send(client, "alder_feed", withdraw("e1", "d1", 2))
    assert send(client, "alder_feed", upsert("e2", "d1", 2)).status_code == 409
    assert send(client, "alder_feed", withdraw("e3", "d1", 2)).json()["status"] == "duplicate_revision"


MALFORMED = [
    pytest.param({}, id="empty"),
    pytest.param({**upsert("e1", "d1", 1), "revision": 0}, id="revision-zero"),
    pytest.param({**upsert("e1", "d1", 1), "revision": -1}, id="revision-negative"),
    pytest.param({**upsert("e1", "d1", 1), "revision": "1"}, id="revision-string"),
    pytest.param({**upsert("e1", "d1", 1), "revision": 1.0}, id="revision-float"),
    pytest.param({**upsert("e1", "d1", 1), "revision": True}, id="revision-bool"),
    pytest.param({**upsert("e1", "d1", 1), "revision": 2**63}, id="revision-too-big"),
    pytest.param({**upsert("e1", "d1", 1), "event_id": ""}, id="empty-event-id"),
    pytest.param({**upsert("e1", "d1", 1), "event_id": "   "}, id="blank-event-id"),
    pytest.param({**upsert("e1", "d1", 1), "document_id": 7}, id="numeric-document-id"),
    pytest.param({**upsert("e1", "d1", 1), "operation": "delete"}, id="bad-operation"),
    pytest.param({**upsert("e1", "d1", 1), "visibility": "public"}, id="bad-visibility"),
    pytest.param({k: v for k, v in upsert("e1", "d1", 1).items() if k != "excerpt"}, id="upsert-missing-excerpt"),
    pytest.param({**upsert("e1", "d1", 1), "supplier": None}, id="upsert-null-supplier"),
    pytest.param({**upsert("e1", "d1", 1), "supplier": "  "}, id="upsert-blank-supplier"),
    pytest.param({**withdraw("e1", "d1", 1), "excerpt": "x"}, id="withdraw-with-excerpt"),
    pytest.param({**withdraw("e1", "d1", 1), "supplier": None}, id="withdraw-with-null-supplier"),
    pytest.param({**upsert("e1", "d1", 1), "company": "birch"}, id="company-field"),
    pytest.param({**upsert("e1", "d1", 1), "extra": 1}, id="unknown-field"),
    pytest.param({**upsert("e1", "d1", 1), "excerpt": "bad\x00byte"}, id="nul-byte"),
    pytest.param([upsert("e1", "d1", 1)], id="array-body"),
]


@pytest.mark.parametrize("body", MALFORMED)
def test_malformed_input_is_4xx_and_changes_nothing(client, raw_engine, body):
    r = client.post("/events", json=body, headers=hdr("alder_feed"))
    assert 400 <= r.status_code < 500, r.text
    assert counts(raw_engine) == {"events": 0, "document_revisions": 0, "documents": 0}


def test_invalid_json_and_oversized_body(client, raw_engine):
    h = {**hdr("alder_feed"), "content-type": "application/json"}
    assert client.post("/events", content="{not json", headers=h).status_code == 422
    big = json.dumps(upsert("e1", "d1", 1, excerpt="x" * 70_000))
    assert client.post("/events", content=big, headers=h).status_code == 413
    assert counts(raw_engine)["events"] == 0


def test_validation_errors_do_not_echo_input(client):
    r = client.post("/events", json={**upsert("e1", "d1", 1), "visibility": "TOP-SECRET-VALUE"},
                    headers=hdr("alder_feed"))
    assert r.status_code == 422 and "TOP-SECRET-VALUE" not in r.text


def test_database_error_rolls_back_and_retry_succeeds(client, raw_engine, monkeypatch):
    """Fail after the revision row was written but before COMMIT: nothing may persist."""
    import app.ingest as ingest

    real_apply = ingest._apply

    def failing_apply(*args, **kwargs):
        raise OperationalError("UPDATE documents", {}, Exception("connection lost"))

    monkeypatch.setattr(ingest, "_apply", failing_apply)
    r = send(client, "alder_feed", upsert("e1", "d1", 1))
    assert r.status_code == 503 and r.json()["retryable"] is True
    assert counts(raw_engine) == {"events": 0, "document_revisions": 0, "documents": 0}

    monkeypatch.setattr(ingest, "_apply", real_apply)
    r = send(client, "alder_feed", upsert("e1", "d1", 1))
    assert (r.status_code, r.json()["status"]) == (200, "applied")
    assert counts(raw_engine) == {"events": 1, "document_revisions": 1, "documents": 1}
