"""Bearer-token authentication.

The server stores only sha256(token) -> {identity, company, role, scope}.
Company and role are never read from the request body.
"""

from __future__ import annotations

import hashlib
import hmac

from fastapi import Depends, HTTPException, Request

from app.config import Principal, get_settings


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _lookup(token: str) -> Principal | None:
    presented = hash_token(token)
    found: Principal | None = None
    # Compare against every stored hash so timing does not reveal a partial match.
    for stored, principal in get_settings().tokens.items():
        if hmac.compare_digest(stored, presented):
            found = principal
    return found


def current_principal(request: Request) -> Principal:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=401,
            detail={"error": "unauthenticated"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    principal = _lookup(token.strip())
    if principal is None:
        raise HTTPException(
            status_code=401,
            detail={"error": "unauthenticated"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


def require_feed(principal: Principal = Depends(current_principal)) -> Principal:
    if principal.role != "feed":
        raise HTTPException(status_code=403, detail={"error": "forbidden", "reason": "feed credential required"})
    return principal


def require_reader(principal: Principal = Depends(current_principal)) -> Principal:
    if principal.role != "reader":
        raise HTTPException(status_code=403, detail={"error": "forbidden", "reason": "reader credential required"})
    return principal
