"""POST /answers: evidence extraction, latest-revision rules, conflicts, question handling."""

from __future__ import annotations

import pytest

from app.answers import supporting_lines
from conftest import ask, send, upsert, withdraw


@pytest.mark.parametrize("excerpt,expected", [
    ("Payment terms: net 30 days.", [("Payment terms: net 30 days.", 30)]),
    ("Intro.\nPayment terms: net 45 days.\nOutro.", [("Payment terms: net 45 days.", 45)]),
    ("Intro.\r\nPayment terms: net 45 days.\r\n", [("Payment terms: net 45 days.", 45)]),
    ("Payment terms: net 0 days.", []),                     # not positive
    ("Payment terms: net 030 days.", []),                   # leading zero: not canonical
    ("Payment terms: net -5 days.", []),
    ("Payment terms: net 30 days", []),                     # missing period
    ("payment terms: net 30 days.", []),                    # wrong case
    ("Payment terms: net 30 days. Extra", []),              # not the whole line
    ("See: Payment terms: net 30 days.", []),               # embedded mid-line
    (" Payment terms: net 30 days.", []),                   # leading space
    ("Payment terms: net ٣ days.", []),                     # non-ASCII digit
    ("A review was requested 10 days ago. Payment terms will be confirmed later.", []),
    ("Payment terms: net 30 days.\nPayment terms: net 60 days.",
     [("Payment terms: net 30 days.", 30), ("Payment terms: net 60 days.", 60)]),
])
def test_supporting_lines(excerpt, expected):
    assert supporting_lines(excerpt) == expected


def test_answered_with_exact_citation(client):
    send(client, "alder_feed", upsert("e1", "d1", 1, excerpt="Header.\nPayment terms: net 30 days."))
    r = ask(client, "alder_ops", "Kite Bearings")
    assert r.status_code == 200
    assert r.json() == {"status": "answered", "net_days": 30, "citations": [
        {"document_id": "d1", "revision": 1, "line": "Payment terms: net 30 days."}]}


def test_agreeing_documents_cite_all(client):
    send(client, "alder_feed", upsert("e1", "d1", 1))
    send(client, "alder_feed", upsert("e2", "d2", 4))
    body = ask(client, "alder_ops", "Kite Bearings").json()
    assert body["status"] == "answered" and body["net_days"] == 30
    assert [(c["document_id"], c["revision"]) for c in body["citations"]] == [("d1", 1), ("d2", 4)]


def test_newer_revision_replaces_its_own_document_only(client):
    send(client, "alder_feed", upsert("e1", "d1", 1, excerpt="Payment terms: net 30 days."))
    send(client, "alder_feed", upsert("e2", "d2", 1, excerpt="Payment terms: net 45 days."))
    assert ask(client, "alder_ops", "Kite Bearings").json()["status"] == "conflicting_evidence"

    # d1's newer revision agrees with d2 -> answered. d2 is NOT overruled by d1 being "newer".
    send(client, "alder_feed", upsert("e3", "d1", 2, excerpt="Payment terms: net 45 days."))
    body = ask(client, "alder_ops", "Kite Bearings").json()
    assert body["status"] == "answered" and body["net_days"] == 45
    assert [(c["document_id"], c["revision"]) for c in body["citations"]] == [("d1", 2), ("d2", 1)]


def test_conflicting_evidence_has_citations_and_no_value(client):
    send(client, "alder_feed", upsert("e1", "d1", 1, excerpt="Payment terms: net 30 days."))
    send(client, "alder_feed", upsert("e2", "d2", 1, excerpt="Payment terms: net 60 days."))
    body = ask(client, "alder_ops", "Kite Bearings").json()
    assert body["status"] == "conflicting_evidence" and body["net_days"] is None
    assert len(body["citations"]) == 2


def test_conflict_inside_one_document(client):
    send(client, "alder_feed", upsert("e1", "d1", 1,
                                      excerpt="Payment terms: net 30 days.\nPayment terms: net 60 days."))
    assert ask(client, "alder_ops", "Kite Bearings").json()["status"] == "conflicting_evidence"


def test_no_supporting_line_is_insufficient(client):
    send(client, "alder_feed", upsert("e1", "d1", 1, supplier="Cedar Components",
                                      excerpt="A review was requested 10 days ago. Payment terms will be confirmed later."))
    assert ask(client, "alder_finance", "Cedar Components").json() == {
        "status": "insufficient_evidence", "net_days": None, "citations": []}


def test_withdrawn_document_never_falls_back(client):
    send(client, "alder_feed", upsert("e1", "d1", 1))
    send(client, "alder_feed", withdraw("e2", "d1", 2))
    assert ask(client, "alder_finance", "Kite Bearings").json()["status"] == "insufficient_evidence"


def test_restricted_latest_revision_never_falls_back_to_older_visible_one(client):
    send(client, "alder_feed", upsert("e1", "d1", 1, visibility="operations", excerpt="Payment terms: net 30 days."))
    send(client, "alder_feed", upsert("e2", "d1", 2, visibility="finance", excerpt="Payment terms: net 45 days."))
    assert ask(client, "alder_ops", "Kite Bearings").json()["status"] == "insufficient_evidence"
    assert ask(client, "alder_finance", "Kite Bearings").json()["net_days"] == 45


def test_hidden_evidence_and_unknown_supplier_look_identical(client):
    send(client, "alder_feed", upsert("e1", "d1", 1, supplier="Wren Plastics", visibility="finance"))
    hidden = ask(client, "alder_ops", "Wren Plastics")
    absent = ask(client, "alder_ops", "No Such Supplier")
    assert hidden.status_code == absent.status_code == 200
    assert hidden.json() == absent.json()


@pytest.mark.parametrize("supplier", ["Kite Bearings", "kite bearings", "  KITE BEARINGS  ", "\tKite Bearings\n"])
def test_supplier_match_is_case_insensitive_and_trimmed(client, supplier):
    send(client, "alder_feed", upsert("e1", "d1", 1))
    assert ask(client, "alder_ops", supplier).json()["status"] == "answered"


@pytest.mark.parametrize("supplier", ["Kite", "Kite Bearings Ltd", "KiteBearings"])
def test_supplier_match_is_exact(client, supplier):
    send(client, "alder_feed", upsert("e1", "d1", 1))
    assert ask(client, "alder_ops", supplier).json()["status"] == "insufficient_evidence"


@pytest.mark.parametrize("question", ["What are the payment terms?", "  what ARE the payment TERMS?  "])
def test_supported_question_variants(client, question):
    send(client, "alder_feed", upsert("e1", "d1", 1))
    assert ask(client, "alder_ops", "Kite Bearings", question).json()["status"] == "answered"


@pytest.mark.parametrize("question", ["What are the payment terms", "Who is the supplier?", "What are the  payment terms?"])
def test_out_of_scope_question_is_422(client, question):
    r = ask(client, "alder_ops", "Kite Bearings", question)
    assert r.status_code == 422 and r.json()["error"] == "unsupported_question"


@pytest.mark.parametrize("body", [{}, {"supplier": "Kite Bearings"}, {"supplier": 1, "question": "What are the payment terms?"},
                                  {"supplier": "", "question": "What are the payment terms?"},
                                  {"supplier": "K", "question": "What are the payment terms?", "company": "birch"}])
def test_malformed_answer_request_is_422(client, body):
    from conftest import hdr
    assert client.post("/answers", json=body, headers=hdr("alder_ops")).status_code == 422
