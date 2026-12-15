"""Company and role isolation: wrong company, wrong role, wrong credential."""

from __future__ import annotations

from conftest import ask, counts, doc_state, hdr, send, upsert


def test_other_company_never_sees_records(client):
    send(client, "alder_feed", upsert("e1", "d1", 1, supplier="Alder Only Co"))
    for reader in ("birch_ops", "birch_finance"):
        body = ask(client, reader, "Alder Only Co").json()
        assert body == {"status": "insufficient_evidence", "net_days": None, "citations": []}


def test_same_ids_and_supplier_in_two_companies_are_independent(client, raw_engine):
    a = upsert("evt-1", "doc-1", 1, excerpt="Payment terms: net 30 days.")
    b = upsert("evt-1", "doc-1", 1, excerpt="Payment terms: net 90 days.")
    assert send(client, "alder_feed", a).json()["status"] == "applied"
    # same event_id + document + revision, different content, other company: NOT a retry or 409
    assert send(client, "birch_feed", b).json()["status"] == "applied"

    assert ask(client, "alder_ops", "Kite Bearings").json()["net_days"] == 30
    assert ask(client, "birch_ops", "Kite Bearings").json()["net_days"] == 90
    birch_cites = ask(client, "birch_finance", "Kite Bearings").json()["citations"]
    assert all("90" in c["line"] for c in birch_cites)
    assert doc_state(raw_engine, "alder", "doc-1")["excerpt"].endswith("30 days.")


def test_operations_reader_never_sees_finance_evidence(client):
    send(client, "alder_feed", upsert("e1", "d1", 1, visibility="finance", excerpt="Payment terms: net 75 days."))
    send(client, "alder_feed", upsert("e2", "d2", 1, visibility="operations", excerpt="Payment terms: net 30 days."))
    ops = ask(client, "alder_ops", "Kite Bearings").json()
    assert ops["status"] == "answered" and ops["net_days"] == 30
    assert all(c["document_id"] == "d2" for c in ops["citations"])
    fin = ask(client, "alder_finance", "Kite Bearings").json()
    assert fin["status"] == "conflicting_evidence"


def test_readers_cannot_ingest(client, raw_engine):
    for reader in ("alder_ops", "alder_finance", "birch_ops", "birch_finance"):
        r = client.post("/events", json=upsert("e1", "d1", 1), headers=hdr(reader))
        assert r.status_code == 403
    assert counts(raw_engine)["events"] == 0


def test_feeds_cannot_ask(client):
    r = client.post("/answers", json={"supplier": "Kite Bearings", "question": "What are the payment terms?"},
                    headers=hdr("alder_feed"))
    assert r.status_code == 403


def test_missing_or_bad_credentials_are_401(client, raw_engine):
    body = upsert("e1", "d1", 1)
    assert client.post("/events", json=body).status_code == 401
    assert client.post("/events", json=body, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.post("/events", json=body, headers={"Authorization": "Basic abc"}).status_code == 401
    assert client.post("/answers", json={"supplier": "x", "question": "y"}).status_code == 401
    assert counts(raw_engine)["events"] == 0


def test_auth_is_checked_before_validation(client):
    # an unauthenticated caller gets 401 even with a malformed body
    assert client.post("/events", json={"junk": True}).status_code == 401


def test_company_cannot_be_chosen_in_body(client, raw_engine):
    r = client.post("/events", json={**upsert("e1", "d1", 1), "company": "birch"}, headers=hdr("alder_feed"))
    assert r.status_code == 422
    assert counts(raw_engine)["events"] == 0
