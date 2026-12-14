#!/usr/bin/env python3
"""Derive the customer-facing docker-compose.yml from docker-compose.prod.yml.

The published compose must differ from the one
we develop and test against in exactly two ways:

  1. No ``build:`` sections   — customers pull images, they do not build them.
  2. Pinned ``image:`` refs   — ``ghcr.io/<owner>/collhive-<svc>:<version>``
                                instead of ``collhive-<svc>:local``.

Everything else -- service topology, environment blocks, healthchecks, volumes,
and crucially the COMMENTS -- must carry across byte-identical. Those comments
are load-bearing operator documentation (the BACKEND_URL two-consumer note
alone is the difference between a working employee web app and a broken one),
so this is a line-based transform rather than a YAML round-trip: PyYAML would
drop every comment, and a comment-preserving parser (ruamel) is not a
dependency.

Deriving instead of maintaining a second checked-in file is deliberate. A
hand-maintained release compose is a second source of truth that silently
drifts from the one that actually gets tested; this cannot.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# Service name -> the local image tag it carries in docker-compose.prod.yml.
# Services absent from this map (postgres, caddy) are upstream images and are
# left exactly as they are.
FIRST_PARTY = {
    "backend": "collhive-backend",
    "studio": "collhive-studio",
    "web": "collhive-web",
}

HEADER = """# CollHive — published production compose stack.
#
# GENERATED FILE — do not hand-edit. Derived from docker-compose.prod.yml by
# scripts/make-release-compose.py at release time, so it can never
# drift from the compose file we actually build and test against.
#
# Differences from the development compose, and the only ones:
#   - no `build:` sections — you pull these images, you do not build them
#   - `image:` refs pinned to this exact release
#
# Release: {version}
#
# The images are public on the GitHub Container Registry, so pulling them needs
# no registry login and no token:
#
#   cp .env.example .env    # fill it in — see the KEY CUSTODY warning at the top
#   docker compose pull
#   docker compose up -d
#
# To upgrade, replace this file with the one from the newer release and repeat
# `docker compose pull && docker compose up -d`. Read DEPLOYMENT.md's
# "Upgrading: never rotate keys" first — regenerating PGCRYPTO_KEY or
# MESSAGE_ENCRYPTION_KEY during an upgrade silently destroys all encrypted data.
#
# NOTE ON THE COMMENTS BELOW: they are carried over verbatim from the compose
# file these images were built and tested with. Where one refers to something
# happening "at build time" or points "above" to a build argument, it is
# describing how the published image was produced — not something you can
# configure here. Those settings are already baked in. Comments about RUN-time
# environment variables do apply to you.
"""


def transform(source: str, *, owner: str, version: str) -> str:
    out: list[str] = []
    lines = source.splitlines()
    i = 0
    dropped_builds = 0
    pinned: dict[str, str] = {}

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # Drop a `build:` block: the key plus every following line indented
        # deeper than it. Blank lines inside the block are consumed too.
        if stripped == "build:":
            build_indent = len(line) - len(line.lstrip())
            i += 1
            while i < len(lines):
                nxt = lines[i]
                if not nxt.strip():
                    # A blank line only belongs to the block if the block
                    # continues after it.
                    lookahead = i + 1
                    while lookahead < len(lines) and not lines[lookahead].strip():
                        lookahead += 1
                    if lookahead < len(lines):
                        ahead = lines[lookahead]
                        if len(ahead) - len(ahead.lstrip()) > build_indent:
                            i = lookahead
                            continue
                    break
                if len(nxt) - len(nxt.lstrip()) <= build_indent:
                    break
                i += 1
            dropped_builds += 1
            continue

        # Repoint a first-party image ref at the released GHCR tag.
        m = re.match(r"^(\s*image:\s*)([A-Za-z0-9._/-]+):local\s*$", line)
        if m:
            local_name = m.group(2)
            svc = next((s for s, img in FIRST_PARTY.items() if img == local_name), None)
            if svc is None:
                raise SystemExit(
                    f"error: unrecognised first-party image {local_name!r}. "
                    f"Add it to FIRST_PARTY in {Path(__file__).name} or this "
                    f"release would ship an unpullable reference."
                )
            ref = f"ghcr.io/{owner}/{local_name}:{version}"
            out.append(f"{m.group(1)}{ref}")
            pinned[svc] = ref
            i += 1
            continue

        out.append(line)
        i += 1

    missing = sorted(set(FIRST_PARTY) - set(pinned))
    if missing:
        raise SystemExit(
            f"error: no `image: <name>:local` line found for service(s) {missing}. "
            f"docker-compose.prod.yml has changed shape; this script must be "
            f"updated before the release is safe to publish."
        )
    if dropped_builds != len(FIRST_PARTY):
        raise SystemExit(
            f"error: dropped {dropped_builds} build: block(s), expected "
            f"{len(FIRST_PARTY)}. Refusing to publish a compose that may still "
            f"ask customers to build from source they do not have."
        )

    body = "\n".join(out).lstrip("\n")
    # Strip the development header (everything up to the first service key),
    # replacing it with the published one.
    body = re.sub(r"\A(?:#.*\n|\n)*", "", body)
    return HEADER.format(version=version) + "\n" + body + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", required=True, help="release version, e.g. 0.0.1")
    ap.add_argument("--owner", required=True, help="GHCR owner, e.g. your-org")
    ap.add_argument("--source", default="docker-compose.prod.yml")
    ap.add_argument("-o", "--output", required=True)
    args = ap.parse_args()

    if not re.fullmatch(r"\d+\.\d+\.\d+", args.version):
        raise SystemExit(f"error: version {args.version!r} is not X.Y.Z")

    result = transform(Path(args.source).read_text(), owner=args.owner, version=args.version)

    # Fail loudly rather than publish something Compose cannot parse.
    try:
        import yaml

        parsed = yaml.safe_load(result)
    except ImportError:
        print("warning: PyYAML unavailable — skipping parse check", file=sys.stderr)
        parsed = None

    if parsed is not None:
        services = parsed.get("services", {})
        for svc in FIRST_PARTY:
            if "build" in services.get(svc, {}):
                raise SystemExit(f"error: service {svc!r} still has a build: section")
            if not str(services.get(svc, {}).get("image", "")).startswith("ghcr.io/"):
                raise SystemExit(f"error: service {svc!r} image is not a ghcr.io ref")

    Path(args.output).write_text(result)
    print(f"wrote {args.output} (version {args.version}, owner {args.owner})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
