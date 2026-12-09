"""Print a token for the local connector (AUTH_MODE=dev only).

    docker compose exec mcp python -m app.dev_token [--oid <guid>] [--minutes 60]
"""
from __future__ import annotations

import argparse

from .auth import mint_dev_token
from .settings import load_settings


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--oid", default="11111111-1111-1111-1111-111111111111")
    parser.add_argument("--minutes", type=int, default=60)
    args = parser.parse_args()
    settings = load_settings()
    if settings.auth_mode != "dev":
        raise SystemExit("dev tokens only work with AUTH_MODE=dev")
    print(mint_dev_token(settings, oid=args.oid, lifetime_s=args.minutes * 60))


if __name__ == "__main__":
    main()
