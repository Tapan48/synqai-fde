"""Generate demo credentials.

Writes:
  .secrets/demo_tokens.env   plaintext tokens, for YOU and the scripts (gitignored)
  .secrets/auth_tokens.json  sha256(token) -> identity/company/role/scope, the
                             value of the server's AUTH_TOKENS_JSON env var

Tokens are never printed. Re-running rotates every token.

Usage: python scripts/gen_credentials.py [--out .secrets]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
from pathlib import Path

IDENTITIES = [
    # identity,        company, role,     scope
    ("alder_feed",     "alder", "feed",   None),
    ("birch_feed",     "birch", "feed",   None),
    ("alder_ops",      "alder", "reader", "operations"),
    ("alder_finance",  "alder", "reader", "finance"),
    ("birch_ops",      "birch", "reader", "operations"),
    ("birch_finance",  "birch", "reader", "finance"),
]


def generate() -> tuple[dict[str, str], dict[str, dict]]:
    tokens: dict[str, str] = {}
    hashed: dict[str, dict] = {}
    for identity, company, role, scope in IDENTITIES:
        token = "sq_" + secrets.token_urlsafe(32)
        tokens[identity] = token
        entry = {"identity": identity, "company": company, "role": role}
        if scope:
            entry["scope"] = scope
        hashed[hashlib.sha256(token.encode()).hexdigest()] = entry
    return tokens, hashed


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=".secrets")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    tokens, hashed = generate()

    env_path = out / "demo_tokens.env"
    env_path.write_text("".join(f"{k.upper()}_TOKEN={v}\n" for k, v in tokens.items()))
    os.chmod(env_path, 0o600)

    json_path = out / "auth_tokens.json"
    json_path.write_text(json.dumps(hashed, separators=(",", ":")))
    os.chmod(json_path, 0o600)

    print(f"wrote {env_path} (plaintext tokens, keep private)")
    print(f"wrote {json_path} (hashes only: set it as AUTH_TOKENS_JSON on the server)")
    print("identities: " + ", ".join(i[0] for i in IDENTITIES))


if __name__ == "__main__":
    main()
