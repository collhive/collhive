#!/usr/bin/env bash
# CollHive — the old entry point, kept as a stand-in. All of the work moved into
# collhive.sh (`collhive.sh update`); this file only makes sure collhive.sh is here and
# runs it with every argument unchanged, so cron jobs and habits that call ./update.sh keep
# working. `collhive.sh update` replaces both files from the release it installs.
set -euo pipefail

# The release this stand-in was shipped with, e.g. 1.4.0. The release workflow rewrites this
# one line in the copy it attaches (release-qa.yml); a checkout keeps "unreleased".
COLLHIVE_SH_VERSION="unreleased"

here=$(cd "$(dirname "$(readlink -f "$0" 2>/dev/null || echo "$0")")" && pwd)

if [[ ! -f "$here/collhive.sh" ]]; then
  # Fetched from the SAME release this stand-in came from, then checked against that
  # release's SHA256SUMS before it can run.
  if [[ ! "$COLLHIVE_SH_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "[collhive] ERROR: collhive.sh is not next to update.sh, and this copy of update.sh does not know its release. Download collhive.sh from https://github.com/collhive/collhive/releases/latest/download/collhive.sh" >&2
    exit 1
  fi
  base="https://github.com/collhive/collhive/releases/download/v${COLLHIVE_SH_VERSION}"
  tmp=$(mktemp -d "$here/.collhive-fetch-XXXXXX")
  trap 'rm -rf "$tmp"' EXIT
  echo "[collhive] collhive.sh is not next to update.sh -- fetching it from release v${COLLHIVE_SH_VERSION}." >&2
  for name in collhive.sh SHA256SUMS; do
    curl -fsSL --connect-timeout 10 --max-time 300 -o "$tmp/$name" "$base/$name" \
      || { echo "[collhive] ERROR: could not download $name from $base" >&2; exit 1; }
  done
  line=$(grep -E '^[0-9a-fA-F]{64}[[:space:]]+[*]?collhive\.sh$' "$tmp/SHA256SUMS" | head -n1 || true)
  [[ -n "$line" ]] || { echo "[collhive] ERROR: SHA256SUMS has no entry for collhive.sh -- refusing to run it." >&2; exit 1; }
  printf '%s\n' "$line" > "$tmp/check"
  (cd "$tmp" && sha256sum -c check >/dev/null 2>&1) \
    || { echo "[collhive] ERROR: collhive.sh does not match SHA256SUMS -- refusing to run it." >&2; exit 1; }
  chmod +x "$tmp/collhive.sh"
  mv "$tmp/collhive.sh" "$here/collhive.sh"
  rm -rf "$tmp"
  trap - EXIT
fi

exec "$here/collhive.sh" update "$@"
