"""Read-only smoke check for a deployment. Writes nothing.

  python scripts/smoke.py --base-url https://<app>.vercel.app

Checks: process up, database reachable and migrated (/readyz runs SELECT 1 and
reads alembic_version on the deployed database), auth rejects bad callers, and a
reader gets a well-formed answer (which reads the documents table).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import auth, load_tokens  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--tokens", default=str(ROOT / ".secrets" / "demo_tokens.env"))
    ap.add_argument("--supplier", default="Kite Bearings")
    args = ap.parse_args()
    tokens = load_tokens(args.tokens)
    results: list[tuple[str, bool, str]] = []

    with httpx.Client(base_url=args.base_url, timeout=30) as c:
        r = c.get("/healthz")
        results.append(("healthz", r.status_code == 200, f"{r.status_code}"))

        r = c.get("/readyz")
        body = r.json()
        results.append(("readyz (SELECT 1 + schema version on DB)", r.status_code == 200 and body.get("status") == "ready",
                        f"{r.status_code} db={body.get('database')} schema={body.get('schema_version')}"))

        r = c.post("/answers", json={"supplier": args.supplier, "question": "What are the payment terms?"})
        results.append(("no token -> 401", r.status_code == 401, f"{r.status_code}"))

        r = c.post("/events", json={}, headers=auth(tokens["alder_ops"]))
        results.append(("reader token on /events -> 403", r.status_code == 403, f"{r.status_code}"))

        r = c.post("/answers", json={"supplier": args.supplier, "question": "What are the payment terms?"},
                   headers=auth(tokens["alder_finance"]))
        body = r.json()
        shape_ok = r.status_code == 200 and body.get("status") in (
            "answered", "insufficient_evidence", "conflicting_evidence") and "citations" in body
        results.append(("answer reads from DB", shape_ok,
                        f"{r.status_code} status={body.get('status')} citations={len(body.get('citations', []))}"))

    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name:<42} {detail}")
    all_ok = all(ok for _, ok, _ in results)
    print("SMOKE " + ("PASS" if all_ok else "FAIL"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
