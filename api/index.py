"""Vercel entrypoint. Vercel's Python runtime serves the ASGI `app` object."""

from app.main import app  # noqa: F401
