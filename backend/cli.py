"""Host CLI for local-account administration.

Usage:
    python -m backend.cli bootstrap-admin --email admin@example.com

Idempotent: re-running for the same email reuses the existing bootstrap
admin user and mints a FRESH one-time setup link, invalidating any prior
unused one — see ``backend.services.auth_local.mint_bootstrap_admin``.
This is the manual counterpart to the automatic first-boot seed
(``backend.db.seed.seed_bootstrap_admin``), used to recover a lost setup
link or to bootstrap an admin on a deployment that never set
``BOOTSTRAP_ADMIN_EMAIL`` before its first boot.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

# MUST run before any backend.* import that reads env vars at module load
# time — mirrors backend/main.py's own ordering.
from backend.env import load_backend_env

load_backend_env()


async def _bootstrap_admin(email: str) -> int:
    from backend.services.auth_local import mint_bootstrap_admin
    from backend.services.auth_web import get_public_url_value
    from backend.services.errors import InternalStateError

    try:
        public_url = await get_public_url_value()
        result = await mint_bootstrap_admin(email, public_url=public_url)
    except InternalStateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    action = "Created" if result.created else "Reissued setup link for existing"
    print(f"{action} bootstrap admin: {result.email}")
    if result.requested_email != result.email:
        print(
            f"Note: a bootstrap admin already exists ({result.email}) — exactly one can "
            f"exist, so this did NOT create a second account for {result.requested_email}. "
            "Re-issuing the setup link for the existing account instead."
        )
    print("Setup link (one-time — use it now, it will not be shown again):")
    print(f"  {result.setup_link}")
    print(f"The same token also works at <admin portal origin>/admin/setup/{result.setup_token}.")
    print("Sign in at the admin portal once the password is set.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)

    bootstrap = subparsers.add_parser(
        "bootstrap-admin", help="Create (or reissue a setup link for) the local admin user"
    )
    bootstrap.add_argument("--email", required=True, help="Admin's email address")

    args = parser.parse_args(argv)

    if args.command == "bootstrap-admin":
        return asyncio.run(_bootstrap_admin(args.email))

    parser.error(f"unknown command: {args.command}")  # pragma: no cover - argparse enforces choices
    return 2


if __name__ == "__main__":
    sys.exit(main())
