"""Shared helpers for the CLI scripts."""

from __future__ import annotations

import os
from pathlib import Path


def load_tokens(path: str) -> dict[str, str]:
    """Read .secrets/demo_tokens.env -> {"alder_feed": "sq_...", ...}.

    Environment variables like ALDER_FEED_TOKEN override the file, which lets
    CI or a reviewer supply tokens without a file.
    """
    tokens: dict[str, str] = {}
    p = Path(path)
    if p.exists():
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.endswith("_TOKEN"):
                tokens[key[: -len("_TOKEN")].lower()] = value.strip()
    for key, value in os.environ.items():
        if key.endswith("_TOKEN") and key[: -len("_TOKEN")].lower() in (
            "alder_feed", "birch_feed", "alder_ops", "alder_finance", "birch_ops", "birch_finance"
        ):
            tokens[key[: -len("_TOKEN")].lower()] = value
    return tokens


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
