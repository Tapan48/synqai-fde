"""HTTP layer. Business logic lives in app/ingest.py and app/answers.py.

Request order for both POST endpoints: authenticate -> size check -> strict
JSON validation -> one database transaction. Authentication runs first, so an
unauthenticated caller learns nothing about validation rules.
"""

from __future__ import annotations

import logging

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.answers import UnsupportedQuestion, answer
from app.auth import require_feed, require_reader
from app.config import EXPECTED_SCHEMA_VERSION, MAX_BODY_BYTES, Principal
from app.db import get_engine
from app.ingest import ConflictError, ingest_event_with_race_check
from app.schemas import AnswerIn, EventIn

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("synqai.api")

app = FastAPI(title="Synq AI payment-terms pilot", version="1.0.0")


# ---------- error shapes -------------------------------------------------------


@app.exception_handler(HTTPException)
async def _http_error(_: Request, exc: HTTPException):
    body = exc.detail if isinstance(exc.detail, dict) else {"error": str(exc.detail)}
    return JSONResponse(status_code=exc.status_code, content=body, headers=exc.headers)


def _validation_response(exc: ValidationError) -> JSONResponse:
    # Report where and why, but never echo the submitted values back or into logs.
    problems = [
        {"field": ".".join(str(p) for p in e["loc"]) or "body", "problem": e["msg"]}
        for e in exc.errors(include_input=False, include_url=False)
    ]
    return JSONResponse(status_code=422, content={"error": "invalid_request", "problems": problems})


def _db_unavailable(exc: DBAPIError) -> JSONResponse:
    log.error("database error: %s", type(exc.orig).__name__ if exc.orig else type(exc).__name__)
    return JSONResponse(
        status_code=503,
        content={"error": "database_unavailable", "retryable": True},
        headers={"Retry-After": "1"},
    )


async def _read_body(request: Request) -> bytes | JSONResponse:
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content={"error": "body_too_large"})
    return body


# ---------- endpoints ----------------------------------------------------------


@app.get("/")
def index():
    """Landing response so opening the base URL in a browser explains the service."""
    return {
        "service": "Synq AI payment-terms pilot",
        "endpoints": {
            "GET /healthz": "process is up",
            "GET /readyz": "database reachable and migrated",
            "POST /events": "feed credential; one document event per request",
            "POST /answers": 'reader credential; {"supplier": "...", "question": "What are the payment terms?"}',
        },
        "auth": "Authorization: Bearer <token> (demo tokens are shared privately)",
    }


@app.get("/healthz")
def healthz():
    """Process is up. Does not touch the database."""
    return {"status": "ok"}


@app.get("/readyz")
def readyz():
    """Database reachable and migrated to the version this build expects."""
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one_or_none()
            db_name = conn.execute(text("SELECT current_database()")).scalar_one()
    except DBAPIError as exc:
        return _db_unavailable(exc)
    ready = version == EXPECTED_SCHEMA_VERSION
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ready" if ready else "not_ready",
            "database": db_name,
            "schema_version": version,
            "expected_schema_version": EXPECTED_SCHEMA_VERSION,
        },
    )


@app.post("/events")
async def post_event(request: Request, principal: Principal = Depends(require_feed)):
    body = await _read_body(request)
    if isinstance(body, JSONResponse):
        return body
    try:
        event = EventIn.model_validate_json(body)
    except ValidationError as exc:
        return _validation_response(exc)

    try:
        result = await run_in_threadpool(ingest_event_with_race_check, principal, event)
    except ConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={"error": "conflict", "reason": exc.reason, "message": exc.message,
                     "event_id": event.event_id, "document_id": event.document_id,
                     "revision": event.revision},
        )
    except DBAPIError as exc:
        return _db_unavailable(exc)

    return JSONResponse(status_code=200, content=result.body())


@app.post("/answers")
async def post_answer(request: Request, principal: Principal = Depends(require_reader)):
    body = await _read_body(request)
    if isinstance(body, JSONResponse):
        return body
    try:
        req = AnswerIn.model_validate_json(body)
    except ValidationError as exc:
        return _validation_response(exc)

    try:
        result = await run_in_threadpool(answer, principal, req.supplier, req.question)
    except UnsupportedQuestion:
        return JSONResponse(
            status_code=422,
            content={"error": "unsupported_question",
                     "supported_questions": ["What are the payment terms?"]},
        )
    except DBAPIError as exc:
        return _db_unavailable(exc)

    log.info("answer company=%s reader=%s status=%s citations=%d",
             principal.company, principal.identity, result["status"], len(result["citations"]))
    return result
