"""Runtime settings, read from environment variables.

Secrets (database URLs, token hashes) only ever come from the environment:
never from source control, never from request bodies.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache

# Must match the newest Alembic revision id in migrations/versions/.
# /readyz reports "not ready" if the database is on any other version.
EXPECTED_SCHEMA_VERSION = "0001"

# Requests bigger than this are rejected with 413 before parsing.
MAX_BODY_BYTES = 64 * 1024


def normalize_db_url(url: str) -> str:
    """Make sure SQLAlchemy uses the psycopg 3 driver.

    Neon hands out URLs starting with postgres:// or postgresql://.
    """
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


@dataclass(frozen=True)
class Principal:
    """Who is calling. Derived only from the bearer token."""

    identity: str  # e.g. "alder_feed", "birch_finance"
    company: str  # e.g. "alder"
    role: str  # "feed" or "reader"
    scope: str | None  # readers only: "operations" or "finance"


@dataclass(frozen=True)
class Settings:
    database_url: str
    null_pool: bool
    tokens: dict[str, Principal]  # sha256 hex of token -> principal


def _parse_tokens(raw: str) -> dict[str, Principal]:
    data = json.loads(raw or "{}")
    if not isinstance(data, dict):
        raise ValueError("AUTH_TOKENS_JSON must be a JSON object")
    out: dict[str, Principal] = {}
    for token_hash, p in data.items():
        role = p["role"]
        scope = p.get("scope")
        if role not in ("feed", "reader"):
            raise ValueError(f"bad role for {p.get('identity')}")
        if role == "reader" and scope not in ("operations", "finance"):
            raise ValueError(f"reader {p.get('identity')} needs scope operations|finance")
        out[token_hash.lower()] = Principal(
            identity=p["identity"], company=p["company"], role=role, scope=scope
        )
    return out


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    pool = os.environ.get("DB_POOL", "").strip().lower()
    # Vercel functions are short-lived: never keep pooled connections there.
    null_pool = pool == "null" or bool(os.environ.get("VERCEL"))
    return Settings(
        database_url=normalize_db_url(url),
        null_pool=null_pool,
        tokens=_parse_tokens(os.environ.get("AUTH_TOKENS_JSON", "{}")),
    )
