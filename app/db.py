"""Database engine.

Design note: the app never relies on session state. Every lock it takes is
transaction-scoped (pg_advisory_xact_lock, SELECT ... FOR UPDATE) and released
at COMMIT/ROLLBACK, and prepared statements are disabled. That makes it safe
behind Neon's pooled endpoint (PgBouncer in transaction mode).
"""

from __future__ import annotations

from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    s = get_settings()
    kwargs: dict = {
        "pool_pre_ping": True,
        # PgBouncer transaction mode cannot keep server-side prepared statements.
        "connect_args": {"prepare_threshold": None, "connect_timeout": 10},
    }
    if s.null_pool:
        kwargs["poolclass"] = NullPool
    else:
        kwargs["pool_size"] = 10
        kwargs["max_overflow"] = 10
    return create_engine(s.database_url, **kwargs)


def reset_engine() -> None:
    """Used by tests after changing environment variables."""
    if get_engine.cache_info().currsize:
        get_engine().dispose()
    get_engine.cache_clear()
    get_settings.cache_clear()
