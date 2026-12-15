"""Replay a fixture file against a running service, one event per request.

Each line is {"feed": "<label>", "event": {...}}. Only "event" is sent, using
the token of that feed label. Expected errors (like the intentional 409) do not
stop the replay.

  python scripts/replay.py --base-url http://localhost:8000
  python scripts/replay.py --base-url https://<app>.vercel.app --check   # fresh DB only

--check compares every event result and the fixture answer table with
fixtures/events.expected.json and exits 1 on any mismatch.
"""

from __future__ import annotations

import argparse
import json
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
    ap.add_argument("--fixture", default=str(ROOT / "fixtures" / "events.jsonl"))
    ap.add_argument("--expected", default=str(ROOT / "fixtures" / "events.expected.json"))
    ap.add_argument("--check", action="store_true", help="assert results (fresh database only)")
    args = ap.parse_args()

    tokens = load_tokens(args.tokens)
    expected = json.loads(Path(args.expected).read_text()) if args.check else None
    failures = 0

    with httpx.Client(base_url=args.base_url, timeout=30) as client:
        print(f"{'line':>4}  {'feed':<11} {'event_id':<9} {'document':<9} {'rev':>3}  http  status")
        for n, raw in enumerate(Path(args.fixture).read_text().splitlines(), start=1):
            if not raw.strip():
                continue
            row = json.loads(raw)
            feed, event = row["feed"], row["event"]
            r = client.post("/events", json=event, headers=auth(tokens[feed]))
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            status = body.get("status") or body.get("reason") or body.get("error")
            mark = ""
            if expected:
                exp = expected["events"][n - 1]
                exp_status = exp["status"]
                ok = r.status_code == exp["http"] and (exp_status is None or body.get("status") == exp_status)
                mark = "  ok" if ok else f"  MISMATCH (expected {exp['http']} {exp_status})"
                failures += 0 if ok else 1
            print(f"{n:>4}  {feed:<11} {event['event_id']:<9} {event['document_id']:<9} "
                  f"{event['revision']:>3}  {r.status_code}   {status}{mark}")

        if expected:
            print("\nanswers")
            for case in expected["answers"]:
                r = client.post(
                    "/answers",
                    json={"supplier": case["supplier"], "question": "What are the payment terms?"},
                    headers=auth(tokens[case["reader"]]),
                )
                body = r.json()
                cited = [[c["document_id"], c["revision"]] for c in body.get("citations", [])]
                ok = (r.status_code == 200 and body.get("status") == case["status"]
                      and body.get("net_days") == case["net_days"] and cited == case["cited"])
                failures += 0 if ok else 1
                print(f"  {case['reader']:<14} {case['supplier']!r:<20} -> {body.get('status'):<22} "
                      f"net_days={body.get('net_days')} cited={cited}{'  ok' if ok else '  MISMATCH'}")

    if expected:
        print(f"\n{'PASS' if failures == 0 else 'FAIL'}: {failures} mismatch(es)")
        return 1 if failures else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
