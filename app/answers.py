"""POST /answers: payment terms for a supplier, with cited evidence.

Rules:
- Only the reader's own company.
- Only each document's CURRENT revision (the documents table). Older revisions
  are never consulted, so a withdrawn or newly-restricted document can never
  leak evidence through its history.
- Operations readers see visibility=operations; finance readers see both.
- An excerpt supports an answer only through a whole line of the exact form
  "Payment terms: net N days." with N a positive integer.
- Unknown supplier and "evidence exists but you cannot see it" produce the same
  response, so a reader cannot probe for restricted documents.
"""

from __future__ import annotations

import re

from sqlalchemy import text

from app.config import Principal
from app.db import get_engine
from app.ingest import normalize_supplier

SUPPORTED_QUESTION = "what are the payment terms?"

# Whole line, positive integer without leading zeros, ASCII digits only.
TERMS_LINE = re.compile(r"Payment terms: net ([1-9][0-9]*) days\.")
LINE_SPLIT = re.compile(r"\r\n|\n|\r")

VISIBLE_TO = {
    "operations": ["operations"],
    "finance": ["operations", "finance"],
}


class UnsupportedQuestion(Exception):
    pass


def is_supported_question(question: str) -> bool:
    return question.strip().lower() == SUPPORTED_QUESTION


def supporting_lines(excerpt: str) -> list[tuple[str, int]]:
    """Return (exact line, N) for every line that states payment terms."""
    found = []
    for line in LINE_SPLIT.split(excerpt):
        m = TERMS_LINE.fullmatch(line)
        if m:
            found.append((line, int(m.group(1))))
    return found


def answer(principal: Principal, supplier: str, question: str) -> dict:
    if not is_supported_question(question):
        raise UnsupportedQuestion()

    supplier_norm = normalize_supplier(supplier)
    with get_engine().connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT document_id, current_revision, excerpt
                FROM documents
                WHERE company = :c
                  AND supplier_norm = :s
                  AND NOT is_withdrawn
                  AND visibility = ANY(:visible)
                ORDER BY document_id
                """
            ),
            {"c": principal.company, "s": supplier_norm, "visible": VISIBLE_TO[principal.scope]},
        ).all()

    citations = []
    values = set()
    for row in rows:
        for line, days in supporting_lines(row.excerpt):
            citations.append(
                {"document_id": row.document_id, "revision": row.current_revision, "line": line}
            )
            values.add(days)

    if not citations:
        return {"status": "insufficient_evidence", "net_days": None, "citations": []}
    if len(values) == 1:
        return {"status": "answered", "net_days": values.pop(), "citations": citations}
    return {"status": "conflicting_evidence", "net_days": None, "citations": citations}
