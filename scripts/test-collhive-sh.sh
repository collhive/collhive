#!/usr/bin/env bash
# scripts/test-collhive-sh.sh — exercises collhive.sh (`update`, and `install`) end to end with --dry-run and --assets-dir, against fake deployment
# directories and a stub docker/curl on PATH (a shell function recording every call). No
# bats dependency, plain bash -- each test is a function; a PASS/FAIL tally prints at the
# end and the script exits 1 if anything failed.
#
# Deliberately NO `set -e`: this harness's own job is to observe update.sh
# failing in controlled ways and keep going -- a `set -e`-triggered early exit here would
# silently drop every test after the one that tripped it, with no FAIL line and no tally.
# Every assertion helper below reports via `fail()` and returns normally; the loop over all
# tests always runs to completion. `set -u`/`pipefail` stay on (undefined vars and a failed
# pipe stage are still bugs in the HARNESS, not signal from update.sh under test).
#
# Run from anywhere; every path below is resolved relative to the repo root.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
COLLHIVE_SH="$REPO_ROOT/collhive.sh"

[[ -f "$COLLHIVE_SH" ]] || { echo "FATAL: $COLLHIVE_SH not found" >&2; exit 1; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

PASS_COUNT=0
FAIL_COUNT=0
CURRENT_TEST=""

fail() {
  FAIL_COUNT=$((FAIL_COUNT + 1))
  printf 'FAIL: %s -- %s\n' "$CURRENT_TEST" "$*" >&2
}

# --- assertion helpers (never abort the suite -- see the file header) ----------------------

assert_eq() {
  local got="$1" want="$2" what="$3"
  [[ "$got" == "$want" ]] || fail "$what: got [$got], want [$want]"
}

assert_contains() {
  local haystack="$1" needle="$2" what="$3"
  [[ "$haystack" == *"$needle"* ]] || fail "$what: expected to contain [$needle]"
}

assert_not_contains() {
  local haystack="$1" needle="$2" what="$3"
  [[ "$haystack" != *"$needle"* ]] || fail "$what: expected NOT to contain [$needle]"
}

assert_file_exists() {
  local f="$1" what="$2"
  [[ -f "$f" ]] || fail "$what: expected file to exist: $f"
}

assert_file_absent() {
  local f="$1" what="$2"
  [[ ! -e "$f" ]] || fail "$what: expected file to be absent: $f"
}

assert_file_contains() {
  local f="$1" needle="$2" what="$3"
  [[ -f "$f" ]] || { fail "$what: file missing: $f"; return; }
  grep -qF -- "$needle" "$f" || fail "$what: $f does not contain [$needle]"
}

assert_file_eq() {
  local f="$1" want_file="$2" what="$3"
  [[ -f "$f" ]] || { fail "$what: file missing: $f"; return; }
  cmp -s "$f" "$want_file" || fail "$what: $f differs from $want_file"
}

# For asserting on stamped filenames (X.bak.<stamp>) where the exact stamp isn't known to
# the test.
assert_glob_match() {
  local pattern="$1" what="$2"
  compgen -G "$pattern" > /dev/null || fail "$what: expected a file matching $pattern"
}

assert_no_glob_match() {
  local pattern="$1" what="$2"
  compgen -G "$pattern" > /dev/null && fail "$what: expected no file matching $pattern"
  return 0
}

# The one header line: "CollHive update: <running> -> <target>" (an arrow or "->" by locale).
assert_header() {  # $1 = output, $2 = running version, $3 = target version, $4 = what
  grep -Eq "^CollHive update: ${2//./\\.} (→|->) ${3//./\\.}( \(QA\))?\$" <<<"$1" || fail "$4: expected the header 'CollHive update: $2 -> $3' in the output"
}

# --- fake command bins -----------------------------------------------------------------------
# Each test gets its own FAKE_BIN/DOCKER_STUB_DIR/RELEASE_STUB_DIR/CURL_STUB_DIR under a fresh
# case directory (see new_case below) so calls.log and canned responses never leak between
# tests. The stubs themselves are written once, into $WORK/bin, and read their behaviour
# from env vars pointing at the per-test control directories.

FAKE_BIN="$WORK/bin"
mkdir -p "$FAKE_BIN"

cat > "$FAKE_BIN/docker" <<'STUB'
#!/usr/bin/env bash
# Fake `docker` -- records every invocation, and answers the subset of `docker`/`docker
# compose` subcommands update.sh actually calls, driven by files under $DOCKER_STUB_DIR
# (set by the test). All state is FILE-based (no real docker daemon involved):
#
#   running-services      newline list of services `ps -q <svc>` should report as present
#   backend-state          `ps backend --format '{{.State}}'` / `ps --format '{{.State}}'
#                            backend` output (default: running)
#   missing-services       newline list of services `ps ... <svc>` (including
#                            `-q`) must fail with exit 1 + "no such service", as current Compose does
#   postgres-state          `ps --format '{{.State}}' postgres` output (default: running --
#                            empty content means "not running", exactly like real
#                            `docker compose ps --format ...` on a stopped service, which
#                            prints nothing at all)
#   postgres-health-sequence / postgres-health-call-count   `ps --format '{{.Health}}'
#                            postgres` output, one line consumed per call
#                            (clamped to the last line once exhausted; default: healthy)
#   caddy-state             `ps --format '{{.State}}' caddy` (no `-a`) output -- the
#                            POST-update check (default: running; empty content
#                            means "not running", same convention as postgres-state above)
#   caddy-state-all         `ps -a --format '{{.State}}' caddy` output -- the PRE-update
#                            snapshot (default: running), kept as a SEPARATE
#                            control file from caddy-state above precisely so a test can set
#                            them differently (e.g. "exited" before, still not running after
#                            -- deliberately disabled, gate skips)
#   caddy-logs-content       extra content appended to caddy's OWN `logs ... caddy` output
#                            (kept separate from logs-content, which is the
#                            backend's; distinguished by the trailing service-name arg)
#   -f docker-compose.override.yml   `compose()`'s own -f loop is exercised
#                            for real here -- the stub consumes EVERY leading `-f FILE` pair
#                            (not just one) before dispatching on the actual subcommand, so
#                            a test can assert on the override file's -f showing up verbatim
#                            in calls.log
#   compose-services        `config --services` output (default: postgres\nbackend)
#   compose-services-slow   `config --services` output that reproduces the SIGPIPE race
#                            -- prints "postgres", sleeps 0.3s
#                            (long enough for a `| grep -qx postgres` to have already
#                            matched line 1 and exited), THEN writes 21 more lines. Takes
#                            priority over compose-services when both are set.
#   compose-file-override    `config` (no --services) output override (default: cat the
#                            real -f FILE)
#   current-image           legacy: `docker inspect` output (kept for back-compat; update.sh
#                            no longer calls `docker inspect` itself as of a later change)
#   pull-fail / up-fail      make `pull` / `up` exit 1 (also covers `up -d postgres`)
#   pg-dump-fail / pg-dump-output   control the postgres `exec` branch
#   health-sequence / health-call-count   control the backend `exec` branch, one line
#                            consumed per call (clamped to the last line once exhausted)
#   logs-content             extra content appended to `logs` output (e.g. an "alembic ..."
#                            line, or a migration RuntimeError)
#   caddy-reload-fail       make `exec -T caddy caddy reload ...` exit 1
set -euo pipefail
dir="${DOCKER_STUB_DIR:?DOCKER_STUB_DIR not set}"
mkdir -p "$dir"
printf '%s\n' "$*" >> "$dir/calls.log"
[[ -z "${ORDER_LOG:-}" ]] || printf 'docker %s\n' "$*" >> "$ORDER_LOG"

# `docker info` (the install preflight): fails when $dir/info-fail exists, printing that
# file's text on stderr, like the real client's "permission denied ..." / "Cannot connect".
if [[ "${1:-}" == "info" ]]; then
  if [[ -f "$dir/info-fail" ]]; then cat "$dir/info-fail" >&2; exit 1; fi
  printf 'Server Version: 26.1.5\n'
  exit 0
fi

if [[ "${1:-}" == "compose" ]]; then
  shift
  compose_file=""
  compose_override_file=""
  # Loop, not a single `if`: compose() now passes -f TWICE when
  # docker-compose.override.yml exists next to the main file, and every leading -f pair
  # must be consumed before the real subcommand (ps/up/pull/...) is reached below.
  while [[ "${1:-}" == "-f" || "${1:-}" == "--profile" ]]; do
    if [[ "$1" == "--profile" ]]; then
      shift 2
      continue
    fi
    if [[ -z "$compose_file" ]]; then
      compose_file="$2"
    else
      compose_override_file="$2"
    fi
    shift 2
  done
  case "${1:-}" in
    version)
      # `compose version [--short]`: $dir/compose-version holds what it reports (default
      # 2.27.0); $dir/compose-missing makes it fail, like a host without the plugin.
      [[ -f "$dir/compose-missing" ]] && exit 1
      v="2.27.0"; [[ -f "$dir/compose-version" ]] && v="$(cat "$dir/compose-version")"
      if [[ "${2:-}" == "--short" ]]; then printf '%s\n' "$v"; else printf 'Docker Compose version v%s\n' "$v"; fi
      exit 0
      ;;
    down) exit 0 ;;
    ps)
      shift
      if [[ "${1:-}" == "-q" ]]; then
        svc="${2:-}"
        if [[ -f "$dir/missing-services" ]] && grep -qx "$svc" "$dir/missing-services"; then
          echo "no such service: $svc" >&2
          exit 1
        fi
        if [[ -f "$dir/running-services" ]] && grep -qx "$svc" "$dir/running-services"; then
          printf 'fakecid-%s\n' "$svc"
        fi
        exit 0
      fi
      # Generic `ps [-a] [--format FMT] [SVC]` -- FMT, SVC and -a/--all can appear in ANY
      # order (real `docker compose ps` accepts that; update.sh itself uses multiple orders:
      # backend_container_state says `ps backend --format ...`,
      # postgres_container_state/wait_for_postgres_health say `ps --format ... postgres`,
      # caddy_container_state_before_update says `ps -a --format ... caddy`)
      # -- scan for all three rather than assuming a fixed position.
      ps_format=""; ps_svc=""; ps_all=false
      ps_args=("$@")
      for ((ps_i = 0; ps_i < ${#ps_args[@]}; ps_i++)); do
        if [[ "${ps_args[$ps_i]}" == "--format" ]]; then
          ps_format="${ps_args[$((ps_i + 1))]}"
          ps_i=$((ps_i + 1))
          continue
        fi
        if [[ "${ps_args[$ps_i]}" == "-a" || "${ps_args[$ps_i]}" == "--all" ]]; then
          ps_all=true
          continue
        fi
        [[ "${ps_args[$ps_i]}" != -* ]] && ps_svc="${ps_args[$ps_i]}"
      done
      # missing-services: newline list of services absent from the deployment's compose
      # file -- current Docker Compose exits non-zero ("no such service") for those.
      if [[ -n "$ps_svc" && -f "$dir/missing-services" ]] && grep -qx "$ps_svc" "$dir/missing-services"; then
        echo "no such service: $ps_svc" >&2
        exit 1
      fi
      if [[ "$ps_format" == '{{.State}}' && "$ps_svc" == "backend" ]]; then
        if [[ -f "$dir/backend-state" ]]; then
          cat "$dir/backend-state"
        else
          printf 'running\n'
        fi
        exit 0
      fi
      if [[ "$ps_format" == '{{.State}}' && "$ps_svc" == "postgres" ]]; then
        if [[ -f "$dir/postgres-state" ]]; then
          cat "$dir/postgres-state"
        else
          printf 'running\n'
        fi
        exit 0
      fi
      if [[ "$ps_format" == '{{.State}}' && "$ps_svc" == "caddy" ]]; then
        # -a (caddy-state-all, 's PRE-update snapshot) is a SEPARATE control
        # file from the non -a form (caddy-state, the POST-update check) -- see
        # caddy_container_state_before_update()'s own comment for why the two must be able
        # to differ (telling "genuinely new" apart from "deliberately stopped already").
        if $ps_all; then
          if [[ -f "$dir/caddy-state-all" ]]; then
            cat "$dir/caddy-state-all"
          else
            printf 'running\n'
          fi
        else
          if [[ -f "$dir/caddy-state" ]]; then
            cat "$dir/caddy-state"
          else
            printf 'running\n'
          fi
        fi
        exit 0
      fi
      if [[ "$ps_format" == '{{.Health}}' && "$ps_svc" == "postgres" ]]; then
        seqfile="$dir/postgres-health-sequence"
        countfile="$dir/postgres-health-call-count"
        n=0
        [[ -f "$countfile" ]] && n=$(cat "$countfile")
        n=$((n + 1))
        printf '%s\n' "$n" > "$countfile"
        if [[ -f "$seqfile" ]]; then
          total=$(wc -l < "$seqfile")
          idx=$n
          [[ "$idx" -gt "$total" ]] && idx=$total
          status=$(sed -n "${idx}p" "$seqfile")
        else
          status="healthy"
        fi
        printf '%s\n' "$status"
        exit 0
      fi
      # `ps --format '{{.Service}}|{{.State}}|{{.Health}}'`: the lines of $dir/services-status.
      if [[ "$ps_format" == '{{.Service}}|{{.State}}|{{.Health}}' ]]; then
        [[ -f "$dir/services-status" ]] && cat "$dir/services-status"
        exit 0
      fi
      printf 'NAME  IMAGE  STATUS\n'
      exit 0
      ;;
    config)
      shift
      if [[ "${1:-}" == "--services" ]]; then
        if [[ -f "$dir/compose-services-slow" ]]; then
          # Reproduces the exact SIGPIPE race a `| grep -q`
          # consumer is vulnerable to under `set -o pipefail` -- print the line a
          # `grep -qx postgres` would match FIRST, sleep just long enough for a
          # fast-exiting grep to have already read it and closed its end of the pipe, THEN
          # keep writing many more lines. A real multi-service `docker compose config
          # --services` under real CPU contention races the exact same way; the sleep here
          # just makes it land deterministically every time instead of only sometimes.
          printf 'postgres\n'
          sleep 0.3
          printf 'backend\n'
          for ((extra_i = 1; extra_i <= 20; extra_i++)); do
            printf 'extra-service-%d\n' "$extra_i"
          done
          exit 0
        fi
        if [[ -f "$dir/compose-services" ]]; then
          cat "$dir/compose-services"
        else
          printf 'postgres\nbackend\n'
        fi
        exit 0
      fi
      if [[ -f "$dir/compose-file-override" ]]; then
        cat "$dir/compose-file-override"
      elif [[ -n "$compose_file" && -f "$compose_file" ]]; then
        cat "$compose_file"
      fi
      exit 0
      ;;
    pull)
      [[ -f "$dir/pull-sleep" ]] && sleep "$(cat "$dir/pull-sleep")"
      [[ -f "$dir/pull-fail" ]] && exit 1
      printf '[+] Pulling 3/3\n ✔ backend Pulled\n'
      exit 0
      ;;
    up)
      [[ -f "$dir/up-fail" ]] && exit 1
      printf '[+] Running 4/4\n ✔ Container collhive-backend-1  Started\n'
      exit 0
      ;;
    logs)
      # Trailing arg is the service name (backend or caddy) -- respond with that service's
      # own canned content (check_caddy_after_up's tail=30 needs to differ from
      # the backend's usual tail, so a test can assert on caddy's OWN log excerpt).
      logs_svc="${*: -1}"
      if [[ "$logs_svc" == "caddy" ]]; then
        printf '%s\n' "fake caddy log line"
        [[ -f "$dir/caddy-logs-content" ]] && cat "$dir/caddy-logs-content"
      else
        printf '%s\n' "fake backend log line"
        [[ -f "$dir/logs-content" ]] && cat "$dir/logs-content"
      fi
      exit 0
      ;;
    exec)
      shift
      [[ "${1:-}" == "-T" ]] && shift
      svc="${1:-}"; shift || true
      if [[ "$svc" == "postgres" ]]; then
        [[ -f "$dir/pg-dump-fail" ]] && exit 1
        if [[ -f "$dir/pg-dump-output" ]]; then
          cat "$dir/pg-dump-output"
        else
          printf 'FAKE PG DUMP BYTES\n'
        fi
        exit 0
      fi
      if [[ "$svc" == "backend" ]]; then
        seqfile="$dir/health-sequence"
        countfile="$dir/health-call-count"
        n=0
        [[ -f "$countfile" ]] && n=$(cat "$countfile")
        n=$((n + 1))
        printf '%s\n' "$n" > "$countfile"
        if [[ -f "$seqfile" ]]; then
          total=$(wc -l < "$seqfile")
          idx=$n
          [[ "$idx" -gt "$total" ]] && idx=$total
          status=$(sed -n "${idx}p" "$seqfile")
        else
          status="ok"
        fi
        if [[ "$status" == "unreachable" ]]; then
          exit 1
        fi
        printf '%s\n' "$status"
        exit 0
      fi
      if [[ "$svc" == "caddy" ]]; then
        [[ -f "$dir/caddy-reload-fail" ]] && exit 1
        exit 0
      fi
      exit 0
      ;;
    *) exit 0 ;;
  esac
fi

if [[ "${1:-}" == "inspect" ]]; then
  if [[ -f "$dir/current-image" ]]; then
    cat "$dir/current-image"
  fi
  exit 0
fi

exit 0
STUB
chmod +x "$FAKE_BIN/docker"

cat > "$FAKE_BIN/curl" <<'STUB'
#!/usr/bin/env bash
# Fake `curl` -- serves the unauthenticated GitHub API and asset downloads from release
# fixtures under $RELEASE_STUB_DIR: releases/<tag>/<asset-name> files, plus prod-tag /
# qa-tag files naming the latest production / prerelease tag. An API call writes its body
# to the -o file and prints the HTTP status when -w '%{http_code}' is given, like real
# curl; $CURL_STUB_DIR/api-status forces that status (e.g. 403) for every API call, and
# $CURL_STUB_DIR/api-ratelimit-remaining (if present) is sent as the x-ratelimit-remaining
# response header into the -D file.
# Every argv line is logged to $CURL_STUB_DIR/calls.log. Any other http(s):// URL is
# probe_via_caddy's reachability probe: it succeeds unless $CURL_STUB_DIR/probe-fail exists.
set -euo pipefail
dir="${CURL_STUB_DIR:?CURL_STUB_DIR not set}"
rel="${RELEASE_STUB_DIR:?RELEASE_STUB_DIR not set}"
mkdir -p "$dir"
printf '%s\n' "$*" >> "$dir/calls.log"
[[ -z "${ORDER_LOG:-}" ]] || printf 'curl %s\n' "$*" >> "$ORDER_LOG"
args=("$@")
out="" want_code=false hdr=""
for ((i = 0; i < ${#args[@]}; i++)); do
  case "${args[$i]}" in
    -o) out="${args[$((i + 1))]}" ;;
    -w) want_code=true ;;
    -D) hdr="${args[$((i + 1))]}" ;;
    --connect-timeout|--max-time) ;;  # accepted and ignored; -L needs no handling
  esac
done
url="${*: -1}"
api_reply() { # status, body
  local status="$1" body="$2"
  [[ -f "$dir/api-status" ]] && { status="$(cat "$dir/api-status")"; body='{"message":"rate limit"}'; }
  if [[ -n "$hdr" ]]; then
    { printf 'HTTP/2 %s\r\n' "$status"
      [[ -f "$dir/api-ratelimit-remaining" ]] && printf 'x-ratelimit-remaining: %s\r\n' "$(cat "$dir/api-ratelimit-remaining")"
      printf '\r\n'; } > "$hdr"
  fi
  if [[ -n "$out" ]]; then printf '%s' "$body" > "$out"; else printf '%s' "$body"; fi
  if $want_code; then printf '%s' "$status"; fi
  if [[ "$status" != 2* ]] && ! $want_code; then exit 22; fi
  exit 0
}
case "$url" in
  */releases/latest)
    if [[ -f "$dir/prod-json" ]]; then api_reply 200 "$(cat "$dir/prod-json")"; fi
    [[ -f "$rel/prod-tag" ]] || api_reply 404 '{}'
    api_reply 200 "{\"tag_name\": \"$(tr -d '\n' < "$rel/prod-tag")\"}"
    ;;
  *"/releases?per_page="*)
    [[ -f "$rel/qa-tag" ]] || api_reply 404 '{}'
    api_reply 200 "[{\"tag_name\": \"$(tr -d '\n' < "$rel/qa-tag")\", \"prerelease\": true, \"draft\": false}]"
    ;;
  */releases/tags/*)
    tag="${url##*/releases/tags/}"
    [[ -d "$rel/releases/$tag" ]] || api_reply 404 '{}'
    assets=""
    for f in "$rel/releases/$tag"/*; do
      [[ -f "$f" ]] || continue
      n="$(basename "$f")"
      assets+="{\"name\": \"$n\", \"browser_download_url\": \"https://github.com/download/$tag/$n\"},"
    done
    # The release's notes (its GitHub body): $rel/notes/<tag>, when a test sets them.
    body=""
    if [[ -f "$rel/notes/$tag" ]]; then body="$(jq -Rs . < "$rel/notes/$tag")"; else body='""'; fi
    api_reply 200 "{\"assets\": [${assets%,}], \"body\": $body}"
    ;;
  https://github.com/collhive/collhive/releases/download/*)
    # A direct download of collhive.sh / SHA256SUMS: .../download/<tag>/<name>
    path="${url#https://github.com/collhive/collhive/releases/download/}"
    [[ -f "$rel/releases/$path" ]] || exit 22
    cp "$rel/releases/$path" "$out"
    ;;
  https://api.ipify.org*)
    # This host's public address, for install's DNS check; absent = the lookup fails.
    [[ -f "$dir/public-ip" ]] || exit 22
    cat "$dir/public-ip"
    ;;
  https://github.com/download/*)
    path="${url#https://github.com/download/}"
    [[ -f "$rel/releases/$path" ]] || exit 22
    cp "$rel/releases/$path" "$out"
    ;;
  http://*|https://*)
    [[ -f "$dir/probe-fail" ]] && exit 1
    exit 0
    ;;
  *) echo "curl stub: unhandled URL: $url" >&2; exit 1 ;;
esac
STUB
chmod +x "$FAKE_BIN/curl"

# Fake `chown`/`sudo` -- deterministic control over update.sh's
# chown-then-sudo-then-refuse ownership fix for BLOB_DATA_PATH
# (no chmod-1777 fallback). Driven by CHOWN_STUB_DIR (set
# by new_case, same shape as the other *_STUB_DIR vars) so each test can
# choose independently whether plain chown and/or `sudo -n chown` succeed,
# without depending on whether THIS host actually has root/passwordless
# sudo (it doesn't, and shouldn't need to, for this suite to be
# deterministic). Every call is also logged to calls.log so a test can
# assert on exactly what update.sh attempted, in order.
cat > "$FAKE_BIN/chown" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
dir="${CHOWN_STUB_DIR:?CHOWN_STUB_DIR not set}"
mkdir -p "$dir"
printf 'chown %s
' "$*" >> "$dir/calls.log"
[[ -z "${ORDER_LOG:-}" ]] || printf 'chown %s\n' "$*" >> "$ORDER_LOG"
[[ -f "$dir/chown-fail" ]] && exit 1
exit 0
STUB
chmod +x "$FAKE_BIN/chown"

cat > "$FAKE_BIN/sudo" <<'STUB'
#!/usr/bin/env bash
# Only ever called here as `sudo -n chown ...` -- anything else is a
# harness bug, not a real invocation this stub needs to emulate.
set -euo pipefail
dir="${CHOWN_STUB_DIR:?CHOWN_STUB_DIR not set}"
mkdir -p "$dir"
printf 'sudo %s
' "$*" >> "$dir/calls.log"
[[ -z "${ORDER_LOG:-}" ]] || printf 'sudo %s\n' "$*" >> "$ORDER_LOG"
[[ -f "$dir/sudo-fail" ]] && exit 1
# `sudo-n-fail`: only the non-interactive form (-n) fails, as with a password-protected sudo.
[[ -f "$dir/sudo-n-fail" && "${1:-}" == -n ]] && exit 1
# `sudo [-n] mkdir -p DIR` really makes DIR (a harness case's stand-in for a root-made folder).
args=("$@"); [[ "${args[0]:-}" == -n ]] && args=("${args[@]:1}")
if [[ "${args[0]:-}" == mkdir && -f "$dir/sudo-makes-dirs" ]]; then
  parent="$(dirname "${args[2]}")"; chmod u+w "$parent"; /usr/bin/mkdir -p "${args[2]}"; chmod u-w "$parent"
fi
exit 0
STUB
chmod +x "$FAKE_BIN/sudo"

# Fake `uname`, `df`, `ss` and `getent` -- what `collhive.sh install` reads about the host.
# Each logs its argv to $MISC_STUB_DIR/calls.log (so a test can prove no secret ever reaches
# one) and answers from files in that directory:
#   os            what `uname -s` prints (default Linux)
#   df-avail-kb   the "Available" column of `df -Pk` (default 50000000)
#   ss-output     the lines `ss -ltn[p]` prints after its header (default none: nothing listens)
#   hosts         lines "<name> <address>" for `getent ahosts <name>` (one line per address)
#   docker-gid    the docker group's id for `getent group docker` (default: no such group)
cat > "$FAKE_BIN/uname" <<'STUB'
#!/usr/bin/env bash
dir="${MISC_STUB_DIR:?}"; mkdir -p "$dir"; printf 'uname %s\n' "$*" >> "$dir/calls.log"
if [[ "${1:-}" == "-s" ]]; then
  if [[ -f "$dir/os" ]]; then cat "$dir/os"; else echo Linux; fi
  exit 0
fi
exec /usr/bin/uname "$@"
STUB
cat > "$FAKE_BIN/df" <<'STUB'
#!/usr/bin/env bash
dir="${MISC_STUB_DIR:?}"; mkdir -p "$dir"; printf 'df %s\n' "$*" >> "$dir/calls.log"
kb=50000000; [[ -f "$dir/df-avail-kb" ]] && kb="$(cat "$dir/df-avail-kb")"
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
printf '/dev/fake 100000000 1000 %s 1%% /\n' "$kb"
STUB
cat > "$FAKE_BIN/ss" <<'STUB'
#!/usr/bin/env bash
dir="${MISC_STUB_DIR:?}"; mkdir -p "$dir"; printf 'ss %s\n' "$*" >> "$dir/calls.log"
printf 'State Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n'
[[ -f "$dir/ss-output" ]] && cat "$dir/ss-output"
exit 0
STUB
cat > "$FAKE_BIN/getent" <<'STUB'
#!/usr/bin/env bash
dir="${MISC_STUB_DIR:?}"; mkdir -p "$dir"; printf 'getent %s\n' "$*" >> "$dir/calls.log"
case "${1:-}" in
  ahosts)
    # `getent ahosts` prints one line per address (and socket type), all of them.
    [[ -f "$dir/hosts" ]] || exit 2
    found=0
    while read -r name addr; do
      [[ "$name" == "${2:-}" ]] || continue
      found=1; printf '%s  STREAM %s\n' "$addr" "$name"
    done < "$dir/hosts"
    [[ "$found" == 1 ]] || exit 2
    ;;
  hosts)
    [[ -f "$dir/hosts" ]] || exit 2
    line="$(grep -E "^${2:-} " "$dir/hosts" | head -n1)" || true
    [[ -n "$line" ]] || exit 2
    printf '%s  %s\n' "${line#* }" "$2"
    ;;
  group)
    [[ -f "$dir/docker-gid" ]] || exit 2
    printf 'docker:x:%s:\n' "$(cat "$dir/docker-gid")"
    ;;
  *) exit 2 ;;
esac
STUB
chmod +x "$FAKE_BIN/uname" "$FAKE_BIN/df" "$FAKE_BIN/ss" "$FAKE_BIN/getent"

export PATH="$FAKE_BIN:$PATH"

# update.sh's health poll defaults to 600s/2s (10 minutes) -- far too slow for a test suite.
# HEALTH_MAX_SECONDS/HEALTH_POLL_INTERVAL_SECONDS/HEALTH_ABSOLUTE_MAX_SECONDS exist in
# update.sh purely so this harness can shrink that window; a real deployment never sets any
# of them.
#
# GENEROUS deadline (>= 60s), FAST poll (0.05s) -- (the
# coordinator's own load-8 repro: 51/63 with "never healthy"/"exit 1, no dump" failures).
# The root cause was never a slow HOST -- every "eventually healthy" scenario's stub
# answers deterministically after a FIXED, small number of calls (the health-sequence /
# health-call-count files below, consumed one line per call, never per second), so success
# genuinely never depends on wall-clock speed AT ALL... except that the OLD deadlines here
# (4s window, 1s poll) left razor-thin real-clock margin: under a loaded box, a single
# `docker compose exec` fork+exec can itself take longer than the entire 4s window,
# consuming the whole budget before the fixed-length stub sequence had a chance to reach
# its "ok"/"healthy"/"running" line -- indistinguishable, from update.sh's own point of
# view, from a genuinely wedged backend/postgres/caddy. A fast 0.05s poll costs nothing on a
# quiet host (a "healthy" scenario still finishes in a handful of calls, sub-second) and
# gives a loaded one ~1200x the number of poll attempts inside the same 60s instead of 4 --
# margin, not magic. The three "never healthy"/"fails to start" scenarios below get the
# OPPOSITE treatment: a deterministically-unhealthy stub (never any "ok"/"healthy"/
# "running" line at all) plus a SHORT, test-local override (run_update's leading-KEY=VALUE
# convention above) so the test still fails fast -- correctness there is asserted on the
# die MESSAGE only, never on exact elapsed-time text, so it's independent of which deadline
# was actually used.
export HEALTH_MAX_SECONDS=60
export HEALTH_POLL_INTERVAL_SECONDS=0.05
export HEALTH_ABSOLUTE_MAX_SECONDS=120

# Same reasoning as above, for do_backup's postgres-start wait: its own default
# is 60s/2s.
export POSTGRES_START_MAX_SECONDS=60
export POSTGRES_START_POLL_INTERVAL_SECONDS=0.05

# Same reasoning again, for check_caddy_after_up's post-up wait: its own
# default is 30s/2s.
export CADDY_HEALTH_MAX_SECONDS=60
export CADDY_HEALTH_POLL_INTERVAL_SECONDS=0.05

# --- fixtures ------------------------------------------------------------------------------

FIXTURES="$WORK/fixtures"
mkdir -p "$FIXTURES/assets-v1" "$FIXTURES/assets-v2"

cat > "$FIXTURES/assets-v1/docker-compose.yml" <<'EOF'
services:
  backend:
    image: ghcr.io/collhive/collhive-backend:1.0.0
EOF
cat > "$FIXTURES/assets-v1/Caddyfile" <<'EOF'
chat.example.com {
	handle { reverse_proxy web:3001 }
}
admin.example.com {
	handle { reverse_proxy admin:3000 }
}
EOF
cat > "$FIXTURES/assets-v1/env.example" <<'EOF'
DOMAIN=chat.example.com
ADMIN_DOMAIN=admin.example.com
PGCRYPTO_KEY=
EOF
cat > "$FIXTURES/assets-v1/collhive.sh" <<'EOF'
#!/usr/bin/env bash
echo "FIXTURE-COLLHIVE-SH-v1"
EOF

cp -r "$FIXTURES/assets-v1/." "$FIXTURES/assets-v2/"
sed -i 's/collhive-backend:1.0.0/collhive-backend:2.0.0/' "$FIXTURES/assets-v2/docker-compose.yml"
cat > "$FIXTURES/assets-v2/env.example" <<'EOF'
DOMAIN=chat.example.com
ADMIN_DOMAIN=admin.example.com
PGCRYPTO_KEY=
NEWLY_ADDED_KEY=
EOF
# V2 also renames a reverse_proxy target (simulating a compose/Caddyfile rename)
# so the customisation-guard's "highlight just the routing lines that changed" behaviour
# has something real to surface.
cat > "$FIXTURES/assets-v2/Caddyfile" <<'EOF'
chat.example.com {
	handle { reverse_proxy web:3001 }
}
admin.example.com {
	handle { reverse_proxy adminportal:3000 }
}
# V2: reverse_proxy admin:3000 -> adminportal:3000 (simulated rename)
EOF
cat > "$FIXTURES/assets-v2/collhive.sh" <<'EOF'
#!/usr/bin/env bash
echo "FIXTURE-COLLHIVE-SH-v2"
EOF

# A more realistic Caddyfile shape (two reverse_proxy lines per site block, matching the
# real Caddyfile) than assets-v1/v2's above, purely for
# test_reverse_proxy_diff_ignores_line_number_shifts: a customisation that inserts a
# line ABOVE existing reverse_proxy lines shifts their line numbers, which is exactly what
# exposed the `grep -n` bug -- assets-v1/v2's simpler 2-line Caddyfiles never shift anything
# since their one customisation line is always appended at the very end.
mkdir -p "$FIXTURES/rp-v1" "$FIXTURES/rp-v2"
cp "$FIXTURES/assets-v1/docker-compose.yml" "$FIXTURES/rp-v1/docker-compose.yml"
cp "$FIXTURES/assets-v1/env.example" "$FIXTURES/rp-v1/env.example"
cp "$FIXTURES/assets-v1/collhive.sh" "$FIXTURES/rp-v1/collhive.sh"
cp "$FIXTURES/assets-v2/docker-compose.yml" "$FIXTURES/rp-v2/docker-compose.yml"
cp "$FIXTURES/assets-v2/env.example" "$FIXTURES/rp-v2/env.example"
cp "$FIXTURES/assets-v2/collhive.sh" "$FIXTURES/rp-v2/collhive.sh"
cat > "$FIXTURES/rp-v1/Caddyfile" <<'EOF'
chat.example.com {
	reverse_proxy /api/* backend:8000
	reverse_proxy web-chat:3001
}
admin.example.com {
	reverse_proxy /api/* backend:8000
	reverse_proxy web:3000
}
EOF
cat > "$FIXTURES/rp-v2/Caddyfile" <<'EOF'
chat.example.com {
	reverse_proxy /api/* backend:8000
	reverse_proxy web:3001
}
admin.example.com {
	reverse_proxy /api/* backend:8000
	reverse_proxy admin:3000
}
EOF

# Every fixture release carries a SHA256SUMS over its assets, like a real release, so the
# checksum step runs (and passes) in every case; a test that wants a release without one, or
# with a wrong one, rewrites it itself.
# Like a real release, it also carries the retired update.sh shim that older collhive.sh versions
# still require; the current one neither downloads nor lists it.
write_sums() {  # $1 = a directory holding the assets
  # shellcheck disable=SC2016  # the shim's own text, quoted on purpose
  printf '%s\n' '#!/usr/bin/env bash' \
    '# Retired: kept as a release asset only so older collhive.sh versions can update. Use ./collhive.sh update.' \
    'exec "$(dirname "$(readlink -f "$0")")/collhive.sh" update "$@"' > "$1/update.sh"
  (cd "$1" && sha256sum docker-compose.yml Caddyfile env.example collhive.sh update.sh > SHA256SUMS)
}
for fixture in assets-v1 assets-v2 rp-v1 rp-v2; do write_sums "$FIXTURES/$fixture"; done

# --- deployment-dir + stub-dir scaffolding --------------------------------------------------

CASE_N=0
CASE_DEPLOY_DIR=""
# Sets CASE_DEPLOY_DIR (and exports the three *_STUB_DIR vars) as globals rather than
# returning the path via command substitution -- `dir=$(new_case)` would run this function
# in a subshell, and the `export`s below would then vanish the moment that subshell exits.
new_case() {
  CASE_N=$((CASE_N + 1))
  local case_dir="$WORK/case-$CASE_N"
  mkdir -p "$case_dir/deploy"
  export DOCKER_STUB_DIR="$case_dir/docker-stub"
  export RELEASE_STUB_DIR="$case_dir/release-stub"
  export CURL_STUB_DIR="$case_dir/curl-stub"
  export CHOWN_STUB_DIR="$case_dir/chown-stub"
  export MISC_STUB_DIR="$case_dir/misc-stub"
  export ORDER_LOG="$case_dir/order.log"
  # The memory `install` reads (default 16 GB), and the terminal it would ask on (none: the
  # cases that need one say so; --non-interactive must never open it).
  export PROC_MEMINFO="$case_dir/meminfo"
  export PROMPT_TTY="/nonexistent/tty"
  mkdir -p "$DOCKER_STUB_DIR" "$RELEASE_STUB_DIR" "$CURL_STUB_DIR" "$RELEASE_STUB_DIR/releases" "$CHOWN_STUB_DIR" "$MISC_STUB_DIR" "$RELEASE_STUB_DIR/notes"
  printf 'MemTotal:       16777216 kB\nMemFree:         1000000 kB\n' > "$PROC_MEMINFO"
  CASE_DEPLOY_DIR="$case_dir/deploy"
}

# Copies a fixture directory's asset files into $RELEASE_STUB_DIR/releases/<tag>/ -- a named
# copy per file, not a glob (harmless now that env.example has no leading dot to be
# skipped by a bare `assets/*`, but named copies also make it trivial for a test to omit
# one asset deliberately -- see test_missing_required_asset_dies_loudly).
seed_release() {
  local tag="$1" fixture_dir="$2"
  mkdir -p "$RELEASE_STUB_DIR/releases/$tag"
  local name
  for name in docker-compose.yml Caddyfile env.example collhive.sh update.sh SHA256SUMS; do
    [[ -f "$fixture_dir/$name" ]] && cp "$fixture_dir/$name" "$RELEASE_STUB_DIR/releases/$tag/$name"
  done
}

# Populates a deploy dir with .env / docker-compose.yml (backend image tag $2) / Caddyfile
# ($3, default a stock one) / copies of the REAL collhive.sh
# (never the repo originals -- a successful non-dry-run self-update must never be able to
# touch a committed file). Also
# seeds a matching RELEASE_STUB_DIR "previous release" fixture for v$2 (no-sidecar path
# fetches the CURRENTLY-installed release's own Caddyfile to compare against) -- a test
# that wants to exercise "unresolvable" or "genuinely customised relative to that baseline"
# should remove/overwrite $RELEASE_STUB_DIR/releases/v$2 itself after calling this.
seed_deploy_dir() {
  local dir="$1" backend_tag="$2" caddy_content="${3:-}"
  # DOMAIN/ADMIN_DOMAIN default to two distinct hostnames so every earlier test keeps
  # passing update.sh's new preflight guard unmodified -- tests specifically about that
  # guard overwrite/append their own values afterward (read_env_var's `tail
  # -n1` makes a later line win over this default).
  cat > "$dir/.env" <<EOF
POSTGRES_USER=collhive
POSTGRES_DB=collhive
PGCRYPTO_KEY=already-set-in-env
DOMAIN=chat.example.com
ADMIN_DOMAIN=admin.example.com
EOF
  cat > "$dir/docker-compose.yml" <<EOF
services:
  backend:
    image: ghcr.io/collhive/collhive-backend:${backend_tag}
EOF
  if [[ -n "$caddy_content" ]]; then
    # %s\n, not just %s: $caddy_content usually comes from a $(...) command substitution
    # (e.g. "$(cat file)"), which STRIPS a trailing newline -- writing it back without one
    # would make this file byte-DIFFERENT from a real `cp` of a fixture that has one (every
    # fixture here does, via heredoc), causing a spurious cmp -s mismatch downstream.
    printf '%s\n' "$caddy_content" > "$dir/Caddyfile"
  else
    cp "$FIXTURES/assets-v1/Caddyfile" "$dir/Caddyfile"
  fi
  cp "$COLLHIVE_SH" "$dir/collhive.sh"
  chmod +x "$dir/collhive.sh"

  mkdir -p "$RELEASE_STUB_DIR/releases/v$backend_tag"
  cp "$dir/Caddyfile" "$RELEASE_STUB_DIR/releases/v$backend_tag/Caddyfile"
}

# Runs the deploy dir's OWN copy (never the repo original) with the given args -- through
# `./collhive.sh update` --
# capturing combined stdout+stderr into $OUT and the exit code into $CODE.
# Leading KEY=VALUE arguments (before the first real update.sh arg) are exported ONLY for
# this one invocation's subshell -- never mutating this harness's own environment -- so a
# test that needs a deliberately-SHORT deadline (a "never healthy" scenario, which must
# fail fast rather than inherit the generous default below) can override just that one
# constant without disturbing every other test. Real update.sh
# arguments never look like KEY=VALUE (versions, flags, and --assets-dir's path argument
# never contain "="), so the split is unambiguous.
run_update() {
  local dir="$1"; shift
  local -a envs=()
  while [[ $# -gt 0 && "$1" == *=* ]]; do
    envs+=("$1")
    shift
  done
  if [[ ${#envs[@]} -gt 0 ]]; then
    OUT="$(cd "$dir" && env "${envs[@]}" "${ENTRY_CMD[@]}" "$@" 2>&1 </dev/null)"
  else
    OUT="$(cd "$dir" && "${ENTRY_CMD[@]}" "$@" 2>&1 </dev/null)"
  fi
  CODE=$?
}

# ENTRY_CMD: how run_update starts the script under test (set by the loop at
# the bottom). ENTRY_LABEL prefixes each case's name in the output.

ENTRY_CMD=(./collhive.sh update --verbose)
ENTRY_LABEL=""

run_test() {
  # TEST_ONLY="name another_name": run just those cases (a shortcut while working on them).
  if [[ -n "${TEST_ONLY:-}" && " $TEST_ONLY " != *" $1 "* ]]; then return 0; fi
  CURRENT_TEST="${ENTRY_LABEL}$1"
  local before_fail=$FAIL_COUNT
  "$1"
  # TEST_DUMP=<case name>: print what that case's last run printed (for reading the real output).
  if [[ -n "${TEST_DUMP:-}" && "$1" == "$TEST_DUMP" ]]; then printf -- '--- output of %s ---\n%s\n---\n' "$1" "${OUT:-}"; fi
  if [[ $FAIL_COUNT -eq $before_fail ]]; then
    PASS_COUNT=$((PASS_COUNT + 1))
    printf 'PASS: %s\n' "$CURRENT_TEST"
  fi
}

# =============================================================================================
# Tests
# =============================================================================================

test_resolve_prod_version() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "0.4.0"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'v0.4.0\n' > "$RELEASE_STUB_DIR/prod-tag"

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "Already on 0.4.0" "short-circuit message"
  assert_file_contains "$CURL_STUB_DIR/calls.log" "releases/latest" "prod resolves through releases/latest"
  assert_not_contains "$(cat "$CURL_STUB_DIR/calls.log")" "per_page" "prod resolution must not list releases"
}

test_resolve_qa_version() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "0.5.0"
  printf 'v0.5.0\n' > "$RELEASE_STUB_DIR/qa-tag"

  run_update "$dir" --qa

  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "Already on 0.5.0" "short-circuit message"
  assert_file_contains "$CURL_STUB_DIR/calls.log" "releases?per_page=" "--qa resolves through the release list"
  assert_not_contains "$(cat "$CURL_STUB_DIR/calls.log")" "releases/latest" "qa resolution must not call releases/latest"
}

test_resolve_explicit_version_no_release_lookup() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "0.6.0"

  run_update "$dir" v0.6.0   # leading "v" must be stripped

  assert_eq "$CODE" "0" "exit code"
  assert_not_contains "$OUT" "CollHive update:" "an up-to-date deployment prints no header"
  assert_contains "$OUT" "Already on 0.6.0" "short-circuit message"
  assert_not_contains "$(cat "$CURL_STUB_DIR/calls.log" 2>/dev/null || true)" "releases/latest" "explicit version must not look up the latest release"
  assert_not_contains "$(cat "$CURL_STUB_DIR/calls.log" 2>/dev/null || true)" "per_page" "explicit version must not list releases"
}

test_runs_without_gh_or_token_and_sends_no_authorization() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "0.7.0"
  printf 'v0.7.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  # A `gh` that records any use and fails, ahead of everything on PATH, and a GITHUB_TOKEN
  # in both the environment and .env: update.sh must use neither.
  local sentinel="$WORK/gh-sentinel-$CASE_N"
  mkdir -p "$sentinel"
  printf '#!/usr/bin/env bash\necho gh-was-called >> "%s/used"\nexit 1\n' "$sentinel" > "$sentinel/gh"
  chmod +x "$sentinel/gh"
  printf 'GITHUB_TOKEN=ghp_should_never_be_sent\n' >> "$dir/.env"

  run_update "$dir" "PATH=$sentinel:$PATH" "GITHUB_TOKEN=ghp_should_never_be_sent"

  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "Already on 0.7.0" "short-circuit message"
  assert_file_contains "$CURL_STUB_DIR/calls.log" "releases/latest" "should resolve through the public API"
  assert_file_absent "$sentinel/used" "gh must never be invoked"
  assert_not_contains "$(cat "$CURL_STUB_DIR/calls.log")" "Authorization" "no Authorization header may be sent"
  assert_not_contains "$(cat "$CURL_STUB_DIR/calls.log")" "ghp_should_never_be_sent" "no token may reach curl"
  assert_contains "$(cat "$CURL_STUB_DIR/calls.log")" "Accept: application/vnd.github+json" "the API Accept header is sent"
}

test_api_rate_limit_gets_one_clear_message() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "0.7.0"
  printf '403' > "$CURL_STUB_DIR/api-status"
  printf '0' > "$CURL_STUB_DIR/api-ratelimit-remaining"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit on a rate-limited API"
  assert_contains "$OUT" "rate limit (60 requests per hour per IP address) was reached" "should explain the unauthenticated rate limit"
  assert_contains "$OUT" "run this script again" "should say to retry later"
}

test_api_429_gets_the_rate_limit_message() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "0.7.0"
  printf '429' > "$CURL_STUB_DIR/api-status"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit on a 429"
  assert_contains "$OUT" "rate limit (60 requests per hour per IP address) was reached" "a 429 is the rate limit"
}

test_api_403_without_exhausted_quota_is_a_generic_failure() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "0.7.0"
  printf '403' > "$CURL_STUB_DIR/api-status"
  printf '42' > "$CURL_STUB_DIR/api-ratelimit-remaining"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit on a 403"
  assert_not_contains "$OUT" "rate limit (60 requests per hour per IP address) was reached" "a 403 with quota left is not the rate limit"
}

test_already_current_exit_0_no_side_effects() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"

  run_update "$dir" 1.0.0

  assert_eq "$CODE" "0" "exit code"
  assert_no_glob_match "$dir/docker-compose.yml.bak.*" "no compose backup should be made"
  # `docker compose version`/`config` are still checked as preflight/version-read (real
  # behaviour) -- what must NOT happen is anything that touches the stack itself.
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "pull" "must not pull"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "up -d" "must not start anything"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "exec" "must not exec into any container"
}

test_already_current_but_crash_looping_does_not_short_circuit() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v1.0.0" "$FIXTURES/assets-v1"
  printf 'restarting\n' > "$DOCKER_STUB_DIR/backend-state"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" 1.0.0

  assert_eq "$CODE" "0" "exit code"
  assert_contains "$(with_log "$dir")" "WARNING: the backend container's state is 'restarting'" "should name the crash-looping state"
  assert_not_contains "$OUT" "Already on 1.0.0 -- nothing to do" "a crash-looping backend must never be reported as already current"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "up -d --remove-orphans" "should proceed to actually bring the stack up"
}

test_force_reinstalls_even_when_current() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v1.0.0" "$FIXTURES/assets-v1"
  printf 'v1.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" 1.0.0 --force

  assert_eq "$CODE" "0" "exit code"
  assert_glob_match "$dir/docker-compose.yml.bak.*" "--force should still back up and replace the compose file (stamped)"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "pull" "--force should still pull"
}

test_backup_taken_by_default() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'CUSTOM DUMP CONTENT\n' > "$DOCKER_STUB_DIR/pg-dump-output"

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  local dump
  dump=$(find "$dir/backups" -name collhive.dump 2>/dev/null | head -n1)
  [[ -n "$dump" ]] || { fail "backup dump file not found under $dir/backups"; return; }
  assert_file_contains "$dump" "CUSTOM DUMP CONTENT" "dump file should hold pg_dump's stdout"
  assert_contains "$(with_log "$dir")" "REMINDER" "backup step should print the key-custody reminder"
  find "$dir/backups" -name '*.tmp' | while read -r f; do fail "leftover .tmp dump file: $f"; done
}

test_no_backup_flag_skips_dump() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" --no-backup

  assert_eq "$CODE" "0" "exit code"
  assert_file_absent "$dir/backups" "--no-backup must not create a backups dir"
  # Preflight still records postgres's state for free (a bare `ps --format ...` read, same as
  # backend_state's own always-on check) -- what --no-backup must actually avoid is STARTING
  # or DUMPING from postgres (these two assertions replace a single, now
  # over-broad "must not contain postgres at all" check that a harmless preflight read would
  # otherwise fail).
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "up -d postgres" "--no-backup must not start postgres"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "exec -T postgres" "--no-backup must not exec into postgres"
}

# --- a stopped stack's postgres is started (only for the pre-update backup) ---

test_stopped_stack_starts_postgres_for_backup() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  # Real `docker compose ps --format ... <svc>` prints NOTHING for a stopped service --
  # an empty control file reproduces that exactly (see the docker stub's own header comment).
  : > "$DOCKER_STUB_DIR/postgres-state"
  printf 'CUSTOM DUMP CONTENT\n' > "$DOCKER_STUB_DIR/pg-dump-output"

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  assert_contains "$(with_log "$dir")" "postgres is not running; starting it for the backup." "should name the real cause, not blame pg_dump"
  assert_contains "$(with_log "$dir")" "postgres is now running and healthy" "should confirm it came up"
  local dump
  dump=$(find "$dir/backups" -name collhive.dump 2>/dev/null | head -n1)
  [[ -n "$dump" ]] || { fail "backup dump file not found under $dir/backups"; return; }
  assert_file_contains "$dump" "CUSTOM DUMP CONTENT" "the dump should still have been taken, after postgres came up"
  assert_contains "$OUT" "CollHive 2.0.0 is running." "the update itself should still succeed"

  # Order of calls: state check -> start -> health poll -> the dump's own exec -> pull -> the
  # final "up -d --remove-orphans" that brings the rest of the stack up.
  local state_line up_pg_line health_line dump_line pull_line up_all_line
  state_line=$(grep -n '^compose -f docker-compose.yml ps --format {{.State}} postgres$' "$DOCKER_STUB_DIR/calls.log" | head -n1 | cut -d: -f1)
  up_pg_line=$(grep -n '^compose -f docker-compose.yml up -d postgres$' "$DOCKER_STUB_DIR/calls.log" | head -n1 | cut -d: -f1)
  health_line=$(grep -n '^compose -f docker-compose.yml ps --format {{.Health}} postgres$' "$DOCKER_STUB_DIR/calls.log" | head -n1 | cut -d: -f1)
  dump_line=$(grep -n '^compose -f docker-compose.yml exec -T postgres ' "$DOCKER_STUB_DIR/calls.log" | head -n1 | cut -d: -f1)
  pull_line=$(grep -n '^compose -f docker-compose.yml pull$' "$DOCKER_STUB_DIR/calls.log" | head -n1 | cut -d: -f1)
  up_all_line=$(grep -n '^compose -f docker-compose.yml up -d --remove-orphans$' "$DOCKER_STUB_DIR/calls.log" | head -n1 | cut -d: -f1)
  for pair in "state_line:$state_line" "up_pg_line:$up_pg_line" "health_line:$health_line" "dump_line:$dump_line" "pull_line:$pull_line" "up_all_line:$up_all_line"; do
    [[ -n "${pair#*:}" ]] || fail "expected call missing from calls.log: ${pair%%:*}"
  done
  if [[ -n "$state_line" && -n "$up_pg_line" && -n "$health_line" && -n "$dump_line" && -n "$pull_line" && -n "$up_all_line" ]]; then
    [[ "$state_line" -lt "$up_pg_line" ]] || fail "the state check must come before starting postgres"
    [[ "$up_pg_line" -lt "$health_line" ]] || fail "starting postgres must come before waiting on its healthcheck"
    [[ "$health_line" -lt "$dump_line" ]] || fail "the healthcheck must come before the dump itself"
    [[ "$dump_line" -lt "$pull_line" ]] || fail "the dump must come before the image pull"
    [[ "$pull_line" -lt "$up_all_line" ]] || fail "the pull must come before the final 'up -d --remove-orphans'"
  fi
}

test_postgres_fails_to_start_dies_cleanly() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  : > "$DOCKER_STUB_DIR/postgres-state"   # not running
  : > "$DOCKER_STUB_DIR/up-fail"          # `docker compose up -d postgres` itself fails

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit when postgres can't be started"
  assert_contains "$OUT" "Could not start postgres for the pre-update backup" "should name the real cause, not blame pg_dump"
  assert_not_contains "$OUT" "pg_dump failed" "the misleading pg_dump-blaming message must not appear -- postgres never ran, so pg_dump was never even invoked"
  assert_contains "$OUT" "docker compose up -d postgres" "should point at the first remedy"
  assert_contains "$OUT" "--no-backup" "should point at the second remedy"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "exec -T postgres" "must never have reached pg_dump itself"
  assert_no_glob_match "$dir/docker-compose.yml.bak.*" "nothing else should have been touched"
  assert_file_absent "$dir/backups" "no backup dir should have been created"
}

test_no_backup_flag_with_stopped_stack_proceeds_without_starting_postgres() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  : > "$DOCKER_STUB_DIR/postgres-state"   # stack (incl. postgres) is stopped

  run_update "$dir" --no-backup

  assert_eq "$CODE" "0" "exit code -- --no-backup must proceed even with postgres stopped"
  assert_file_absent "$dir/backups" "--no-backup must not create a backups dir"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "up -d postgres" "--no-backup must not start postgres even when it's stopped"
  assert_contains "$OUT" "CollHive 2.0.0 is running." "the update should still proceed to bring the (whole) stack up"
}

test_running_stack_backup_does_not_start_postgres_regression() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  # No postgres-state override -- the stub's own default ("running") mirrors the common
  # case: a normal update against an already-running stack.

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "up -d postgres" "a running stack's postgres must never be (re)started by the backup step (regression)"
  assert_not_contains "$OUT" "postgres is not running" "must not claim postgres needed starting when it was already running"
  local dump
  dump=$(find "$dir/backups" -name collhive.dump 2>/dev/null | head -n1)
  [[ -n "$dump" ]] || fail "backup dump file not found under $dir/backups"
}

# --- DOMAIN == ADMIN_DOMAIN (ambiguous Caddy site definition) -----------------

test_equal_domains_die_at_preflight_nothing_touched() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  # Override ADMIN_DOMAIN to match DOMAIN (both chat.example.com) -- read_env_var's `tail
  # -n1` makes this appended line win over seed_deploy_dir's own distinct default.
  printf 'ADMIN_DOMAIN=chat.example.com\n' >> "$dir/.env"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit when DOMAIN == ADMIN_DOMAIN"
  assert_contains "$OUT" "DOMAIN and ADMIN_DOMAIN must be two different hostnames" "should name the real cause, not let Caddy crash-loop silently"
  assert_contains "$OUT" "chat.example.com and admin.example.com" "should show the example fix"
  assert_no_glob_match "$dir/docker-compose.yml.bak.*" "nothing should have been touched"
  assert_file_absent "$dir/backups" "no backup dir should have been created"
  # the equality check now runs AFTER the docker-present check (it needs
  # caddy_in_compose() for the emptiness half), so docker IS invoked -- but only for
  # read-only lookups (compose version, config --services), never anything mutating.
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "up -d" "must not start anything"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "pull" "must not pull"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "exec" "must not exec into any container"
  assert_not_contains "$(cat "$CURL_STUB_DIR/calls.log" 2>/dev/null || true)" "api.github.com" "GitHub must never even be reached -- this dies before version resolution"
}

test_caddy_restarting_after_up_is_a_health_failure() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"   # steady-state sidecar -- not about the no-baseline path
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0
' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"   # backend becomes healthy fine
  printf 'caddy
backend
postgres
' > "$DOCKER_STUB_DIR/compose-services"
  printf 'restarting
' > "$DOCKER_STUB_DIR/caddy-state"   # crash-looping (e.g. ambiguous site definition)
  printf 'ERROR http.adapters.caddyfile ambiguous site definition: chat.example.com
' > "$DOCKER_STUB_DIR/caddy-logs-content"

  # Deterministically-unhealthy stub (caddy-state never "running") -- a SHORT local
  # override keeps this fast; every assertion below is on message
  # TEXT, never on exact elapsed-time strings.
  run_update "$dir" CADDY_HEALTH_MAX_SECONDS=1

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit when caddy never reports running"
  assert_contains "$OUT" "Caddy is not running" "should call out caddy specifically -- the backend was healthy the whole time"
  assert_contains "$OUT" "DOMAIN and ADMIN_DOMAIN resolve to the SAME hostname" "should name the first likely cause"
  assert_contains "$OUT" "port 80 or 443 bound" "should name the second likely cause"
  assert_contains "$OUT" "ambiguous site definition: chat.example.com" "should surface caddy's OWN log excerpt, not just the backend's"
  assert_contains "$OUT" "UPDATE FAILED. To roll back:" "must count as a health failure -- same rollback block as any other"
  local content
  content=$(cat "$dir/collhive.sh")
  assert_not_contains "$content" "FIXTURE-COLLHIVE-SH" "collhive.sh must NOT self-update on failure"
}

test_caddy_running_after_up_passes() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'caddy
backend
postgres
' > "$DOCKER_STUB_DIR/compose-services"
  printf 'running
' > "$DOCKER_STUB_DIR/caddy-state"

  run_update "$dir" 2.0.0 --assets-dir "$FIXTURES/assets-v2"

  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "CollHive 2.0.0 is running." "should succeed all the way through with caddy running"
  assert_not_contains "$OUT" "Caddy is not running" "must not claim a failure when caddy IS running"
}

test_no_caddy_service_skips_caddy_check() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'backend
postgres
' > "$DOCKER_STUB_DIR/compose-services"   # no caddy service at all
  : > "$DOCKER_STUB_DIR/caddy-state"   # would read as "not running" if the check ever ran -- must not be reached

  run_update "$dir" 2.0.0 --assets-dir "$FIXTURES/assets-v2"

  assert_eq "$CODE" "0" "exit code -- the caddy check must be SKIPPED, not failed, when there is no caddy service (same convention as apply_caddyfile_reload/probe_via_caddy)"
  assert_not_contains "$OUT" "Caddy is not running" "must not even attempt the check"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "ps --format {{.State}} caddy" "must never even query caddy's state"
}

# --- docker-compose.override.yml is honoured -----------------------

test_compose_override_file_is_picked_up() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'services: {}\n' > "$dir/docker-compose.override.yml"

  run_update "$dir" 2.0.0 --assets-dir "$FIXTURES/assets-v2"

  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "docker-compose.override.yml found next to docker-compose.yml" "should tell the operator it noticed the override file"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "compose -f docker-compose.yml -f docker-compose.override.yml up -d --remove-orphans" "the override file's own -f must actually reach docker compose, on every real invocation"
}

# --- hostname validation refinements ------------------------------

test_empty_domain_dies_when_caddy_in_compose() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  # Overwrite .env with ADMIN_DOMAIN left unset entirely (seed_deploy_dir's own default
  # sets both) -- caddy IS part of this deployment, so the emptiness half of the guard
  # must apply.
  cat > "$dir/.env" <<ENVEOF
POSTGRES_USER=collhive
POSTGRES_DB=collhive
PGCRYPTO_KEY=already-set-in-env
DOMAIN=chat.example.com
ENVEOF
  printf 'caddy\nbackend\npostgres\n' > "$DOCKER_STUB_DIR/compose-services"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit -- ADMIN_DOMAIN is unset and caddy is part of this deployment"
  assert_contains "$OUT" "DOMAIN and ADMIN_DOMAIN must both be set in .env when caddy is part of this deployment" "should name the emptiness-specific cause"
  assert_no_glob_match "$dir/docker-compose.yml.bak.*" "nothing should have been touched"
}

test_empty_domains_ok_when_no_caddy_service() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cat > "$dir/.env" <<ENVEOF
POSTGRES_USER=collhive
POSTGRES_DB=collhive
PGCRYPTO_KEY=already-set-in-env
ENVEOF
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'backend\npostgres\n' > "$DOCKER_STUB_DIR/compose-services"   # no caddy service at all

  run_update "$dir" 2.0.0 --assets-dir "$FIXTURES/assets-v2"

  assert_eq "$CODE" "0" "exit code -- DOMAIN/ADMIN_DOMAIN may legitimately be unset in a caddy-less (ingress-replacement) topology"
  assert_not_contains "$OUT" "must both be set" "must not apply the emptiness half when caddy isn't part of this deployment"
}

test_equal_domains_die_even_without_caddy_service() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  printf 'ADMIN_DOMAIN=chat.example.com\n' >> "$dir/.env"
  printf 'backend\npostgres\n' > "$DOCKER_STUB_DIR/compose-services"   # no caddy service at all

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit -- the equality half applies whenever BOTH are set, Caddy or not"
  assert_contains "$OUT" "DOMAIN and ADMIN_DOMAIN must be two different hostnames" "should still catch the equality even in a caddy-less topology"
}

test_domains_equal_case_insensitively_die() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cat > "$dir/.env" <<ENVEOF
POSTGRES_USER=collhive
POSTGRES_DB=collhive
PGCRYPTO_KEY=already-set-in-env
DOMAIN=Chat.Example.com
ADMIN_DOMAIN=chat.example.com
ENVEOF

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit -- same hostname differing only by case must still be caught"
  assert_contains "$OUT" "DOMAIN and ADMIN_DOMAIN must be two different hostnames" "should compare case-insensitively"
}

test_domain_with_scheme_dies_hostnames_only() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cat > "$dir/.env" <<ENVEOF
POSTGRES_USER=collhive
POSTGRES_DB=collhive
PGCRYPTO_KEY=already-set-in-env
DOMAIN=https://chat.example.com
ADMIN_DOMAIN=admin.example.com
ENVEOF

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit -- a scheme is not a bare hostname"
  assert_contains "$OUT" "must be bare hostnames only -- no scheme, no port" "should reject a scheme with its own dedicated message, not silently strip it"
}

test_domain_with_port_dies_hostnames_only() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cat > "$dir/.env" <<ENVEOF
POSTGRES_USER=collhive
POSTGRES_DB=collhive
PGCRYPTO_KEY=already-set-in-env
DOMAIN=chat.example.com:8443
ADMIN_DOMAIN=admin.example.com
ENVEOF

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit -- a port suffix is not a bare hostname"
  assert_contains "$OUT" "must be bare hostnames only -- no scheme, no port" "should reject a port with the SAME dedicated message as a scheme"
}

# --- caddy's pre-update state gates the post-update check ----------

test_caddy_deliberately_stopped_before_update_skips_gate() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'caddy\nbackend\npostgres\n' > "$DOCKER_STUB_DIR/compose-services"
  printf 'exited\n' > "$DOCKER_STUB_DIR/caddy-state-all"   # PRE-update: existed, but wasn't running -- deliberate
  : > "$DOCKER_STUB_DIR/caddy-state"                         # POST-update: still not running -- must not matter

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code -- a caddy the operator had already stopped on purpose must not fail the WHOLE update just because it's still down"
  assert_contains "$(with_log "$dir")" "caddy was not running before this update started" "should log why it's skipping"
  assert_contains "$(with_log "$dir")" "treating that as deliberate" "should name the reasoning"
  assert_not_contains "$OUT" "Caddy is not running" "must never reach the failure branch at all"
  assert_contains "$OUT" "CollHive 2.0.0 is running." "the update itself should still succeed"
}

test_caddy_new_service_never_starting_still_fails() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'caddy\nbackend\npostgres\n' > "$DOCKER_STUB_DIR/compose-services"
  : > "$DOCKER_STUB_DIR/caddy-state-all"   # PRE-update: never existed at all -- genuinely NEW
  : > "$DOCKER_STUB_DIR/caddy-state"       # POST-update: never came up either

  # Deterministically-unhealthy stub (caddy-state never "running") -- a SHORT local
  # override keeps this fast; every assertion below is on message
  # TEXT, never on exact elapsed-time strings.
  run_update "$dir" CADDY_HEALTH_MAX_SECONDS=1

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit -- a brand NEW caddy service that never starts must still fail the update ('or is new' clause)"
  assert_not_contains "$OUT" "treating that as deliberate" "a genuinely new service is not the same as a deliberately-stopped one"
  assert_contains "$OUT" "Caddy is not running" "should still reach the failure branch"
  assert_contains "$OUT" "UPDATE FAILED. To roll back:" "must count as a real health failure"
}

# --- minors -------------------------------------------------------------------

test_postgres_started_but_never_healthy_dies_with_message() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  : > "$DOCKER_STUB_DIR/postgres-state"   # not running -- update.sh will try to start it
  printf 'starting\nstarting\nstarting\nstarting\n' > "$DOCKER_STUB_DIR/postgres-health-sequence"   # never healthy

  # Deterministically-unhealthy stub (never "healthy") -- a SHORT local override keeps this fast; the assertion below is on the die MESSAGE text only,
  # never on the exact "within Xs" figure, so it's independent of which deadline was used.
  run_update "$dir" POSTGRES_START_MAX_SECONDS=1

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit -- postgres starts but never reports healthy"
  assert_contains "$OUT" "postgres was started for the pre-update backup but never reported healthy" "should use the distinct never-healthy message, not the could-not-start one"
  assert_not_contains "$OUT" "Could not start postgres" "must not conflate the two distinct failure messages"
  assert_contains "$OUT" "docker compose up -d postgres" "should still point at the first remedy"
  assert_contains "$OUT" "--no-backup" "should still point at the second remedy"
  assert_file_absent "$dir/backups" "no backup dir should have been created"
}

test_external_postgres_topology_gets_accurate_remedy() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  printf 'backend\n' > "$DOCKER_STUB_DIR/compose-services"   # external Postgres -- no postgres service at all

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit -- there is no postgres service to back up"
  assert_contains "$OUT" "This deployment has no postgres service" "should name the real, structural cause"
  assert_contains "$OUT" "--no-backup" "should point at the first remedy"
  assert_contains "$OUT" "dump your own database" "should point at the second remedy"
  assert_not_contains "$OUT" "Could not start postgres" "must not use the misleading old message when there was never a service to start"
  assert_no_glob_match "$dir/docker-compose.yml.bak.*" "nothing should have been touched"
  assert_file_absent "$dir/backups" "no backup dir should have been created"
}

# --- SIGPIPE-under-pipefail (the real cause of the flakiness) -

# `postgres_in_compose()` (and caddy_in_compose()/backend_log_shows_migration_in_progress())
# used to be a plain `producer | grep -q ...` -- `grep -q` exits the INSTANT it matches, so
# on a multi-line services list where "postgres" isn't the last line, the still-writing
# producer gets SIGPIPE and exits 141, which `set -o pipefail` reports as the PIPELINE's own
# status -- turning a successful "yes, postgres is a service" lookup into an apparent
# failure. This is exactly the load-dependent-looking flakiness earlier rounds attributed to
# a slow host; it was a real race, reproducible without any load at all given the right
# timing. The docker stub's `compose-services-slow` control file (see its own header
# comment) manufactures that timing deterministically -- this test is RED against the old
# `| grep -qx postgres` code (fails reliably, not just sometimes) and GREEN against the
# fixed capture-then-match version, on every run, load or no load.
test_postgres_in_compose_survives_slow_multiline_services() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  : > "$DOCKER_STUB_DIR/compose-services-slow"   # postgres IS present -- just slow to say so

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code -- postgres_in_compose() must not be fooled by SIGPIPE into reporting 'no postgres service'"
  assert_not_contains "$OUT" "This deployment has no postgres service" "the SIGPIPE-corrupted exit status must never be read as -- there is no postgres service"
  local dump
  dump=$(find "$dir/backups" -name collhive.dump 2>/dev/null | head -n1)
  [[ -n "$dump" ]] || fail "backup dump file not found under $dir/backups -- postgres_in_compose() wrongly said postgres wasn't there"
}

test_env_key_warning() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"   # v2's env.example adds NEWLY_ADDED_KEY
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  assert_contains "$(with_log "$dir")" "New variable in this release's env.example, not present in .env: NEWLY_ADDED_KEY" "should warn about the new env.example key"
  assert_not_contains "$OUT" "New variable in this release's env.example, not present in .env: PGCRYPTO_KEY" "must not warn about a key already present in .env"
}

test_caddyfile_unchanged_gets_replaced() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"   # no sidecar yet -- seed_deploy_dir auto-seeds v1.0.0's own Caddyfile as the baseline
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  assert_file_eq "$dir/Caddyfile" "$FIXTURES/assets-v2/Caddyfile" "Caddyfile should be replaced with the new one"
  assert_glob_match "$dir/Caddyfile.bak.*" "old Caddyfile should be backed up (stamped)"
  assert_file_eq "$dir/.caddyfile-installed-by-update.sh" "$FIXTURES/assets-v2/Caddyfile" "sidecar should record what was installed"

  # Second update, unchanged since the first (now via the sidecar path, not the fetch path):
  # must replace cleanly again (no stop).
  new_case; dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "2.0.0" "$(cat "$FIXTURES/assets-v2/Caddyfile")"
  cp "$FIXTURES/assets-v2/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  # v3.0.0 -- content borrowed from the v1 fixture (just so it visibly differs from v2's),
  # but a HIGHER version number than "current" (2.0.0): using v1.0.0 here would be a
  # DOWNGRADE by semver, which the guard now correctly refuses regardless of --force, and
  # that's not what this half of the test is about.
  seed_release "v3.0.0" "$FIXTURES/assets-v1"
  printf 'v3.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" --force

  assert_eq "$CODE" "0" "exit code (second, unchanged-Caddyfile update)"
  assert_file_eq "$dir/Caddyfile" "$FIXTURES/assets-v1/Caddyfile" "unchanged Caddyfile should be replaced again with no stop"
}

test_caddyfile_first_run_unresolvable_previous_release_stops() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  rm -rf "$RELEASE_STUB_DIR/releases/v1.0.0"   # no baseline to compare against -- must NOT default to "unchanged"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit when the previous release's Caddyfile can't be resolved"
  assert_contains "$OUT" "Could not resolve the currently-installed release's own Caddyfile" "should explain why it's treating this as customised"
  assert_contains "$OUT" "Could not determine whether Caddyfile has been customised" "should use the UNRESOLVABLE-specific stop message, not the generic 'customisation detected' one (the two causes get different advice)"
  assert_contains "$OUT" "--accept-caddyfile" "should point at the escape hatch"
  assert_no_glob_match "$dir/docker-compose.yml.bak.*" "compose file must be untouched"
}

test_caddyfile_customisation_message_shows_reverse_proxy_diff() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  # Operator's Caddyfile == v1's shipped one PLUS a real hand-edit (customised) -- no
  # sidecar, so the fetch-the-previous-release path is exercised, comparing against the
  # TRUE v1.0.0 baseline (not a copy of whatever's on disk).
  local customised
  customised="$(cat "$FIXTURES/assets-v1/Caddyfile"; echo "# operator customisation: tls internal")"
  seed_deploy_dir "$dir" "1.0.0" "$customised"
  # seed_deploy_dir auto-seeds the "previous release" fixture from whatever's on disk --
  # which here is the CUSTOMISED content. Override it with the TRUE v1.0.0 release (what
  # was actually shipped), or the guard would compare the operator's file against a copy of
  # itself and never detect anything.
  seed_release "v1.0.0" "$FIXTURES/assets-v1"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"   # v2 also renames a reverse_proxy target
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit on Caddyfile customisation"
  assert_contains "$OUT" "Caddyfile customisation detected" "should stop"
  assert_contains "$OUT" "routing (reverse_proxy) lines that changed" "should call out the routing-specific diff"
  assert_contains "$OUT" "adminportal:3000" "the routing diff should name the NEW reverse_proxy target"
  assert_contains "$OUT" "admin:3000" "the routing diff should name the OLD reverse_proxy target too"
}

test_caddyfile_customised_is_kept_and_stops() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  # Steady-state path: a REAL sidecar already exists (this deployment WAS updated by
  # update.sh before), then the operator hand-edited it since.
  cp "$FIXTURES/assets-v1/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  { cat "$FIXTURES/assets-v1/Caddyfile"; echo "# operator customisation: tls internal"; } > "$dir/Caddyfile"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  local original_caddy_sum original_compose_sum
  original_caddy_sum=$(cksum < "$dir/Caddyfile")
  original_compose_sum=$(cksum < "$dir/docker-compose.yml")

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit on Caddyfile customisation"
  assert_contains "$OUT" "Caddyfile customisation detected" "should explain why it stopped"
  assert_file_exists "$dir/Caddyfile.new" "new Caddyfile should be saved as .new"
  assert_file_eq "$dir/Caddyfile.new" "$FIXTURES/assets-v2/Caddyfile" ".new should be the release's Caddyfile"
  assert_eq "$(cksum < "$dir/Caddyfile")" "$original_caddy_sum" "operator's Caddyfile must be untouched"
  assert_eq "$(cksum < "$dir/docker-compose.yml")" "$original_compose_sum" "compose file must be untouched too (guard runs before any install)"
  assert_no_glob_match "$dir/docker-compose.yml.bak.*" "compose must not have been backed up either"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "pull" "must stop before ever pulling/starting anything"
}

test_caddyfile_written_in_place_and_reloaded() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'caddy\nbackend\npostgres\n' > "$DOCKER_STUB_DIR/compose-services"
  printf 'caddy\n' > "$DOCKER_STUB_DIR/running-services"
  local inode_before
  inode_before=$(stat -c %i "$dir/Caddyfile")

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  local inode_after
  inode_after=$(stat -c %i "$dir/Caddyfile")
  assert_eq "$inode_after" "$inode_before" "Caddyfile must be written IN PLACE (cat >), not replaced via mv (bind-mount inode survival)"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "exec -T caddy caddy reload" "should reload caddy once it's running with the new Caddyfile"
}

test_probe_via_caddy_failure_is_advisory_by_default() {
  # the through-Caddy probe is best-effort by default -- a
  # successful backend upgrade must never be reported as UPDATE FAILED just because this
  # HOST can't reach its own public hostname (no NAT hairpinning on most cloud hosts,
  # split-horizon DNS, etc).
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'caddy\nbackend\npostgres\n' > "$DOCKER_STUB_DIR/compose-services"
  cat >> "$dir/.env" <<'EOF'
DOMAIN=chat.example.com
ADMIN_DOMAIN=admin.example.com
ENVIRONMENT=production
PUBLIC_URL=https://chat.example.com
EOF
  : > "$CURL_STUB_DIR/probe-fail"

  run_update "$dir"

  assert_eq "$CODE" "0" "a probe failure must NOT fail the update by default"
  assert_contains "$(with_log "$dir")" "WARNING: could not reach https://chat.example.com/ through Caddy" "should name the unreachable hostname"
  assert_contains "$(with_log "$dir")" "likely causes" "should explain the likely (often benign) causes"
  assert_contains "$OUT" "CollHive 2.0.0 is running." "the upgrade itself should still be reported as successful"
  assert_not_contains "$OUT" "UPDATE FAILED" "must not print the rollback block for an advisory-only probe failure"
  assert_file_contains "$dir/collhive.sh" "FIXTURE-COLLHIVE-SH-v2" "self-update should still happen -- the probe failing must not block it"
}

test_strict_probe_makes_probe_failure_fatal() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'caddy\nbackend\npostgres\n' > "$DOCKER_STUB_DIR/compose-services"
  cat >> "$dir/.env" <<'EOF'
DOMAIN=chat.example.com
ADMIN_DOMAIN=admin.example.com
ENVIRONMENT=production
PUBLIC_URL=https://chat.example.com
EOF
  : > "$CURL_STUB_DIR/probe-fail"

  run_update "$dir" --strict-probe

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit -- --strict-probe should make an unreachable hostname fatal"
  assert_contains "$OUT" "--strict-probe is set" "should explain why it's now fatal"
  assert_contains "$OUT" "UPDATE FAILED. To roll back:" "should print the rollback block"
}

test_pull_then_up_with_remove_orphans() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  local pull_line up_line
  pull_line=$(grep -n '^compose -f docker-compose.yml pull$' "$DOCKER_STUB_DIR/calls.log" | head -n1 | cut -d: -f1)
  up_line=$(grep -n '^compose -f docker-compose.yml up -d --remove-orphans$' "$DOCKER_STUB_DIR/calls.log" | head -n1 | cut -d: -f1)
  [[ -n "$pull_line" ]] || fail "pull was never called"
  [[ -n "$up_line" ]] || fail "up -d --remove-orphans was never called"
  if [[ -n "$pull_line" && -n "$up_line" ]]; then
    [[ "$pull_line" -lt "$up_line" ]] || fail "pull must happen before up (pull@$pull_line, up@$up_line)"
  fi
}

# --- BLOB_DATA_PATH created + chowned before `up -d` --

test_blob_dir_chown_succeeds_directly() {
  # "chown-ok" case: plain `chown` succeeds (this
  # script is already root, or -- as here -- the stub simply says yes) --
  # `sudo` must never even be invoked.
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  # Deliberately do NOT pre-create $dir/data/blobs -- this is the exact
  # "fresh install / first upgrade that introduces the mount" condition
  # the mount check closes: nothing has created it yet.
  assert_file_absent "$dir/data/blobs" "precondition: blob dir must not exist yet"

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  [[ -d "$dir/data/blobs" ]] || fail "BLOB_DATA_PATH directory was not created"
  assert_file_contains "$CHOWN_STUB_DIR/calls.log" "chown 10001:10001" "chown must be called with the pinned uid:gid"
  assert_not_contains "$(cat "$CHOWN_STUB_DIR/calls.log" 2>/dev/null || true)" "sudo" \
    "sudo must never be invoked when plain chown already succeeded"
  # Must happen strictly before `up -d` -- sequential by construction in
  # do_pull_and_up, but assert the directory exists at all only after a
  # run that reached `up -d` (proves this step didn't silently abort the
  # upgrade rather than just running too late).
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "up -d --remove-orphans" "must still reach up -d"
}

test_blob_dir_falls_back_to_sudo_when_plain_chown_fails() {
  # "sudo-ok" case: plain chown fails (not root --
  # the ordinary case on a real host), passwordless sudo succeeds.
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  : > "$CHOWN_STUB_DIR/chown-fail"

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  [[ -d "$dir/data/blobs" ]] || fail "BLOB_DATA_PATH directory was not created"
  assert_file_contains "$CHOWN_STUB_DIR/calls.log" "chown 10001:10001" "plain chown must still be attempted first"
  assert_file_contains "$CHOWN_STUB_DIR/calls.log" "sudo -n chown 10001:10001" \
    "sudo -n chown must be tried after plain chown fails"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "up -d --remove-orphans" "must still reach up -d"
}

test_blob_dir_stops_before_up_when_chown_and_sudo_both_fail() {
  # "both-fail" case -- the one MUST NOT fall
  # back to a world-writable chmod. update.sh must stop BEFORE `up -d`,
  # non-zero exit, naming the exact fix command.
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  : > "$CHOWN_STUB_DIR/chown-fail"
  : > "$CHOWN_STUB_DIR/sudo-fail"

  run_update "$dir"

  assert_eq "$CODE" "1" "exit code -- must refuse to proceed with the wrong owner"
  assert_file_contains "$CHOWN_STUB_DIR/calls.log" "chown 10001:10001" "plain chown must be attempted"
  assert_file_contains "$CHOWN_STUB_DIR/calls.log" "sudo -n chown 10001:10001" "sudo -n chown must be attempted"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "up -d" \
    "must NEVER reach up -d with the wrong owner still in place"
  assert_contains "$OUT" "sudo chown -R 10001:10001" "must print the exact fix command"
  assert_contains "$OUT" "$dir/data/blobs" "the fix command must name the real, absolute path"
  assert_not_contains "$OUT" "chmod 1777" "must NEVER fall back to a world-writable directory"
}

test_blob_dir_respects_custom_blob_data_path() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'BLOB_DATA_PATH=./custom-blobs\n' >> "$dir/.env"

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  [[ -d "$dir/custom-blobs" ]] || fail "custom BLOB_DATA_PATH directory was not created"
  assert_file_absent "$dir/data/blobs" "must not fall back to the default path once BLOB_DATA_PATH is set"
}

test_blob_dir_step_is_previewed_not_executed_in_dry_run() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" --dry-run

  assert_eq "$CODE" "0" "exit code"
  assert_file_absent "$dir/data/blobs" "dry-run must not actually create the blob directory"
  assert_contains "$OUT" "chown 10001:10001" "dry-run should still preview the blob-dir step"
}

test_pull_failure_triggers_rollback() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  : > "$DOCKER_STUB_DIR/pull-fail"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit when docker compose pull fails"
  assert_contains "$OUT" "docker compose pull/up failed" "should name what failed"
  assert_contains "$OUT" "UPDATE FAILED. To roll back:" "should print the rollback block"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log")" "up -d --remove-orphans" "must not attempt 'up' after a failed pull"
}

test_up_failure_triggers_rollback() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  : > "$DOCKER_STUB_DIR/up-fail"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit when docker compose up fails"
  assert_contains "$OUT" "docker compose pull/up failed" "should name what failed"
  assert_contains "$OUT" "UPDATE FAILED. To roll back:" "should print the rollback block"
}

test_rollback_block_ordering_and_stamped_names() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  printf 'unreachable\nunreachable\nunreachable\nunreachable\n' > "$DOCKER_STUB_DIR/health-sequence"

  # Deterministically-unhealthy stub (never "ok") -- a SHORT local override keeps this fast; every assertion below is on the rollback block's TEXT, never
  # on exact elapsed-time strings, so it's independent of which deadline was used.
  run_update "$dir" HEALTH_MAX_SECONDS=1

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit"
  local down_line restore_compose_line restore_caddy_line up_pg_line pg_restore_line up_line
  down_line=$(grep -n '^  docker compose -f docker-compose.yml down --remove-orphans$' <<<"$OUT" | head -n1 | cut -d: -f1)
  restore_compose_line=$(grep -n '^  mv docker-compose.yml.bak\.' <<<"$OUT" | head -n1 | cut -d: -f1)
  restore_caddy_line=$(grep -n '^  mv Caddyfile.bak\.' <<<"$OUT" | head -n1 | cut -d: -f1)
  up_pg_line=$(grep -n '^  docker compose -f docker-compose.yml up -d postgres$' <<<"$OUT" | head -n1 | cut -d: -f1)
  pg_restore_line=$(grep -n 'pg_restore' <<<"$OUT" | head -n1 | cut -d: -f1)
  up_line=$(grep -n '^  docker compose -f docker-compose.yml up -d --remove-orphans$' <<<"$OUT" | head -n1 | cut -d: -f1)
  for pair in "down_line:$down_line" "restore_compose_line:$restore_compose_line" "restore_caddy_line:$restore_caddy_line" "up_pg_line:$up_pg_line" "pg_restore_line:$pg_restore_line" "up_line:$up_line"; do
    [[ -n "${pair#*:}" ]] || fail "rollback block missing expected line: ${pair%%:*}"
  done
  if [[ -n "$down_line" && -n "$restore_compose_line" && -n "$restore_caddy_line" && -n "$up_pg_line" && -n "$pg_restore_line" && -n "$up_line" ]]; then
    [[ "$down_line" -lt "$restore_compose_line" ]] || fail "down must come before restoring files"
    [[ "$restore_compose_line" -lt "$up_pg_line" ]] || fail "restore must come before 'up -d postgres'"
    [[ "$up_pg_line" -lt "$pg_restore_line" ]] || fail "'up -d postgres' must come before pg_restore (ordering)"
    [[ "$pg_restore_line" -lt "$up_line" ]] || fail "pg_restore must come before the final 'up -d --remove-orphans'"
  fi
  [[ -f "$dir/docker-compose.yml.bak" ]] && fail "the .bak name must be STAMPED, not the bare old name"
  assert_glob_match "$dir/docker-compose.yml.bak.*" "a stamped .bak SHOULD exist"
}

test_assets_dir_skips_pull() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"   # steady-state sidecar -- this test is not about the no-baseline path
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" 2.0.0 --assets-dir "$FIXTURES/assets-v2"

  assert_eq "$CODE" "0" "exit code"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "pull" "--assets-dir must skip docker compose pull (offline)"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "up -d --remove-orphans" "--assets-dir must still bring the stack up"
  assert_not_contains "$(cat "$CURL_STUB_DIR/calls.log" 2>/dev/null || true)" "api.github.com" "--assets-dir must never touch GitHub"
}

test_health_degraded_then_ok() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"   # steady-state sidecar -- this test is not about the no-baseline path
  printf 'degraded\ndegraded\nok\n' > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" 2.0.0 --assets-dir "$FIXTURES/assets-v2"

  assert_eq "$CODE" "0" "exit code"
  # NOT asserting the leading "[0s/...]" elapsed-time prefix: under
  # severe host contention, even the FIRST poll's own fork+exec can occasionally take over
  # a real second by the time this line is logged, making it "[1s/...]" instead of
  # "[0s/...]" -- correctness here is "a degraded poll was logged, then ok", never the
  # exact wall-clock figure attached to it.
  assert_contains "$(with_log "$dir")" "backend health: degraded" "should log the first degraded poll"
  assert_contains "$(with_log "$dir")" "backend health: ok" "should eventually see ok"
  assert_contains "$(with_log "$dir")" "backend is healthy" "should report healthy"
  assert_contains "$OUT" "CollHive 2.0.0 is running." "should report the version now running"
}

test_health_extends_on_migration_in_progress() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"   # steady-state sidecar -- this test is not about the no-baseline path
  # 50 "unreachable" lines, THEN "ok" (clamped forever once the sequence is exhausted --
  # see the docker stub's own header comment) -- this must survive the
  # FIRST base window (HEALTH_MAX_SECONDS, overridden to 1s below) regardless of host
  # speed, so extension is genuinely exercised rather than skipped because the sequence
  # happened to reach "ok" before the deadline. 50 is comfortably above even a very fast
  # host's call rate at the harness's 0.05s poll interval (well under ~20 calls/s in
  # practice, once fork+exec overhead is counted) within one real second.
  local i
  { for ((i = 0; i < 50; i++)); do echo unreachable; done; echo ok; } > "$DOCKER_STUB_DIR/health-sequence"
  printf 'INFO alembic.runtime.migration: Running upgrade abc -> def
' > "$DOCKER_STUB_DIR/logs-content"

  # HEALTH_MAX_SECONDS overridden to a SHORT 1s (the base window) so the first extension is
  # reliably triggered quickly -- HEALTH_ABSOLUTE_MAX_SECONDS is deliberately left at the
  # generous global default (120s) so however many more 1s extensions it takes to actually
  # reach call 51 (however slow the host is) still comfortably fits; success genuinely
  # never depends on wall-clock SPEED, only on wall-clock BUDGET, which 120s amply provides.
  run_update "$dir" HEALTH_MAX_SECONDS=1 2.0.0 --assets-dir "$FIXTURES/assets-v2"

  assert_eq "$CODE" "0" "exit code -- should have extended the window instead of giving up"
  assert_contains "$(with_log "$dir")" "extending the health window" "should log that it extended the deadline"
  assert_contains "$(with_log "$dir")" "backend is healthy" "should eventually succeed"
}

test_health_failure_prints_logs_and_rollback() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"   # steady-state sidecar -- this test is not about the no-baseline path
  printf 'unreachable\nunreachable\nunreachable\nunreachable\n' > "$DOCKER_STUB_DIR/health-sequence"
  printf 'RuntimeError: Cannot add the personas.name uniqueness index (migration 0099)\n' > "$DOCKER_STUB_DIR/logs-content"

  # A deterministically-unhealthy stub (the sequence above never contains "ok", and the
  # log content never contains "alembic" so extension never triggers either) -- a SHORT
  # local override keeps this fast without asserting on exact timing
  # anywhere below; the global HEALTH_MAX_SECONDS=60 default is for scenarios that DO
  # eventually succeed, not this one.
  run_update "$dir" HEALTH_MAX_SECONDS=1 2.0.0 --assets-dir "$FIXTURES/assets-v2"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit when health never reaches ok"
  assert_contains "$OUT" "RuntimeError: Cannot add the personas.name uniqueness index" "should surface the backend's own log tail (migration refusal)"
  assert_contains "$OUT" "UPDATE FAILED. To roll back:" "should print the rollback block"
  local content
  content=$(cat "$dir/collhive.sh")
  assert_not_contains "$content" "FIXTURE-COLLHIVE-SH" "collhive.sh must NOT self-update on failure"
}

test_downgrade_refused_by_default() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "2.0.0"

  run_update "$dir" 1.0.0

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit -- a downgrade must be refused by default"
  assert_contains "$OUT" "is OLDER than the currently-installed" "should explain it's a downgrade"
  assert_contains "$OUT" "--allow-downgrade" "should point at the escape hatch"
  assert_no_glob_match "$dir/docker-compose.yml.bak.*" "must not have touched anything"
}

test_downgrade_allowed_with_flag() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "2.0.0"
  seed_release "v1.0.0" "$FIXTURES/assets-v1"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" 1.0.0 --allow-downgrade

  assert_eq "$CODE" "0" "exit code -- --allow-downgrade should let it proceed"
  assert_contains "$(with_log "$dir")" "--allow-downgrade: installing 1.0.0 over the newer 2.0.0 anyway" "should log that it's overriding the guard"
  assert_contains "$OUT" "CollHive 1.0.0 is running." "should have actually installed the older version"
}

test_self_update_only_on_success() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"   # steady-state sidecar -- this test is not about the no-baseline path
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" 2.0.0 --assets-dir "$FIXTURES/assets-v2"

  assert_eq "$CODE" "0" "exit code"
  assert_file_contains "$dir/collhive.sh" "FIXTURE-COLLHIVE-SH-v2" "collhive.sh should have been replaced with the fetched copy on success"
}

test_dry_run_touches_nothing() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"

  local before_compose before_caddy before_update_sh
  before_compose=$(cksum < "$dir/docker-compose.yml")
  before_caddy=$(cksum < "$dir/Caddyfile")
  before_update_sh=$(cksum < "$dir/collhive.sh")

  run_update "$dir" --dry-run

  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "[dry-run]" "should print dry-run notes"
  assert_eq "$(cksum < "$dir/docker-compose.yml")" "$before_compose" "dry-run must not touch the compose file"
  assert_eq "$(cksum < "$dir/Caddyfile")" "$before_caddy" "dry-run must not touch the Caddyfile"
  assert_eq "$(cksum < "$dir/collhive.sh")" "$before_update_sh" "dry-run must not self-update"
  assert_no_glob_match "$dir/docker-compose.yml.bak.*" "dry-run must not create any .bak file"
  assert_file_absent "$dir/backups" "dry-run must not create a backups dir"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "up -d" "dry-run must never actually run docker compose up"
}

test_dry_run_with_assets_dir_previews_real_diff() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  # Give it a real, matching sidecar so the "no baseline yet" network path (which
  # --assets-dir can never resolve, by design) doesn't make this dry run preview a stop --
  # this test is about dry-run's own no-mutation guarantee, not about the no-baseline path.
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"

  run_update "$dir" 2.0.0 --assets-dir "$FIXTURES/assets-v2" --dry-run

  assert_eq "$CODE" "0" "exit code"
  assert_header "$OUT" 1.0.0 2.0.0 "both versions are known immediately (explicit, no network)"
  assert_no_glob_match "$dir/docker-compose.yml.bak.*" "dry-run + assets-dir must still not mutate anything"
}

test_missing_required_files_preflight() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  mkdir -p "$dir"
  cp "$COLLHIVE_SH" "$dir/collhive.sh"
  chmod +x "$dir/collhive.sh"
  # No docker-compose.yml, no .env, no Caddyfile.

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit with no deployment files present"
  assert_contains "$OUT" "docker-compose.yml not found" "should name the missing file"
}

# --- GitHub renames a leading-dot asset name -----

test_env_example_asset_renamed_by_github_is_found() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  # Simulate a release shipped under the OLD (pre-fix) asset name: GitHub rewrote a leading
  # "." to "default." on upload. No "env.example" asset present at all under that name -- only
  # "default.env.example".
  mkdir -p "$RELEASE_STUB_DIR/releases/v2.0.0"
  cp "$FIXTURES/assets-v2/docker-compose.yml" "$RELEASE_STUB_DIR/releases/v2.0.0/docker-compose.yml"
  cp "$FIXTURES/assets-v2/Caddyfile" "$RELEASE_STUB_DIR/releases/v2.0.0/Caddyfile"
  cp "$FIXTURES/assets-v2/env.example" "$RELEASE_STUB_DIR/releases/v2.0.0/default.env.example"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir"

  assert_eq "$CODE" "0" "exit code"
  assert_contains "$(with_log "$dir")" "New variable in this release's env.example, not present in .env: NEWLY_ADDED_KEY" "warn_new_env_keys must still fire even though the real asset was named default.env.example"
}

test_missing_required_asset_dies_loudly() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  # The release fixture (tag directory) exists -- so the lookup succeeds -- but is
  # missing a REQUIRED asset (Caddyfile). Must not silently proceed.
  mkdir -p "$RELEASE_STUB_DIR/releases/v2.0.0"
  cp "$FIXTURES/assets-v2/docker-compose.yml" "$RELEASE_STUB_DIR/releases/v2.0.0/docker-compose.yml"
  cp "$FIXTURES/assets-v2/env.example" "$RELEASE_STUB_DIR/releases/v2.0.0/env.example"
  # Caddyfile deliberately omitted.
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit when a required asset is missing"
  assert_contains "$OUT" "has no asset named Caddyfile" "should name the missing asset explicitly"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" "pull" "must not proceed to pull/up with a broken asset set"
}

# --- the Caddyfile guard's escape hatch (--accept-caddyfile) --------------------------

test_accept_caddyfile_installs_when_unresolvable() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  rm -rf "$RELEASE_STUB_DIR/releases/v1.0.0"   # no baseline to compare against -- would normally stop
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" --accept-caddyfile

  assert_eq "$CODE" "0" "--accept-caddyfile should let an otherwise-unresolvable first run proceed"
  assert_contains "$(with_log "$dir")" "--accept-caddyfile: installing the release's Caddyfile" "should log that the flag overrode the guard"
  assert_file_eq "$dir/Caddyfile" "$FIXTURES/assets-v2/Caddyfile" "the release's Caddyfile should actually be installed"
  assert_file_eq "$dir/.caddyfile-installed-by-update.sh" "$FIXTURES/assets-v2/Caddyfile" "the sidecar should be recorded, unblocking future runs"
}

test_unresolvable_caddyfile_names_missing_asset_reason() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  # The fixture exists for v1.0.0 (so the lookup succeeds) but carries NO Caddyfile
  # asset at all -- the shape of a release that predates the dotless upload.
  rm -f "$RELEASE_STUB_DIR/releases/v1.0.0/Caddyfile"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit"
  assert_contains "$OUT" "release v1.0.0 has no Caddyfile asset" "should name the SPECIFIC reason, not just a generic 'could not resolve'"
  assert_contains "$OUT" "--accept-caddyfile" "should point at the escape hatch"
  assert_contains "$OUT" "If you have NOT changed it by hand" "the unresolvable-specific message should differ from the genuinely-differs one"
}

# --- the reverse_proxy diff must not be polluted by line-number shifts -----------------

test_reverse_proxy_diff_ignores_line_number_shifts() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  # The operator's own `tls internal` line is inserted ABOVE the reverse_proxy lines in each
  # site block, shifting every subsequent line number down by one -- with `grep -n`, this
  # makes ALL FOUR reverse_proxy lines look "changed" even though two are byte-identical to
  # rp-v1's. See the rp-v1/rp-v2 fixtures' own header comment.
  local customised
  customised="$(sed -e '1a\	tls internal' -e '5a\	tls internal' "$FIXTURES/rp-v1/Caddyfile")"
  seed_deploy_dir "$dir" "1.0.0" "$customised"
  seed_release "v1.0.0" "$FIXTURES/rp-v1"   # override seed_deploy_dir's auto-seed with the TRUE (uncustomised) baseline
  seed_release "v2.0.0" "$FIXTURES/rp-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"

  run_update "$dir"

  [[ "$CODE" -ne 0 ]] || fail "expected a non-zero exit on Caddyfile customisation"
  assert_contains "$OUT" "routing (reverse_proxy) lines that changed" "should call out the routing-specific diff"
  # The FULL diff above the routing-specific section legitimately shows /api/* as unified-
  # diff CONTEXT (unchanged lines are expected there) -- scope this assertion to just the
  # routing-specific section itself, which is the actual claim under test.
  local routing_section
  routing_section=$(printf '%s\n' "$OUT" | sed -n '/routing (reverse_proxy) lines that changed/,$p')
  assert_contains "$routing_section" "reverse_proxy web:3001" "should show the new chat-side target"
  assert_contains "$routing_section" "reverse_proxy admin:3000" "should show the new admin-side target"
  assert_not_contains "$routing_section" "reverse_proxy /api/* backend:8000" "the UNCHANGED /api/* lines must not appear in the routing-specific diff -- only what actually changed"
}

# --- the downgrade guard logs when it can't parse a version, instead of silently skipping ---

test_downgrade_guard_skip_is_logged_for_non_semver() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v2.0.0-rc1" "$FIXTURES/assets-v2"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" 2.0.0-rc1

  assert_eq "$CODE" "0" "exit code"
  assert_contains "$(with_log "$dir")" "Skipping the downgrade guard" "a non-X.Y.Z target should be called out, not silently ignored"
}

# =============================================================================================

test_health_gate_asks_for_the_liveness_probe_not_the_chat_runner_check() {
  # The upgrade gate judges database + bus only, so a
  # deployment with no chat runner (or a waiting queue) can still be upgraded.
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v1.1.0" "$FIXTURES/assets-v2"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"

  run_update "$dir" 1.1.0

  assert_eq "$CODE" "0" "exit code"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "api/health?probe=liveness" "the gate must use the liveness probe"
}

test_enabled_compose_profiles_are_passed_and_their_services_verified() {
  # COMPOSE_PROFILES in .env is honoured by update.sh
  # explicitly, and the runner containers must be running after the update.
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v1.1.0" "$FIXTURES/assets-v2"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'COMPOSE_PROFILES=chat-runners\n' >> "$dir/.env"
  printf 'chat-runner\n' > "$DOCKER_STUB_DIR/running-services"

  run_update "$dir" 1.1.0

  assert_eq "$CODE" "0" "exit code"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "--profile chat-runners" "the profile must be passed to compose"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "ps -q chat-runner" "the runner containers must be verified"
}

test_a_missing_profile_service_fails_the_update() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  seed_release "v1.1.0" "$FIXTURES/assets-v2"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  printf 'COMPOSE_PROFILES=environments,chat-runners\n' >> "$dir/.env"
  printf 'sandbox-runner\negress-proxy\n' > "$DOCKER_STUB_DIR/running-services"

  run_update "$dir" 1.1.0

  assert_not_contains "$CODE" "0" "a runner that is not running must fail the update"
  assert_contains "$OUT" "chat-runner" "should name the missing service"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "--profile environments" "both profiles are passed"
}

# A service absent from the compose file makes current `docker compose ps ... <svc>` exit
# non-zero; update.sh must read that as "not running", not die silently under `set -e`.
_missing_services_case() {  # $1 = services (space separated); rest = update.sh args
  local svcs="$1"; shift
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
  tr ' ' '\n' <<<"$svcs" > "$DOCKER_STUB_DIR/missing-services"
  # ...and `config --services` agrees: those services are not in the compose file at all.
  printf 'backend\n' > "$DOCKER_STUB_DIR/compose-services"
  [[ " $svcs " == *" postgres "* ]] || printf 'postgres\n' >> "$DOCKER_STUB_DIR/compose-services"
  [[ " $svcs " == *" caddy "* ]] || printf 'caddy\n' >> "$DOCKER_STUB_DIR/compose-services"
  run_update "$dir" 2.0.0 --assets-dir "$FIXTURES/assets-v2" "$@"
  assert_eq "$CODE" "0" "exit code -- a service missing from the compose file must not abort the script"
  assert_contains "$OUT" "CollHive update:" "should get past the preflight state reads"
}

test_missing_backend_service_does_not_abort_or_short_circuit() {
  # backend_container_state() must read a failed `compose ps backend` as "not running".
  _missing_services_case backend --dry-run --no-backup
  assert_not_contains "$OUT" "Already on" "an unreadable backend state must not short-circuit as already current"
}
test_missing_postgres_service_dry_run() { _missing_services_case postgres --dry-run --no-backup; }
test_missing_caddy_service_dry_run() { _missing_services_case caddy --dry-run --no-backup; }
test_missing_postgres_and_caddy_services_dry_run() { _missing_services_case "postgres caddy" --dry-run --no-backup; }
test_missing_postgres_service_real_run() {
  _missing_services_case postgres --no-backup
  assert_contains "$OUT" "CollHive 2.0.0 is running." "the update should complete"
}
test_missing_caddy_service_real_run() {
  _missing_services_case caddy --no-backup
  assert_contains "$OUT" "CollHive 2.0.0 is running." "the update should complete"
}
test_missing_postgres_and_caddy_services_real_run() {
  _missing_services_case "postgres caddy" --no-backup
  assert_contains "$OUT" "CollHive 2.0.0 is running." "the update should complete"
}

# =============================================================================================
# collhive.sh install, the checksum and interactive-update cases
# (each runs once, not once per entry mode)
# =============================================================================================

# --- fixtures for these cases ------------------------------------------------------------

# What a release carries, for install: the repo's real env.example and the real scripts.
INSTALL_ASSETS="$FIXTURES/install-assets"
mkdir -p "$INSTALL_ASSETS"
cp "$FIXTURES/assets-v2/docker-compose.yml" "$FIXTURES/assets-v2/Caddyfile" "$INSTALL_ASSETS/"
cp "$REPO_ROOT/.env.example" "$INSTALL_ASSETS/env.example"
cp "$COLLHIVE_SH" "$INSTALL_ASSETS/collhive.sh"
write_sums "$INSTALL_ASSETS"

# A release that adds three settings to env.example: one with a default, one unset, one secret.
mkdir -p "$FIXTURES/assets-v3"
cp "$FIXTURES/assets-v2/." "$FIXTURES/assets-v3/" -r
sed -i 's/collhive-backend:2.0.0/collhive-backend:3.0.0/' "$FIXTURES/assets-v3/docker-compose.yml"
cat > "$FIXTURES/assets-v3/env.example" <<'EOF'
DOMAIN=chat.example.com
ADMIN_DOMAIN=admin.example.com
PGCRYPTO_KEY=

# How many widgets one user may keep.
# Counted per workspace.
NEW_FEATURE_LIMIT=25

# Optional display name for the widget board.
NEW_FEATURE_NAME=

# Token the widget service signs with.
NEW_SERVICE_TOKEN=
EOF
write_sums "$FIXTURES/assets-v3"

# A release whose env.example also has a key the install handles itself (POSTGRES_PASSWORD), one
# whose example value is a placeholder, and one whose default holds a "$".
mkdir -p "$FIXTURES/assets-v4"
cp "$FIXTURES/assets-v3/." "$FIXTURES/assets-v4/" -r
sed -i 's/collhive-backend:3.0.0/collhive-backend:4.0.0/' "$FIXTURES/assets-v4/docker-compose.yml"
cat > "$FIXTURES/assets-v4/env.example" <<'EOF'
DOMAIN=chat.example.com
ADMIN_DOMAIN=admin.example.com
PGCRYPTO_KEY=

# The database password.
POSTGRES_PASSWORD=changeme-generate-a-real-password

# Who gets the widget reports.
NEW_CONTACT=ops@example.com

# What one widget costs.
NEW_PRICE=$5
EOF
write_sums "$FIXTURES/assets-v4"

# The line the bootstrap admin seed writes, as `docker compose logs` shows it (JSON log).
SETUP_LINK_URL="https://chat.acme.test/setup/Zk3-_abcDEF0123456789xyz"
seed_install_logs() {
  printf 'backend-1  | {"ts": "2026-12-29T10:00:00.000", "level": "INFO", "logger": "backend.db.seed", "msg": "BOOTSTRAP ADMIN SETUP LINK (one-time, use it to set the admin password): %s [email=boss@example.com] (the same token also works at <Studio origin>/admin/setup/Zk3-_abcDEF0123456789xyz — sign in at Studio once the password is set)"}\n' "$SETUP_LINK_URL" > "$DOCKER_STUB_DIR/logs-content"
}

# STD_ARGS: a complete, valid non-interactive answer set for the install at $1.
std_args() {
  STD_ARGS=(--non-interactive --yes --dir "$1" --domain chat.acme.test --admin-domain admin.acme.test
    --acme-email ops@example.com --admin-email boss@example.com
    --assets-dir "$INSTALL_ASSETS" --version 9.9.9)
}

# Runs `collhive.sh install` (the repo's own copy) with the given args; leading KEY=VALUE
# arguments go to this one run's environment only.
run_install() {
  local -a envs=()
  while [[ $# -gt 0 && "$1" == *=* ]]; do envs+=("$1"); shift; done
  OUT="$(cd "$WORK" && env "${envs[@]}" bash "$COLLHIVE_SH" install --verbose "$@" 2>&1 </dev/null)"
  CODE=$?
}

# A fake terminal: runs "$@" under `script` with $1 fed to it as typed input (printf %b
# escapes), so stdin AND stdout are real terminals and /dev/tty answers. Output (CRs
# stripped) goes to $OUT, the exit status to $CODE. The terminal keeps its echo ON, so a
# typed answer shows in $OUT unless the script under test turned echo off for it.
#
# TTY_LATE_AFTER / TTY_LATE: a secret answer is not typed ahead with the rest. TTY_LATE (printf
# %b escapes) is written only once the run's output contains the text TTY_LATE_AFTER (the
# secret's own prompt), so the script has switched echo off by the time it arrives -- no
# sleeps, nothing to race. Any failure to see the prompt in 60 s ends the run.
run_tty() {
  local answers="$1"; shift
  local cmd="" a
  for a in "$@"; do cmd+="$(printf '%q ' "$a")"; done
  local tdir outf fifo
  tdir="$(mktemp -d "$WORK/tty.XXXXXX")"; outf="$tdir/out"; fifo="$tdir/in"
  mkfifo "$fifo"; : > "$outf"
  ( cd "$WORK" && PROMPT_TTY=/dev/tty timeout 120 script -qec "$cmd" /dev/null < "$fifo" > "$outf" 2>&1; echo $? > "$tdir/code" ) &
  local bg=$!
  exec 9> "$fifo"
  printf '%b' "$answers" >&9
  if [[ -n "${TTY_LATE_AFTER:-}" ]]; then
    local i
    for ((i = 0; i < 1200; i++)); do
      grep -qF -- "$TTY_LATE_AFTER" "$outf" && break
      sleep 0.05
    done
    grep -qF -- "$TTY_LATE_AFTER" "$outf" || { exec 9>&-; kill "$bg" 2>/dev/null; fail "run_tty: never saw the prompt [$TTY_LATE_AFTER]"; }
    printf '%b' "${TTY_LATE:-}" >&9
  fi
  exec 9>&-
  wait "$bg"
  CODE="$(cat "$tdir/code" 2>/dev/null || echo 1)"
  OUT="$(cat "$outf")"
  OUT="${OUT//$'\r'/}"
  rm -rf "$tdir"
}

# A PATH that lacks the given commands, to stand in for a host that does not have them: the
# harness's stubs plus every command the scripts need, minus the named ones.
path_without() {
  local dir="$WORK/path-without-$*" cmd
  dir="${dir// /-}"
  rm -rf "$dir"; mkdir -p "$dir"
  for cmd in bash env mktemp date grep sed awk cat tr head tail cut dirname basename readlink realpath rm mv cp chmod mkdir stat id sleep sha256sum openssl jq curl timeout wc sort comm ls cmp diff paste tee xargs true false printf find; do
    [[ " $* " == *" $cmd "* ]] && continue
    command -v "$cmd" >/dev/null 2>&1 && ln -sf "$(command -v "$cmd")" "$dir/$cmd"
  done
  local f
  for f in "$FAKE_BIN"/*; do
    [[ " $* " == *" $(basename "$f") "* ]] && continue
    ln -sf "$f" "$dir/$(basename "$f")"
  done
  printf '%s' "$dir"
}

env_value() {  # $1 = file, $2 = key
  grep -E "^$2=" "$1" | tail -n1 | cut -d= -f2-
}

# No secret value may be in what the run printed, nor in any stub command's recorded argv.
assert_no_secret_leaks() {  # $1 = the install folder
  local key v
  for key in MESSAGE_ENCRYPTION_KEY PGCRYPTO_KEY WEB_SESSION_SIGNING_KEY POSTGRES_PASSWORD SANDBOX_RUNNER_TOKEN; do
    v="$(env_value "$1/.env" "$key")"
    [[ ${#v} -ge 24 ]] || continue
    assert_not_contains "$OUT" "$v" "the output must not show $key"
    local hits
    hits="$(grep -rlF -- "$v" "$DOCKER_STUB_DIR" "$CURL_STUB_DIR" "$CHOWN_STUB_DIR" "$MISC_STUB_DIR" "$RELEASE_STUB_DIR" 2>/dev/null || true)"
    assert_eq "$hits" "" "no stub command may have been given $key in its argv"
  done
}

# --- install: preflight ------------------------------------------------------------------

test_install_not_linux() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  echo Darwin > "$MISC_STUB_DIR/os"
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure on a non-Linux host"
  assert_contains "$OUT" "supports Linux only (this is Darwin)" "names the OS"
  assert_file_absent "$dir" "nothing is created"
}

test_install_no_docker() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  OUT="$(cd "$WORK" && PATH="$(path_without docker)" bash "$COLLHIVE_SH" install "${STD_ARGS[@]}" 2>&1 </dev/null)"; CODE=$?
  [[ "$CODE" -ne 0 ]] || fail "expected a failure with no docker"
  assert_contains "$OUT" "Docker is not installed" "says docker is missing"
  assert_contains "$OUT" "docs.docker.com/engine/install" "links Docker's install guide"
}

test_install_docker_permission_denied() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  echo "permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock" > "$DOCKER_STUB_DIR/info-fail"
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure without docker access"
  assert_contains "$OUT" "cannot use Docker" "says the user cannot reach docker"
  assert_contains "$OUT" "docker group" "names the docker group"
  assert_contains "$OUT" "sudo" "mentions running with sudo"
}

test_install_docker_daemon_down() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?" > "$DOCKER_STUB_DIR/info-fail"
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure with the daemon down"
  assert_contains "$OUT" "daemon does not answer" "says the daemon is down"
}

test_install_compose_v1_refused() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  echo "1.29.2" > "$DOCKER_STUB_DIR/compose-version"
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure with Compose v1"
  assert_contains "$OUT" "Compose 1.29.2 is too old" "names the old version"
}

test_install_compose_plugin_missing() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  : > "$DOCKER_STUB_DIR/compose-missing"
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure with no Compose plugin"
  assert_contains "$OUT" "Docker Compose v2 is not available" "says Compose is missing"
}

test_install_ports_busy_names_the_process() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  printf 'LISTEN 0 511 0.0.0.0:80 0.0.0.0:* users:(("nginx",pid=812,fd=6))\n' > "$MISC_STUB_DIR/ss-output"
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure with port 80 busy"
  assert_contains "$OUT" "Port 80 is already in use by nginx" "names the port and the process"
  printf 'LISTEN 0 511 [::]:443 [::]:*\n' > "$MISC_STUB_DIR/ss-output"
  run_install "${STD_ARGS[@]}"
  assert_contains "$OUT" "Port 443 is already in use" "port 443 too, without a process name when ss shows none"
}

test_install_low_memory_stops_and_warns() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  printf 'MemTotal:       1048576 kB\n' > "$PROC_MEMINFO"
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure with 1 GB of memory"
  assert_contains "$OUT" "has 1024 MB of memory" "states the memory"
  assert_file_absent "$dir" "nothing is created"
  # Between the two thresholds it warns and goes on.
  new_case; dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  printf 'MemTotal:       3145728 kB\n' > "$PROC_MEMINFO"
  run_install "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "3 GB only warns"
  assert_contains "$OUT" "WARNING: this machine has 3072 MB of memory" "the warning"
}

test_install_memory_threshold_allows_for_memtotal() {
  # A "4 GB" machine reports about 3.8 GiB: no warning. 3 GiB warns.
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  printf 'MemTotal:        3900000 kB\n' > "$PROC_MEMINFO"
  run_install "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "exit code"
  assert_not_contains "$OUT" "WARNING: this machine has" "3.7 GiB is a 4 GB machine: no warning"
}

test_install_non_numeric_thresholds_fail_loudly() {
  local v
  for v in MIN_MEMORY_MB_STOP MIN_MEMORY_MB_WARN MIN_DISK_GB SETUP_LINK_WAIT_SECONDS; do
    new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
    run_install "$v=lots" "${STD_ARGS[@]}"
    [[ "$CODE" -ne 0 ]] || fail "expected $v=lots to fail"
    assert_contains "$OUT" "$v must be a whole number" "names $v"
    assert_file_absent "$dir" "nothing is created"
  done
}

test_install_low_disk_stops() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  echo 5000000 > "$MISC_STUB_DIR/df-avail-kb"
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure with 4 GB free"
  assert_contains "$OUT" "Only 4 GB are free" "states the free space"
  assert_file_absent "$dir" "nothing is created"
}

test_install_missing_tool() {
  local tool
  for tool in curl openssl sha256sum jq; do
    new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
    OUT="$(cd "$WORK" && PATH="$(path_without "$tool")" bash "$COLLHIVE_SH" install "${STD_ARGS[@]}" 2>&1 </dev/null)"; CODE=$?
    [[ "$CODE" -ne 0 ]] || fail "expected a failure without $tool"
    assert_contains "$OUT" "$tool is not installed" "names the missing tool $tool"
  done
}

# --- install: the questions --------------------------------------------------------------

test_install_same_domain_twice() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  run_install "${STD_ARGS[@]}" --admin-domain CHAT.acme.test
  [[ "$CODE" -ne 0 ]] || fail "expected a failure with the same domain twice"
  assert_contains "$OUT" "two different hostnames" "says they must differ (case-insensitively)"
  assert_file_absent "$dir" "nothing is created"
}

test_install_invalid_hostname_and_email() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  local bad
  for bad in "https://chat.acme.test" "chat.acme.test:8443" "-bad.example.com" "localhost" "a_b.example.com" "1.2.3.4"; do
    run_install "${STD_ARGS[@]}" --domain "$bad"
    [[ "$CODE" -ne 0 ]] || fail "expected '$bad' to be refused as a domain"
    assert_contains "$OUT" "--domain: it must be a hostname" "names the flag for '$bad'"
  done
  for bad in "nobody" "a@b" "a b@example.com" "x@y@example.com"; do
    run_install "${STD_ARGS[@]}" --admin-email "$bad"
    [[ "$CODE" -ne 0 ]] || fail "expected '$bad' to be refused as an email"
    assert_contains "$OUT" "--admin-email: it must look like" "names the flag for '$bad'"
  done
  run_install "${STD_ARGS[@]}" --acme-email "nope"
  assert_contains "$OUT" "--acme-email: it must look like" "the certificate email too"
}

test_install_existing_folder_refused() {
  local entry
  for entry in .env docker-compose.yml data; do
    new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
    mkdir -p "$dir"
    if [[ "$entry" == data ]]; then mkdir "$dir/data"; else : > "$dir/$entry"; fi
    run_install "${STD_ARGS[@]}"
    [[ "$CODE" -ne 0 ]] || fail "expected a folder holding $entry to be refused"
    assert_contains "$OUT" "already holds $entry" "names $entry"
    assert_contains "$OUT" "collhive.sh update" "points at update"
    assert_contains "$OUT" "delete the folder" "says how to start clean"
  done
}

_chown_calls_naming() {  # $1 = a path: the recorded sudo/chown calls that mention it
  grep -F -- "$1" "$CHOWN_STUB_DIR/calls.log" 2>/dev/null | grep -E '(^|[ ])(chown|sudo)' | grep -vF -- "$1/" || true
}

test_install_existing_unwritable_folder_refused_and_never_chowned() {
  [[ "$(id -u)" != 0 ]] || { echo "  (skipped: running as root)"; return 0; }
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  mkdir -p "$dir"; chmod 555 "$dir"
  run_install "${STD_ARGS[@]}"
  chmod 755 "$dir"
  [[ "$CODE" -ne 0 ]] || fail "expected an unwritable existing folder to be refused"
  assert_contains "$OUT" "cannot write to it" "says why"
  assert_contains "$OUT" "does not change the owner of an existing folder" "and that it never chowns"
  assert_eq "$(_chown_calls_naming "$dir")" "" "no sudo or chown was run on that folder"
  assert_not_contains "$(cat "$CHOWN_STUB_DIR/calls.log" 2>/dev/null || true)" "sudo" "no sudo at all"
  # A path such as /usr/local is exactly that case: it is root's, so it is refused untouched.
  new_case; std_args /usr/local
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected /usr/local to be refused"
  assert_not_contains "$(cat "$CHOWN_STUB_DIR/calls.log" 2>/dev/null || true)" "/usr/local" "never chowned"
}

test_install_existing_non_empty_folder_refused() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  mkdir -p "$dir"; echo precious > "$dir/notes.txt"
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected a non-empty folder to be refused"
  assert_contains "$OUT" "is not empty" "says why"
  assert_eq "$(cat "$dir/notes.txt")" "precious" "its content is untouched"
  assert_eq "$(_chown_calls_naming "$dir")" "" "no chown on it"
}

test_install_existing_empty_writable_folder_is_used_unchanged() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  mkdir -p "$dir"
  run_install "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "exit code"
  assert_file_exists "$dir/.env" "installed into it"
  assert_eq "$(_chown_calls_naming "$dir")" "" "the folder itself was never chowned"
}

test_install_folder_holding_only_the_downloaded_script_is_used() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  mkdir -p "$dir"; cp "$INSTALL_ASSETS/collhive.sh" "$INSTALL_ASSETS/SHA256SUMS" "$dir/"
  run_install "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "a folder holding only collhive.sh and SHA256SUMS (what curl -O leaves) is fine"
  assert_file_exists "$dir/.env" "installed into it"
  # Anything else beside them still refuses it.
  new_case; dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  mkdir -p "$dir"; cp "$INSTALL_ASSETS/collhive.sh" "$dir/"; : > "$dir/.hidden"
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "a hidden extra file must still refuse the folder"
  assert_contains "$OUT" "is not empty" "says why"
}

test_install_ignores_a_generic_INSTALL_DIR_variable() {
  new_case; local dir="$WORK/case-$CASE_N/stray"
  run_install INSTALL_DIR="$dir" --non-interactive --yes --domain chat.acme.test --admin-domain admin.acme.test \
    --acme-email ops@example.com --admin-email boss@example.com --assets-dir "$INSTALL_ASSETS" --version 9.9.9
  [[ "$CODE" -ne 0 ]] || fail "INSTALL_DIR in the environment must not pick the folder"
  assert_contains "$OUT" "--dir" "the missing --dir is named"
  assert_file_absent "$dir" "nothing was created there"
}

test_install_sudo_creates_only_a_folder_it_made_and_never_prompts_unattended() {
  [[ "$(id -u)" != 0 ]] || { echo "  (skipped: running as root)"; return 0; }
  new_case; local parent="$WORK/case-$CASE_N/rootowned" dir; dir="$parent/inst"; std_args "$dir"; seed_install_logs
  mkdir -p "$parent"; chmod 555 "$parent"; : > "$CHOWN_STUB_DIR/sudo-makes-dirs"
  run_install "${STD_ARGS[@]}"
  chmod 755 "$parent"
  assert_eq "$CODE" "0" "exit code"
  assert_file_contains "$CHOWN_STUB_DIR/calls.log" "sudo -n mkdir -p $dir" "unattended: sudo -n"
  assert_file_contains "$CHOWN_STUB_DIR/calls.log" "sudo -n chown $(id -u):$(id -g) $dir" "the new folder is handed over"
  assert_not_contains "$(grep -E '^sudo [^-]' "$CHOWN_STUB_DIR/calls.log" || true)" "sudo mkdir" "never a bare sudo"
}

test_install_non_interactive_names_each_missing_answer() {
  new_case; local dir="$WORK/case-$CASE_N/inst"
  local -a all=(--dir "$dir" --domain chat.acme.test --admin-domain admin.acme.test --acme-email ops@example.com --admin-email boss@example.com --yes)
  local -a flags=(--dir --domain --admin-domain --acme-email --admin-email --yes)
  local i j want
  for ((i = 0; i < ${#flags[@]}; i++)); do
    local -a args=(--non-interactive --assets-dir "$INSTALL_ASSETS" --version 9.9.9)
    for ((j = 0; j < ${#flags[@]}; j++)); do
      ((j == i)) && continue
      if [[ "${flags[$j]}" == --yes ]]; then args+=(--yes); else args+=("${flags[$j]}" "$(printf '%s\n' "${all[@]}" | sed -n "$((2 * j + 2))p")"); fi
    done
    run_install PROMPT_TTY=/nonexistent/tty "${args[@]}"
    [[ "$CODE" -ne 0 ]] || fail "expected a failure without ${flags[$i]}"
    want="Missing answer: ${flags[$i]} is required"
    assert_contains "$OUT" "$want" "names ${flags[$i]} as missing"
  done
  assert_file_absent "$dir" "nothing is created"
}

test_install_non_interactive_never_opens_the_terminal() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  run_install PROMPT_TTY=/nonexistent/tty "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "a full non-interactive install needs no terminal"
}

test_install_interactive_without_a_terminal_says_so() {
  new_case
  run_install PROMPT_TTY=/nonexistent/tty --dir "$WORK/case-$CASE_N/inst"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure with no terminal to ask on"
  assert_contains "$OUT" "No terminal to ask on" "says why"
}

# --- install: a full run -----------------------------------------------------------------

test_install_writes_env_and_leaves_the_rest_alone() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  run_install "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "exit code"
  assert_file_exists "$dir/.env" ".env"
  assert_eq "$(stat -c %a "$dir/.env")" "600" ".env mode"
  assert_eq "$(env_value "$dir/.env" DOMAIN)" "chat.acme.test" "DOMAIN"
  assert_eq "$(env_value "$dir/.env" ADMIN_DOMAIN)" "admin.acme.test" "ADMIN_DOMAIN"
  assert_eq "$(env_value "$dir/.env" ACME_EMAIL)" "ops@example.com" "ACME_EMAIL"
  assert_eq "$(env_value "$dir/.env" BOOTSTRAP_ADMIN_EMAIL)" "boss@example.com" "BOOTSTRAP_ADMIN_EMAIL (uncommented)"
  [[ "$(env_value "$dir/.env" MESSAGE_ENCRYPTION_KEY)" =~ ^[0-9a-f]{64}$ ]] || fail "MESSAGE_ENCRYPTION_KEY is not 64 hex characters"
  [[ "$(env_value "$dir/.env" PGCRYPTO_KEY)" =~ ^[0-9a-f]{64}$ ]] || fail "PGCRYPTO_KEY is not 64 hex characters"
  [[ "$(env_value "$dir/.env" WEB_SESSION_SIGNING_KEY)" =~ ^[0-9a-f]{64}$ ]] || fail "WEB_SESSION_SIGNING_KEY is not 64 hex characters"
  [[ "$(env_value "$dir/.env" POSTGRES_PASSWORD)" =~ ^[0-9a-f]{48}$ ]] || fail "POSTGRES_PASSWORD is not 48 hex characters"
  assert_not_contains "$(cat "$dir/.env")" "changeme-generate-a-real-password" "the example password is replaced"
  # Every other line is the example's own: only the eight owned lines differ.
  local changed
  changed="$(diff "$INSTALL_ASSETS/env.example" "$dir/.env" | grep -c '^<' || true)"
  assert_eq "$changed" "9" "only the nine owned lines changed"
  assert_eq "$(diff "$INSTALL_ASSETS/env.example" "$dir/.env" | grep -c '^>' || true)" "10" "and ten lines took their place (the reason comment is one)"
  assert_eq "$(env_value "$dir/.env" FORWARDED_ALLOW_IPS)" "*" "the backend publishes no port, so Caddy is trusted as *"
  assert_contains "$(cat "$dir/.env")" "the backend publishes no port" "with the reason beside it"
  assert_eq "$(env_value "$dir/.env" ENVIRONMENT)" "production" "an untouched line"
  grep -q '^COMPOSE_PROFILES=' "$dir/.env" && fail "no sandbox: COMPOSE_PROFILES must stay commented"
  # The files, the folder and the next steps.
  local f
  for f in docker-compose.yml Caddyfile env.example collhive.sh .caddyfile-installed-by-update.sh; do
    assert_file_exists "$dir/$f" "$f installed"
  done
  [[ -x "$dir/collhive.sh" ]] || fail "collhive.sh must be executable"
  assert_file_absent "$dir/update.sh" "install never writes the retired update.sh"
  assert_contains "$OUT" "$SETUP_LINK_URL" "the setup link is printed"
  assert_contains "$OUT" "https://chat.acme.test" "the chat URL"
  assert_contains "$OUT" "https://admin.acme.test" "the Studio URL"
  assert_contains "$OUT" "Identity & SSO" "the SSO next step"
  assert_contains "$OUT" "definition sources" "the definition-sources next step"
  assert_contains "$OUT" "docker compose logs backend" "says where the link comes from"
  # The stack was started the way update starts it.
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "up -d --remove-orphans" "up -d"
  assert_file_contains "$CHOWN_STUB_DIR/calls.log" "chown 10001:10001" "the blob folder's ownership"
  [[ -d "$dir/data/blobs" ]] || fail "data/blobs: the attachment folder was not created"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log")" " pull" "--assets-dir skips the pull"
  assert_no_secret_leaks "$dir"
}

test_install_keys_file_is_written_through_a_private_temp_file() {
  # The keys file is a new 0600 file moved into place (never an existing file reused), and
  # no temp file is left behind. (An existing folder must be empty, so the replace-an-old-file
  # case cannot arise through install itself; the temp-and-mv is what makes it safe anyway.)
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  run_install "${STD_ARGS[@]}"
  assert_eq "$(stat -c %a "$dir/collhive-keys.txt")" "600" "keys file mode"
  local leftovers=("$dir"/.collhive-keys.txt.* "$dir"/collhive-keys.txt.*)
  local n=0 f; for f in "${leftovers[@]}"; do [[ -e "$f" ]] && n=$((n+1)); done
  assert_eq "$n" "0" "no temp file left behind"
}

test_install_keys_file() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  run_install "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "exit code"
  assert_eq "$(stat -c %a "$dir/collhive-keys.txt")" "600" "keys file mode"
  assert_eq "$(stat -c %U "$dir/collhive-keys.txt")" "$(id -un)" "keys file owner"
  assert_eq "$(env_value "$dir/collhive-keys.txt" MESSAGE_ENCRYPTION_KEY)" "$(env_value "$dir/.env" MESSAGE_ENCRYPTION_KEY)" "same message key as .env"
  assert_eq "$(env_value "$dir/collhive-keys.txt" PGCRYPTO_KEY)" "$(env_value "$dir/.env" PGCRYPTO_KEY)" "same pgcrypto key as .env"
  assert_file_contains "$dir/collhive-keys.txt" "MOVE THIS FILE OFF THIS SERVER" "says to move it off the server"
  assert_contains "$OUT" "KEY CUSTODY" "the custody warning is shown"
  assert_contains "$OUT" "can NEVER be changed" "and says why"
}

test_install_sandbox_runner() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  echo 998 > "$MISC_STUB_DIR/docker-gid"
  printf 'sandbox-runner\negress-proxy\n' > "$DOCKER_STUB_DIR/running-services"
  run_install "${STD_ARGS[@]}" --sandbox-runner
  assert_eq "$CODE" "0" "exit code"
  assert_eq "$(env_value "$dir/.env" COMPOSE_PROFILES)" "environments" "COMPOSE_PROFILES"
  assert_eq "$(env_value "$dir/.env" DOCKER_GID)" "998" "DOCKER_GID is the host's docker group"
  assert_eq "$(env_value "$dir/.env" SANDBOX_RUNNER_URL)" "http://sandbox-runner:8100" "the runner's address"
  [[ "$(env_value "$dir/.env" SANDBOX_RUNNER_TOKEN)" =~ ^[0-9a-f]{64}$ ]] || fail "SANDBOX_RUNNER_TOKEN is not generated"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" "--profile environments" "the profile is passed to compose"
  assert_eq "$(diff "$INSTALL_ASSETS/env.example" "$dir/.env" | grep -c '^<' || true)" "13" "nine plus four sandbox lines"
  assert_no_secret_leaks "$dir"
}

test_install_sandbox_runner_without_docker_group_stops() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  run_install "${STD_ARGS[@]}" --sandbox-runner
  [[ "$CODE" -ne 0 ]] || fail "expected a failure with no docker group"
  assert_contains "$OUT" "no docker group" "says why"
  assert_file_absent "$dir" "nothing is created"
}

test_install_dry_run_creates_nothing() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  run_install "${STD_ARGS[@]}" --dry-run
  assert_eq "$CODE" "0" "exit code"
  assert_file_absent "$dir" "no folder"
  assert_contains "$OUT" "[dry-run] write $dir/.env" "previews the .env"
  assert_contains "$OUT" "[dry-run] docker compose -f docker-compose.yml up -d" "previews the start"
  local calls=""
  [[ -f "$DOCKER_STUB_DIR/calls.log" ]] && calls="$(cat "$DOCKER_STUB_DIR/calls.log")"
  assert_not_contains "$calls" " up " "no docker call that changes state: up"
  assert_not_contains "$calls" " pull" "no docker call that changes state: pull"
  assert_file_absent "$CHOWN_STUB_DIR/calls.log" "no chown"
}

test_install_checksum_mismatch_stops_before_env() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  local bad="$WORK/case-$CASE_N/bad-assets"
  cp -r "$INSTALL_ASSETS" "$bad"
  echo "# tampered" >> "$bad/docker-compose.yml"
  run_install "${STD_ARGS[@]/$INSTALL_ASSETS/$bad}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure on a checksum mismatch"
  assert_contains "$OUT" "Checksum mismatch" "says so"
  assert_contains "$OUT" "docker-compose.yml" "names the file"
  assert_file_absent "$dir" "no folder, no .env"
  # A missing entry stops too.
  grep -v ' env.example$' "$INSTALL_ASSETS/SHA256SUMS" > "$bad/SHA256SUMS"
  cp "$INSTALL_ASSETS/docker-compose.yml" "$bad/docker-compose.yml"
  run_install "${STD_ARGS[@]/$INSTALL_ASSETS/$bad}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure on a missing checksum entry"
  assert_contains "$OUT" "has no entry for env.example" "names the missing entry"
  assert_file_absent "$dir" "still nothing created"
}

test_install_setup_link_missing_prints_the_fallback() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  run_install SETUP_LINK_WAIT_SECONDS=1 SETUP_LINK_POLL_INTERVAL_SECONDS=0.1 "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "the install itself still succeeds"
  assert_contains "$OUT" "No setup link found in the backend's log" "says it looked"
  assert_contains "$OUT" "python -m backend.cli bootstrap-admin --email boss@example.com" "prints the command for a new link"
}

test_install_failure_after_start_leaves_the_folder_and_a_rerun_refuses() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  echo degraded > "$DOCKER_STUB_DIR/health-sequence"
  run_install HEALTH_MAX_SECONDS=1 "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure when the backend never gets healthy"
  assert_contains "$OUT" "did not become healthy" "says what failed"
  assert_contains "$OUT" "docker compose -f docker-compose.yml logs --tail=100" "prints the command for the logs"
  assert_contains "$OUT" "Nothing was deleted" "says nothing was deleted"
  assert_file_exists "$dir/.env" "the folder and its .env stay"
  run_install "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "a re-run must refuse"
  assert_contains "$OUT" "already holds .env" "refuses because .env exists"
  assert_contains "$OUT" "delete the folder" "says to delete it for a clean start"
  assert_contains "$OUT" "collhive.sh update" "or to use update"
}

test_install_dns_check_matches_any_address() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  echo 203.0.113.9 > "$CURL_STUB_DIR/public-ip"
  printf 'chat.acme.test 2001:db8::1\nchat.acme.test 203.0.113.9\nadmin.acme.test 203.0.113.9\n' > "$MISC_STUB_DIR/hosts"
  run_install "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "chat.acme.test resolves to this host (203.0.113.9)" "one matching address among several is enough"
  assert_not_contains "$OUT" "WARNING: chat.acme.test resolves" "no mismatch warning"
}

test_install_dns_check() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  echo 203.0.113.9 > "$CURL_STUB_DIR/public-ip"
  printf 'chat.acme.test 203.0.113.9\nadmin.acme.test 198.51.100.7\n' > "$MISC_STUB_DIR/hosts"
  run_install "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "a DNS mismatch is a warning, not a stop"
  assert_contains "$OUT" "chat.acme.test resolves to this host (203.0.113.9)" "the matching domain"
  assert_contains "$OUT" "WARNING: admin.acme.test resolves to 198.51.100.7, not to this host (203.0.113.9) -- certificates will fail until DNS points here" "the mismatch"
  # Not resolving at all, and no public address to compare with.
  new_case; dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  echo 203.0.113.9 > "$CURL_STUB_DIR/public-ip"
  run_install "${STD_ARGS[@]}"
  assert_contains "$OUT" "WARNING: chat.acme.test does not resolve yet" "an unresolvable domain"
  new_case; dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  run_install "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "no public address: still goes on"
  assert_contains "$OUT" "skipping the DNS check" "skips the check with a note"
}

test_install_through_github_release() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; seed_install_logs
  seed_release v9.9.9 "$INSTALL_ASSETS"
  printf 'v9.9.9\n' > "$RELEASE_STUB_DIR/prod-tag"
  run_install --non-interactive --yes --dir "$dir" --domain chat.acme.test --admin-domain admin.acme.test --acme-email ops@example.com --admin-email boss@example.com
  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "Verified 4 files against SHA256SUMS" "the downloads were checked"
  assert_file_contains "$CURL_STUB_DIR/calls.log" "releases/latest" "the latest production release was resolved"
  assert_file_contains "$DOCKER_STUB_DIR/calls.log" " pull" "images are pulled"
  assert_file_exists "$dir/collhive.sh" "collhive.sh copied into the folder"
  # --qa resolves through the prerelease list.
  new_case; dir="$WORK/case-$CASE_N/inst"; seed_install_logs
  seed_release v9.9.9 "$INSTALL_ASSETS"
  printf 'v9.9.9\n' > "$RELEASE_STUB_DIR/qa-tag"
  run_install --non-interactive --yes --qa --dir "$dir" --domain chat.acme.test --admin-domain admin.acme.test --acme-email ops@example.com --admin-email boss@example.com
  assert_eq "$CODE" "0" "--qa exit code"
  assert_file_contains "$CURL_STUB_DIR/calls.log" "per_page" "--qa uses the release list"
}

test_install_interactive_wizard() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; seed_install_logs
  # dir, chat domain, studio domain (same first: refused, then a different one), the
  # certificate email, the admin email, no sandbox runner, continue, key custody, save keys.
  run_tty "$dir\nchat.acme.test\nchat.acme.test\nadmin.acme.test\nops@example.com\nboss@example.com\nn\ny\nyes\ny\n" \
    bash "$COLLHIVE_SH" install --assets-dir "$INSTALL_ASSETS" --version 9.9.9
  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "Studio domain must differ from the chat domain" "re-asks a repeated domain"
  assert_contains "$OUT" "About to install CollHive 9.9.9" "shows the summary"
  assert_contains "$OUT" "KEY CUSTODY" "shows the custody warning"
  assert_eq "$(env_value "$dir/.env" ADMIN_DOMAIN)" "admin.acme.test" "the answers reach .env"
  assert_file_exists "$dir/collhive-keys.txt" "the keys file was accepted"
  assert_contains "$OUT" "$SETUP_LINK_URL" "the setup link is printed"
  assert_no_secret_leaks "$dir"
}

test_install_interactive_declined_custody_changes_nothing() {
  new_case; local dir="$WORK/case-$CASE_N/inst"
  run_tty "$dir\nchat.acme.test\nadmin.acme.test\nops@example.com\nboss@example.com\nn\ny\nno\n" \
    bash "$COLLHIVE_SH" install --assets-dir "$INSTALL_ASSETS" --version 9.9.9
  assert_eq "$CODE" "0" "a refused custody step is a decline, like a declined confirm"
  assert_contains "$OUT" "Key custody was not accepted" "says so"
  assert_file_absent "$dir" "nothing is created"
}

test_install_interactive_declined_continue_changes_nothing() {
  new_case; local dir="$WORK/case-$CASE_N/inst"
  run_tty "$dir\nchat.acme.test\nadmin.acme.test\nops@example.com\nboss@example.com\nn\nn\n" \
    bash "$COLLHIVE_SH" install --assets-dir "$INSTALL_ASSETS" --version 9.9.9
  assert_eq "$CODE" "0" "declining is not an error"
  assert_contains "$OUT" "Cancelled" "says so"
  assert_file_absent "$dir" "nothing is created"
}

test_help_and_version() {
  new_case
  OUT="$(bash "$COLLHIVE_SH" --help 2>&1)"; assert_eq "$?" "0" "--help exit"
  assert_contains "$OUT" "collhive.sh install" "--help covers install"
  assert_contains "$OUT" "collhive.sh update" "--help covers update"
  local help_out="$OUT"
  OUT="$(bash "$COLLHIVE_SH" help 2>&1)"; assert_eq "$OUT" "$help_out" "help == --help"
  OUT="$(bash "$COLLHIVE_SH" --version 2>&1)"; assert_eq "$OUT" "collhive.sh unreleased" "an unstamped checkout"
  sed 's/^COLLHIVE_SH_VERSION=.*/COLLHIVE_SH_VERSION="1.4.0"/' "$COLLHIVE_SH" > "$WORK/stamped.sh"
  OUT="$(bash "$WORK/stamped.sh" --version 2>&1)"; assert_eq "$OUT" "collhive.sh 1.4.0" "the stamped version"
  OUT="$(bash "$COLLHIVE_SH" bogus 2>&1)"; CODE=$?
  [[ "$CODE" -ne 0 ]] || fail "an unknown command must fail"
}

# --- update: checksums -------------------------------------------------------------------

test_update_checksum_mismatch_stops() {
  ENTRY_CMD=(./collhive.sh update --verbose)
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"; cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  local bad="$WORK/case-$CASE_N/bad"; cp -r "$FIXTURES/assets-v2" "$bad"
  echo "# tampered" >> "$bad/docker-compose.yml"
  run_update "$dir" 2.0.0 --assets-dir "$bad" --no-backup
  [[ "$CODE" -ne 0 ]] || fail "expected a failure on a checksum mismatch"
  assert_contains "$OUT" "Checksum mismatch" "says so"
  assert_contains "$(cat "$dir/docker-compose.yml")" "collhive-backend:1.0.0" "the compose file is untouched"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" " up " "nothing was started"
}

test_update_release_without_sha256sums_warns_and_goes_on() {
  # Only a release that predates collhive.sh (so it cannot have a checksum list either) may
  # be used unverified, and only by an update, with a warning.
  ENTRY_CMD=(./collhive.sh update --verbose)
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"; cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  echo ok > "$DOCKER_STUB_DIR/health-sequence"
  local old="$WORK/case-$CASE_N/old"; cp -r "$FIXTURES/assets-v2" "$old"; rm "$old/SHA256SUMS" "$old/collhive.sh"
  run_update "$dir" 2.0.0 --assets-dir "$old" --no-backup
  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "WARNING: this release publishes no SHA256SUMS" "warns"
  assert_contains "$OUT" "CollHive 2.0.0 is running." "and goes on"
  # The same through the GitHub path.
  new_case; dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"; cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  echo ok > "$DOCKER_STUB_DIR/health-sequence"
  seed_release v2.0.0 "$FIXTURES/assets-v2"; rm "$RELEASE_STUB_DIR/releases/v2.0.0/SHA256SUMS" "$RELEASE_STUB_DIR/releases/v2.0.0/collhive.sh"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  run_update "$dir" --no-backup
  assert_eq "$CODE" "0" "exit code (GitHub path)"
  assert_contains "$OUT" "WARNING: this release publishes no SHA256SUMS" "warns (GitHub path)"
}

test_update_release_with_collhive_sh_but_no_sha256sums_stops() {
  ENTRY_CMD=(./collhive.sh update --verbose)
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"; cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  local bad="$WORK/case-$CASE_N/bad"; cp -r "$FIXTURES/assets-v2" "$bad"; rm "$bad/SHA256SUMS"
  run_update "$dir" 2.0.0 --assets-dir "$bad" --no-backup
  [[ "$CODE" -ne 0 ]] || fail "expected a stop: a release with collhive.sh always has SHA256SUMS"
  assert_contains "$OUT" "publishes no SHA256SUMS -- refusing" "says why"
  assert_contains "$(cat "$dir/docker-compose.yml")" "collhive-backend:1.0.0" "the compose file is untouched"
  # The GitHub path.
  new_case; dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"; cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  seed_release v2.0.0 "$FIXTURES/assets-v2"; rm "$RELEASE_STUB_DIR/releases/v2.0.0/SHA256SUMS"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  run_update "$dir" --no-backup
  [[ "$CODE" -ne 0 ]] || fail "expected a stop (GitHub path)"
  assert_contains "$OUT" "refusing" "says why (GitHub path)"
}

test_install_requires_sha256sums() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  local noSums="$WORK/case-$CASE_N/nosums"; cp -r "$INSTALL_ASSETS" "$noSums"; rm "$noSums/SHA256SUMS"
  run_install "${STD_ARGS[@]}" --assets-dir "$noSums"
  [[ "$CODE" -ne 0 ]] || fail "install must stop without SHA256SUMS"
  assert_contains "$OUT" "publishes no SHA256SUMS -- refusing" "says why"
  assert_file_absent "$dir" "nothing is created"
  # Even a release that predates collhive.sh does not get an install without a checksum list.
  new_case; dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  local older="$WORK/case-$CASE_N/older"; cp -r "$INSTALL_ASSETS" "$older"; rm "$older/SHA256SUMS" "$older/collhive.sh"
  run_install "${STD_ARGS[@]}" --assets-dir "$older"
  [[ "$CODE" -ne 0 ]] || fail "install must stop for an old release too"
  assert_contains "$OUT" "SHA256SUMS" "names the missing list"
  assert_file_absent "$dir" "nothing is created (old release)"
}

test_update_checksum_mismatch_stops_on_the_github_path() {
  ENTRY_CMD=(./collhive.sh update --verbose)
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"; cp "$dir/Caddyfile" "$dir/.caddyfile-installed-by-update.sh"
  seed_release v2.0.0 "$FIXTURES/assets-v2"
  echo "# tampered" >> "$RELEASE_STUB_DIR/releases/v2.0.0/Caddyfile"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  run_update "$dir" --no-backup
  [[ "$CODE" -ne 0 ]] || fail "expected a failure on a checksum mismatch"
  assert_contains "$OUT" "Checksum mismatch" "says so"
  assert_contains "$OUT" "Caddyfile" "names the file"
}

# --- update: interactive mode ------------------------------------------------------------

# Seeds a deployment on 1.0.0 whose target 3.0.0 adds three settings (assets-v3), with the
# release notes of 3.0.0 on the GitHub stub.
seed_interactive_update() {
  new_case; IDIR="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$IDIR" "1.0.0"; cp "$IDIR/Caddyfile" "$IDIR/.caddyfile-installed-by-update.sh"
  chmod 600 "$IDIR/.env"
  echo ok > "$DOCKER_STUB_DIR/health-sequence"
  seed_release v3.0.0 "$FIXTURES/assets-v3"
  printf 'v3.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  printf 'v3.0.0\n' > "$RELEASE_STUB_DIR/qa-tag"
  { echo "## v3.0.0 - what is new"; for i in $(seq 1 45); do echo "note line $i"; done; } > "$RELEASE_STUB_DIR/notes/v3.0.0"
}

test_update_interactive_offers_each_new_setting() {
  seed_interactive_update
  # Confirm; NEW_FEATURE_LIMIT: Enter (keeps 25); NEW_FEATURE_NAME: a value; NEW_SERVICE_TOKEN: a
  # secret, typed only once its own prompt is on screen. The terminal's echo is ON, so the
  # secret is absent from the output only because the script read it with `read -s`.
  TTY_LATE_AFTER="NEW_SERVICE_TOKEN [Enter keeps the default]:" TTY_LATE="s3cr3t-value-123\n" \
    run_tty "y\n\nWidget Board\n" bash -c "cd '$IDIR' && ./collhive.sh update --no-backup"
  assert_eq "$CODE" "0" "exit code"
  assert_header "$OUT" 1.0.0 3.0.0 "shows the running and the target version once"
  assert_eq "$(grep -c 'CollHive update:' <<<"$OUT")" "1" "the versions are shown once"
  assert_contains "$OUT" "note line 1" "shows the notes' one-line summary"
  assert_not_contains "$OUT" "note line 2" "but not the notes"
  assert_contains "$OUT" "Release notes: https://github.com/collhive/collhive/releases/tag/v3.0.0" "and a link to them"
  assert_contains "$OUT" "Update to 3.0.0?" "asks to confirm"
  assert_contains "$OUT" "How many widgets one user may keep." "shows the comment block"
  assert_contains "$OUT" "Counted per workspace." "all of it"
  assert_contains "$OUT" "Default: 25" "and the default"
  assert_eq "$(env_value "$IDIR/.env" NEW_FEATURE_LIMIT)" "25" "Enter keeps the default (written explicitly)"
  assert_eq "$(env_value "$IDIR/.env" NEW_FEATURE_NAME)" "Widget Board" "a typed value is appended"
  assert_eq "$(env_value "$IDIR/.env" NEW_SERVICE_TOKEN)" "s3cr3t-value-123" "a secret is appended too"
  assert_not_contains "$OUT" "s3cr3t-value-123" "but never shown back"
  assert_eq "$(stat -c %a "$IDIR/.env")" "600" ".env keeps mode 0600"
  assert_eq "$(env_value "$IDIR/.env" PGCRYPTO_KEY)" "already-set-in-env" "existing lines are untouched"
  assert_contains "$OUT" "CollHive 3.0.0 is running." "then the normal update runs"
  assert_not_contains "$OUT" "New variable in this release's env.example" "no second warning for keys just offered"
}

test_update_interactive_unset_default_adds_nothing() {
  seed_interactive_update
  run_tty "y\n\n\n\n" bash -c "cd '$IDIR' && ./collhive.sh update --no-backup"
  assert_eq "$CODE" "0" "exit code"
  assert_eq "$(env_value "$IDIR/.env" NEW_FEATURE_LIMIT)" "25" "a non-empty default is written"
  assert_not_contains "$(cat "$IDIR/.env")" "NEW_FEATURE_NAME" "an unset default adds nothing"
  assert_not_contains "$(cat "$IDIR/.env")" "NEW_SERVICE_TOKEN" "an unset secret adds nothing"
}

test_update_interactive_skips_handled_keys_and_placeholders_and_quotes_dollars() {
  new_case; IDIR="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$IDIR" "1.0.0"; cp "$IDIR/Caddyfile" "$IDIR/.caddyfile-installed-by-update.sh"
  chmod 600 "$IDIR/.env"; sed -i '/^POSTGRES_PASSWORD=/d' "$IDIR/.env"
  echo ok > "$DOCKER_STUB_DIR/health-sequence"
  seed_release v4.0.0 "$FIXTURES/assets-v4"
  printf 'v4.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "## v4.0.0" > "$RELEASE_STUB_DIR/notes/v4.0.0"
  # Confirm; NEW_CONTACT: Enter; NEW_PRICE: Enter.
  run_tty "y\n\n\n" bash -c "cd '$IDIR' && ./collhive.sh update --no-backup"
  assert_eq "$CODE" "0" "exit code"
  assert_not_contains "$OUT" "New setting in this release: POSTGRES_PASSWORD" "a key the install handles is never offered"
  assert_not_contains "$(cat "$IDIR/.env")" "POSTGRES_PASSWORD" "and not added"
  assert_contains "$OUT" "New setting in this release: NEW_CONTACT" "a placeholder key is still shown"
  assert_contains "$OUT" "a placeholder: Enter adds nothing" "and said to be a placeholder"
  assert_not_contains "$(cat "$IDIR/.env")" "NEW_CONTACT" "Enter on a placeholder adds nothing"
  assert_contains "$(cat "$IDIR/.env")" "NEW_PRICE='\$5'" "a value with a dollar sign is single-quoted"
}

test_update_interactive_keeps_a_symlinked_env() {
  seed_interactive_update
  mv "$IDIR/.env" "$IDIR/real.env"; ln -s real.env "$IDIR/.env"
  run_tty "y\n\n\n\n" bash -c "cd '$IDIR' && ./collhive.sh update --no-backup"
  assert_eq "$CODE" "0" "exit code"
  [[ -L "$IDIR/.env" ]] || fail ".env must still be a symlink"
  assert_eq "$(env_value "$IDIR/real.env" NEW_FEATURE_LIMIT)" "25" "the value went through the link"
}

test_update_interactive_declined_changes_nothing() {
  seed_interactive_update
  run_tty "n\n" bash -c "cd '$IDIR' && ./collhive.sh update"
  assert_eq "$CODE" "0" "declining is not an error"
  assert_contains "$OUT" "Cancelled -- nothing was changed" "says so"
  assert_contains "$(cat "$IDIR/docker-compose.yml")" "collhive-backend:1.0.0" "the compose file is untouched"
  assert_not_contains "$(cat "$IDIR/.env")" "NEW_FEATURE_LIMIT" ".env is untouched"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log" 2>/dev/null || true)" " up " "nothing was started"
}

test_update_interactive_for_qa_and_a_version() {
  seed_interactive_update
  run_tty "n\n" bash -c "cd '$IDIR' && ./collhive.sh update --qa"
  assert_contains "$OUT" "Update to 3.0.0?" "--qa is interactive"
  run_tty "n\n" bash -c "cd '$IDIR' && ./collhive.sh update 3.0.0"
  assert_contains "$OUT" "Update to 3.0.0?" "a version is interactive"
  run_tty "n\n" bash -c "cd '$IDIR' && ./collhive.sh update --no-backup --force"
  assert_contains "$OUT" "Update to 3.0.0?" "other flags do not change whether it asks"
}

test_update_not_interactive_with_yes_dry_run_or_no_terminal() {
  seed_interactive_update
  # What a terminal adds to the same run: the in-place "..." line of each step, and its clear-line escape.
  local norm='s/\x1b\[K  (…|\.\.\.) [^\x1b]*\([0-9]+ s\)//g; s/\x1b\[K//g; s/update-[0-9]{8}-[0-9]{6}(-[0-9]+)?\.log/update-<stamp>.log/'
  # The baseline: no terminal at all.
  OUT="$(cd "$IDIR" && ./collhive.sh update --no-backup 2>&1 </dev/null)"; CODE=$?
  assert_eq "$CODE" "0" "no terminal: exit code"
  assert_not_contains "$OUT" "Update to" "no terminal: no question"
  assert_contains "$OUT" "New settings in this release that .env does not have (their defaults apply): NEW_FEATURE_LIMIT, NEW_FEATURE_NAME, NEW_SERVICE_TOKEN" "no terminal: the warning, on one line"
  assert_file_contains "$(latest_log "$IDIR")" "New variable in this release's env.example, not present in .env: NEW_FEATURE_LIMIT" "no terminal: each key is in the log"
  assert_not_contains "$(cat "$IDIR/.env")" "NEW_FEATURE_LIMIT" "no terminal: .env untouched"
  local baseline; baseline="$(printf '%s' "$OUT" | sed -E "$norm")"
  # --yes on a real terminal: nothing asked.
  seed_interactive_update
  run_tty "" bash -c "cd '$IDIR' && ./collhive.sh update --no-backup --yes"
  assert_eq "$CODE" "0" "--yes: exit code"
  assert_not_contains "$OUT" "Update to" "--yes: no question"
  assert_not_contains "$(cat "$IDIR/.env")" "NEW_FEATURE_LIMIT" "--yes: adds no new settings"
  local yes_out; yes_out="$(printf '%s' "$OUT" | sed -E "$norm")"
  assert_eq "$yes_out" "$baseline" "--yes: the same output as a run without a terminal"
  # --dry-run on a real terminal.
  seed_interactive_update
  run_tty "" bash -c "cd '$IDIR' && ./collhive.sh update --dry-run"
  assert_eq "$CODE" "0" "--dry-run: exit code"
  assert_not_contains "$OUT" "Update to" "--dry-run: no question"
  # A cron-like run: stdin from /dev/null never waits for input.
  seed_interactive_update
  OUT="$(cd "$IDIR" && timeout 60 ./collhive.sh update --no-backup 2>&1 </dev/null)"; CODE=$?
  assert_eq "$CODE" "0" "cron-like: exit code (it never waited)"
  # stdin a terminal but stdout a pipe: still not interactive.
  seed_interactive_update
  OUT="$(cd "$IDIR" && printf '' | PROMPT_TTY=/dev/tty timeout 60 script -qec "./collhive.sh update --no-backup | cat" /dev/null 2>&1)"; CODE=$?
  assert_not_contains "$OUT" "Update to" "stdout not a terminal: no question"
}

# =============================================================================================
# The quiet, step-by-step output: what the terminal shows by default, --verbose, the log file,
# and how a failure before and after the stack changed reads. Every case here runs without
# --verbose (the cases above pass it, to read the details), once, through ./collhive.sh.
# =============================================================================================

# run_update without --verbose.
run_plain() {
  local save=("${ENTRY_CMD[@]}")
  ENTRY_CMD=(./collhive.sh update)
  run_update "$@"
  ENTRY_CMD=("${save[@]}")
}

# The newest log file of a deployment folder.
latest_log() {  # $1 = the folder; the names carry a timestamp, so the last one is the newest
  local f last=""
  for f in "$1"/logs/*.log; do
    if [[ -e "$f" ]]; then last="$f"; fi
  done
  printf '%s' "$last"
}

# What a run printed, plus -- in the quiet pass, where the default mode keeps that detail in the
# log file and not on the terminal -- the log file. For assertions on detail, not on the steps.
with_log() {  # $1 = the folder
  printf '%s\n' "$OUT"
  if [[ -n "${QUIET_PASS:-}" ]]; then
    local log; log="$(latest_log "$1")"
    if [[ -n "$log" ]]; then cat "$log"; fi
  fi
}

# A 1.0.0 deployment with a 2.0.0 release to update to, healthy once started.
seed_plain_update() {  # $1 = the folder
  seed_deploy_dir "$1" "1.0.0"
  seed_release "v2.0.0" "$FIXTURES/assets-v2"
  printf 'v2.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  echo "ok" > "$DOCKER_STUB_DIR/health-sequence"
}

# The line number of the first line of $1 containing $2 (empty when none).
line_of() {
  grep -nF -- "$2" <<<"$1" | head -n1 | cut -d: -f1
}

test_default_output_of_a_successful_update_is_short() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  run_plain "$dir"
  assert_eq "$CODE" "0" "exit code"
  assert_header "$OUT" 1.0.0 2.0.0 "the versions, once"
  assert_contains "$OUT" "Release notes: https://github.com/collhive/collhive/releases/tag/v2.0.0" "a link to the notes"
  assert_contains "$OUT" "Downloaded and verified the release files" "the download step"
  assert_contains "$OUT" "Backed up the database (backups/pre-update-" "the backup step"
  assert_contains "$OUT" "collhive.dump)" "names the dump"
  assert_contains "$OUT" "Pulled the new images" "the pull step"
  assert_contains "$OUT" "Started the new version" "the start step"
  assert_contains "$OUT" "Backend healthy" "the health step"
  assert_contains "$OUT" "CollHive 2.0.0 is running." "the final line"
  # What the old output printed and this one hides.
  local hidden
  for hidden in "Current:" "Target:" "[collhive]" "backend health:" "caddy state:" "NAME  IMAGE" "[+] Pulling" "[+] Running" "Container collhive-backend-1" "Verified 4 files" "REMINDER" "NOTE: BLOB_DATA_PATH" "replaced with" "Caddy reloaded" "docker compose" "fake backend log line"; do
    assert_not_contains "$OUT" "$hidden" "the default output hides [$hidden]"
  done
  [[ "$(wc -l <<<"$OUT")" -le 16 ]] || fail "the default output should be about a dozen lines, got $(wc -l <<<"$OUT"): $OUT"
  # The last line names the log, which holds the detail.
  local log; log="$(latest_log "$dir")"
  assert_eq "$(tail -n1 <<<"$OUT")" "Log: ./logs/$(basename "$log")" "the last line names the log file"
  assert_file_exists "$log" "the log file"
  assert_eq "$(stat -c %a "$log")" "600" "the log file is private"
  assert_file_contains "$log" "backend health: ok" "the log has the health polls"
  assert_file_contains "$log" "Verified 4 files against SHA256SUMS" "the log has the checksum line"
  assert_file_contains "$log" "\$ docker compose -f docker-compose.yml pull" "the log has the commands run"
  assert_file_contains "$log" "[+] Pulling 3/3" "the log has Compose's own output"
  assert_file_contains "$log" "REMINDER: this dump is only restorable" "the log has the backup reminder"
  assert_file_contains "$log" "CollHive 2.0.0 is running." "the log has what the terminal showed"
  # No in-place updating without a terminal.
  [[ "$OUT" != *$'\r'* && "$OUT" != *$'\033'* ]] || fail "output without a terminal must not hold carriage returns or escape codes"
}

test_backup_reminders_are_shown_once() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  run_plain "$dir"
  assert_contains "$OUT" "same PGCRYPTO_KEY and MESSAGE_ENCRYPTION_KEY" "the first update shows the reminder"
  assert_contains "$OUT" "attachments folder (data/blobs) is not in it" "and the attachments one"
  cp "$COLLHIVE_SH" "$dir/collhive.sh"   # the first update replaced it with the release's (fixture) copy
  seed_release "v3.0.0" "$FIXTURES/assets-v3"
  printf 'v3.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  run_plain "$dir"
  assert_eq "$CODE" "0" "the second update"
  assert_contains "$OUT" "CollHive 3.0.0 is running." "it ran"
  assert_not_contains "$OUT" "PGCRYPTO_KEY" "the reminder is not repeated"
}

test_verbose_prints_everything_and_the_log_matches() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  ENTRY_CMD=(./collhive.sh update --verbose); run_update "$dir"
  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "backend health: ok" "--verbose shows the health polls"
  assert_contains "$OUT" "Verified 4 files against SHA256SUMS" "and the checksum line"
  assert_contains "$OUT" "[+] Pulling 3/3" "and Compose's output"
  assert_contains "$OUT" "REMINDER: this dump" "and the reminders"
  assert_contains "$OUT" "CollHive 2.0.0 is running." "and the steps"
  local log; log="$(latest_log "$dir")"
  assert_eq "$(tail -n1 <<<"$OUT")" "Log: ./logs/$(basename "$log")" "the last line still names the log"
  assert_file_contains "$log" "[+] Pulling 3/3" "the log holds the same detail"
  assert_file_contains "$log" "CollHive 2.0.0 is running." "and the steps"
  assert_eq "$(stat -c %a "$log")" "600" "private"
}

test_dry_run_shows_the_commands_and_writes_no_log() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  ENTRY_CMD=(./collhive.sh update); run_update "$dir" --dry-run
  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "[dry-run] docker compose -f docker-compose.yml pull" "the commands are shown"
  assert_contains "$OUT" "[dry-run] docker compose -f docker-compose.yml up -d --remove-orphans" "all of them"
  assert_contains "$OUT" "chown 10001:10001" "the attachments folder step too"
  assert_not_contains "$OUT" "Log:" "no log file is named"
  assert_file_absent "$dir/logs" "no log folder is made"
}

test_nothing_to_do_and_declined_leave_no_log() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "1.0.0"
  run_plain "$dir" 1.0.0
  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "Already on 1.0.0 -- nothing to do" "says so"
  assert_not_contains "$OUT" "Log:" "no log is named"
  assert_eq "$(find "$dir/logs" -type f 2>/dev/null | wc -l | tr -d ' ')" "0" "no log is kept"
}

test_ascii_terminals_get_ascii_marks() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  run_plain "$dir" LC_ALL=C
  assert_contains "$OUT" "CollHive update: 1.0.0 -> 2.0.0" "an ASCII arrow"
  assert_contains "$OUT" "  [ok] Pulled the new images" "an ASCII mark"
  new_case; dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  run_plain "$dir" LC_ALL=en_US.UTF-8
  assert_contains "$OUT" "CollHive update: 1.0.0 → 2.0.0" "a Unicode arrow"
  assert_contains "$OUT" "  ✓ Pulled the new images" "a Unicode mark"
}

test_a_slow_step_prints_plain_progress_lines_without_a_terminal() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  printf '3\n' > "$DOCKER_STUB_DIR/pull-sleep"
  run_plain "$dir" PROGRESS_INTERVAL_SECONDS=1 LC_ALL=C
  assert_eq "$CODE" "0" "exit code"
  local n; n="$(grep -c '^  \.\.\. Pulling the new images ([0-9]* s)$' <<<"$OUT")"
  [[ "$n" -ge 1 ]] || fail "expected at least one plain progress line for the pull, got $n"
  # The seconds depend on the machine's speed, so only the shape of the line is checked.
  grep -qE '^  \[ok\] Pulled the new images \([0-9]+ s\)$' <<<"$OUT" || fail "the finished line has the time: $OUT"
  # With an interval of 1 s, no more than one progress line per elapsed second: at most N lines
  # for a step that took N s, however slow the machine is.
  local took; took="$(sed -nE 's/^  \[ok\] Pulled the new images \(([0-9]+) s\)$/\1/p' <<<"$OUT")"
  [[ -n "$took" && "$n" -le "$took" ]] || fail "expected at most $took progress lines (one per second), got $n: $OUT"
  [[ "$OUT" != *$'\r'* && "$OUT" != *$'\033'* ]] || fail "no in-place updates without a terminal"
}

test_a_terminal_updates_one_line_in_place() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  printf '2\n' > "$DOCKER_STUB_DIR/pull-sleep"
  # TERM is set here: the pty tool (script) sets TERM=dumb when it is unset, as on a CI runner.
  run_tty "y\n\n" bash -c "cd '$dir' && TERM=xterm LC_ALL=C ./collhive.sh update"
  assert_eq "$CODE" "0" "exit code"
  # timing-ok: painted at once by the step's start, so 0 s unless a second boundary falls between two reads (practically never)
  assert_contains "$OUT" $'\033[K  ... Pulling the new images (0 s)' "the line is painted in place"
  assert_contains "$OUT" $'\033[K  [ok] Pulled the new images (' "then replaced by the finished line"
  assert_contains "$OUT" "CollHive 2.0.0 is running." "it finished"
  assert_contains "$OUT" "Log: ./logs/update-" "and names the log"
}

test_a_dumb_or_unknown_terminal_gets_plain_lines() {
  local t
  for t in "TERM=dumb" "unset TERM;"; do
    new_case; local dir="$CASE_DEPLOY_DIR"
    seed_plain_update "$dir"
    printf '2\n' > "$DOCKER_STUB_DIR/pull-sleep"
    run_tty "y\n\n" bash -c "cd '$dir' && $t LC_ALL=C ./collhive.sh update"
    assert_eq "$CODE" "0" "exit code ($t)"
    assert_not_contains "$OUT" $'\033[K' "no in-place painting ($t)"
    assert_contains "$OUT" "  [ok] Pulled the new images (" "the finished line is plain ($t)"
  done
}

test_unhealthy_service_is_named_and_healthy_ones_are_not() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  printf 'postgres|running|healthy\nbackend|running|healthy\nweb|restarting|\n' > "$DOCKER_STUB_DIR/services-status"
  run_plain "$dir"
  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "! Service web is restarting." "the one that is not running is named"
  assert_not_contains "$OUT" "Service backend" "a healthy one is not"
  assert_not_contains "$OUT" "Service postgres" "nor this one"
}

# --- the ownership of the attachments folder, before anything changes ---------------------------

test_ownership_is_fixed_before_the_release_is_downloaded_and_the_images_pulled() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  run_plain "$dir"
  assert_eq "$CODE" "0" "exit code"
  local order chown_line download_line pull_line up_line
  order="$(cat "$ORDER_LOG")"
  chown_line="$(line_of "$order" "chown 10001:10001")"
  download_line="$(line_of "$order" "github.com/download/")"
  pull_line="$(line_of "$order" "pull")"
  up_line="$(line_of "$order" "up -d --remove-orphans")"
  [[ -n "$chown_line" && -n "$download_line" && -n "$pull_line" && -n "$up_line" ]] || { fail "missing a step in: $order"; return; }
  [[ "$chown_line" -lt "$download_line" ]] || fail "the owner must be set before the files are downloaded"
  [[ "$chown_line" -lt "$pull_line" ]] || fail "the owner must be set before the images are pulled"
  assert_contains "$OUT" "Set the owner of the attachments folder (./data/blobs) to 10001:10001" "says so"
}

test_ownership_failure_without_a_terminal_prints_only_the_command() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  : > "$CHOWN_STUB_DIR/chown-fail"; : > "$CHOWN_STUB_DIR/sudo-fail"
  local compose_before; compose_before="$(cat "$dir/docker-compose.yml")"
  run_plain "$dir"
  assert_eq "$CODE" "1" "exit code"
  assert_contains "$OUT" "sudo chown -R 10001:10001 $dir/data/blobs" "the exact command"
  assert_not_contains "$OUT" "UPDATE FAILED" "no rollback block"
  assert_not_contains "$OUT" "To roll back" "no rollback block"
  assert_not_contains "$OUT" "fake backend log line" "no container log"
  assert_not_contains "$OUT" "Log:" "no log file is named"
  assert_not_contains "$OUT" "chmod 1777" "never a world-writable fallback"
  assert_eq "$(find "$dir/logs" -type f 2>/dev/null | wc -l | tr -d ' ')" "0" "no log is kept"
  # Nothing changed: no download, no backup, no pull, no up, no swapped files.
  assert_not_contains "$(cat "$ORDER_LOG")" "github.com/download/" "nothing was downloaded"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log")" " pull" "nothing was pulled"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log")" "up -d" "nothing was started"
  assert_eq "$(cat "$dir/docker-compose.yml")" "$compose_before" "the compose file is untouched"
  assert_no_glob_match "$dir/docker-compose.yml.bak.*" "no backup copy was made"
  assert_file_absent "$dir/backups" "no database backup was taken"
}

test_ownership_asks_before_an_interactive_sudo_and_runs_it_on_yes() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  : > "$CHOWN_STUB_DIR/chown-fail"; : > "$CHOWN_STUB_DIR/sudo-n-fail"
  # Confirm the update, say yes to sudo, then Enter for the one new setting.
  run_tty "y\ny\n\n" bash -c "cd '$dir' && ./collhive.sh update --no-backup"
  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "The attachments folder must be owned by the backend's user (10001:10001). Run \`sudo chown -R 10001:10001 $dir/data/blobs\` now? [y/N]" "the question names the command"
  assert_contains "$(cat "$CHOWN_STUB_DIR/calls.log")" "sudo chown -R 10001:10001" "an interactive sudo ran"
  assert_contains "$OUT" "using sudo (you approved it)" "and the line says what happened"
  assert_not_contains "$OUT" "passwordless" "it was not passwordless"
  assert_contains "$OUT" "CollHive 2.0.0 is running." "the update went on"
}

test_a_checksum_failure_after_an_interactive_sudo_chown_keeps_the_log() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  : > "$CHOWN_STUB_DIR/chown-fail"; : > "$CHOWN_STUB_DIR/sudo-n-fail"
  echo "# tampered" >> "$RELEASE_STUB_DIR/releases/v2.0.0/docker-compose.yml"
  # Confirm the update, say yes to sudo; the release then fails its checksum.
  run_tty "y\ny\n" bash -c "cd '$dir' && ./collhive.sh update --no-backup"
  assert_eq "$CODE" "1" "exit code"
  assert_contains "$(cat "$CHOWN_STUB_DIR/calls.log")" "sudo chown -R 10001:10001" "the interactive sudo ran"
  assert_contains "$OUT" "Checksum mismatch" "the reason"
  assert_contains "$OUT" "Log: ./logs/" "the log is named: the owner was changed"
  assert_file_exists "$(latest_log "$dir")" "and kept"
}

test_ownership_no_to_sudo_prints_the_command_and_stops() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  : > "$CHOWN_STUB_DIR/chown-fail"; : > "$CHOWN_STUB_DIR/sudo-n-fail"
  run_tty "y\nn\n" bash -c "cd '$dir' && ./collhive.sh update --no-backup"
  assert_eq "$CODE" "1" "exit code"
  assert_contains "$OUT" "  sudo chown -R 10001:10001 $dir/data/blobs" "the command, to run by hand"
  assert_not_contains "$(cat "$CHOWN_STUB_DIR/calls.log")" "sudo chown -R" "sudo was not run"
  assert_not_contains "$OUT" "UPDATE FAILED" "no rollback block"
  assert_not_contains "$OUT" "Log:" "no log"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log")" " pull" "nothing was pulled"
}

test_ownership_with_yes_never_asks() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  : > "$CHOWN_STUB_DIR/chown-fail"; : > "$CHOWN_STUB_DIR/sudo-n-fail"
  run_tty "" bash -c "cd '$dir' && ./collhive.sh update --yes --no-backup"
  assert_eq "$CODE" "1" "exit code"
  assert_not_contains "$OUT" "now? [y/N]" "--yes asks nothing"
  assert_contains "$OUT" "sudo chown -R 10001:10001" "it prints the command"
}

test_cached_or_passwordless_sudo_is_not_called_passwordless() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  : > "$CHOWN_STUB_DIR/chown-fail"
  run_plain "$dir"
  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "to 10001:10001, using sudo (it needed no password)" "says what happened"
  assert_not_contains "$OUT" "passwordless" "a cached sudo login is not claimed to be passwordless sudo"
}

# --- a failure after the stack changed -----------------------------------------------------------

# A backend log of $1 INFO access lines and $2 numbered warnings and errors, as `docker compose logs` shows it.
seed_backend_log() {
  local access="$1" problems="$2" i
  : > "$DOCKER_STUB_DIR/logs-content"
  for ((i = 1; i <= access; i++)); do
    printf 'backend-1  | {"ts":"2026-12-30T10:00:%02d","level":"INFO","logger":"uvicorn.access","msg":"GET /api/tenant/config 200"}\n' "$((i % 60))" >> "$DOCKER_STUB_DIR/logs-content"
  done
  for ((i = 1; i <= problems; i++)); do
    if ((i % 2)); then lvl=WARNING; else lvl=ERROR; fi
    printf 'backend-1  | {"ts":"2026-12-30T11:00:%02d","level":"%s","logger":"backend.app","msg":"problem number %d"}\n' "$((i % 60))" "$lvl" "$i" >> "$DOCKER_STUB_DIR/logs-content"
    printf 'backend-1  | {"ts":"2026-12-30T11:00:%02d","level":"INFO","logger":"uvicorn.access","msg":"GET /api/tenant/config 200"}\n' "$((i % 60))" >> "$DOCKER_STUB_DIR/logs-content"
  done
}

test_failure_after_the_change_shows_the_reason_warnings_rollback_and_log() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  printf 'unreachable\n' > "$DOCKER_STUB_DIR/health-sequence"
  seed_backend_log 300 25
  run_plain "$dir" HEALTH_MAX_SECONDS=1
  assert_eq "$CODE" "1" "exit code"
  local reason_line problem_line rollback_line log_line
  reason_line="$(line_of "$OUT" "ERROR: The backend did not become healthy after the update.")"
  problem_line="$(line_of "$OUT" "problem number 25")"
  rollback_line="$(line_of "$OUT" "UPDATE FAILED. To roll back:")"
  log_line="$(line_of "$OUT" "Log: ./logs/update-")"
  [[ -n "$reason_line" && -n "$problem_line" && -n "$rollback_line" && -n "$log_line" ]] || { fail "missing a part of the failure report: $OUT"; return; }
  [[ "$reason_line" -lt "$problem_line" && "$problem_line" -lt "$rollback_line" && "$rollback_line" -lt "$log_line" ]] \
    || fail "the order must be the reason, the log lines, the rollback block, the log file (got $reason_line $problem_line $rollback_line $log_line)"
  assert_eq "$(tail -n1 <<<"$OUT")" "$(sed -n "${log_line}p" <<<"$OUT")" "the log file is the last line"
  assert_eq "$(grep -c 'problem number' <<<"$OUT")" "20" "at most 20 log lines, the warnings and errors"
  grep -q 'problem number 6$' <<<"$OUT" || fail "the 20th from the end is the oldest shown"
  ! grep -q 'problem number 5$' <<<"$OUT" || fail "older ones are left out"
  assert_not_contains "$OUT" "GET /api/tenant/config" "no access lines"
  assert_contains "$OUT" "WARNING backend.app: problem number 25" "level and logger are shown"
  assert_contains "$OUT" "ERROR backend.app: problem number 24" "errors too"
  assert_file_contains "$(latest_log "$dir")" "GET /api/tenant/config" "the log file keeps the raw tail"
  assert_contains "$(cat "$(latest_log "$dir")")" "UPDATE FAILED. To roll back:" "and the rollback block"
}

test_failure_with_a_log_that_is_not_json_shows_its_error_lines() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  printf 'unreachable\n' > "$DOCKER_STUB_DIR/health-sequence"
  printf 'INFO:     172.18.0.4:51234 - "GET /api/tenant/config HTTP/1.1" 200 OK\nRuntimeError: Cannot add the personas.name uniqueness index (migration 0099)\n' > "$DOCKER_STUB_DIR/logs-content"
  run_plain "$dir" HEALTH_MAX_SECONDS=1
  assert_eq "$CODE" "1" "exit code"
  assert_contains "$OUT" "RuntimeError: Cannot add the personas.name uniqueness index" "a plain error line is kept"
  assert_not_contains "$OUT" "GET /api/tenant/config" "an access line is not"
}

test_failure_without_jq_falls_back_to_the_last_lines() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  printf 'unreachable\n' > "$DOCKER_STUB_DIR/health-sequence"
  seed_backend_log 30 2
  local nojq; nojq="$(path_without jq)"
  run_plain "$dir" "PATH=$nojq" HEALTH_MAX_SECONDS=1 2.0.0 --assets-dir "$FIXTURES/assets-v2" --accept-caddyfile
  assert_eq "$CODE" "1" "exit code"
  assert_contains "$OUT" "The last 20 lines of the backend log:" "says what it shows"
  assert_contains "$OUT" "problem number 2" "the last lines"
  assert_contains "$OUT" "UPDATE FAILED. To roll back:" "the rollback block"
}

test_pull_failure_reads_like_the_other_post_change_failures() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  : > "$DOCKER_STUB_DIR/pull-fail"
  run_plain "$dir"
  assert_eq "$CODE" "1" "exit code"
  assert_contains "$OUT" "ERROR: docker compose pull/up failed" "the reason"
  assert_contains "$OUT" "UPDATE FAILED. To roll back:" "the rollback block"
  assert_eq "$(tail -n1 <<<"$OUT" | cut -c1-12)" "Log: ./logs/" "the log file last"
  assert_not_contains "$OUT" "[+] Pulling" "Compose's own output stays in the log"
}

test_no_secret_reaches_the_log_or_the_terminal() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  printf 'MESSAGE_ENCRYPTION_KEY=mek-0123456789abcdef0123456789abcdef\nWEB_SESSION_SIGNING_KEY=wss-0123456789abcdef0123456789abcdef\nPOSTGRES_PASSWORD=pgpass-0123456789abcdef01234567\nSANDBOX_RUNNER_TOKEN=srt-0123456789abcdef0123456789abcdef\n' >> "$dir/.env"
  run_plain "$dir"
  assert_eq "$CODE" "0" "exit code"
  local secret
  for secret in already-set-in-env mek-0123456789abcdef0123456789abcdef wss-0123456789abcdef0123456789abcdef pgpass-0123456789abcdef01234567 srt-0123456789abcdef0123456789abcdef; do
    assert_not_contains "$OUT" "$secret" "the terminal never shows a .env secret"
    assert_not_contains "$(cat "$(latest_log "$dir")")" "$secret" "nor does the log file"
  done
  # Even on a failure, which prints the most.
  new_case; dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  printf 'MESSAGE_ENCRYPTION_KEY=mek-0123456789abcdef0123456789abcdef\n' >> "$dir/.env"
  printf 'unreachable\n' > "$DOCKER_STUB_DIR/health-sequence"
  run_plain "$dir" HEALTH_MAX_SECONDS=1
  assert_not_contains "$OUT" "mek-0123456789abcdef" "a failure's report shows no secret"
  assert_not_contains "$(cat "$(latest_log "$dir")")" "mek-0123456789abcdef" "nor its log"
}

# --- install -------------------------------------------------------------------------------------

# run_install without --verbose.
run_install_plain() {
  local -a envs=()
  while [[ $# -gt 0 && "$1" == *=* ]]; do envs+=("$1"); shift; done
  OUT="$(cd "$WORK" && env "${envs[@]}" bash "$COLLHIVE_SH" install "$@" 2>&1 </dev/null)"
  CODE=$?
}

test_install_default_output_is_short_and_the_log_holds_no_secret() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"; seed_install_logs
  run_install_plain "${STD_ARGS[@]}"
  assert_eq "$CODE" "0" "exit code"
  assert_contains "$OUT" "Machine checks passed" "the machine check"
  assert_contains "$OUT" "Took the release files from $INSTALL_ASSETS and verified them" "the release files"
  assert_contains "$OUT" "Did not pull images (--assets-dir" "the pull is skipped for an assets folder"
  assert_contains "$OUT" "Started CollHive" "a step"
  assert_contains "$OUT" "Backend healthy" "a step"
  assert_contains "$OUT" "$SETUP_LINK_URL" "the setup link is on the terminal"
  assert_not_contains "$OUT" "[collhive]" "no detail lines"
  assert_not_contains "$OUT" "backend health:" "no polls"
  assert_not_contains "$OUT" "[+] Running" "no Compose output"
  local log; log="$(latest_log "$dir")"
  assert_file_exists "$log" "the install log is in the install folder"
  assert_eq "$(stat -c %a "$log")" "600" "private"
  assert_eq "$(tail -n1 <<<"$OUT")" "Log: $dir/logs/$(basename "$log")" "the last line names it"
  assert_file_contains "$log" "backend health: ok" "the log has the polls"
  assert_file_contains "$log" "[+] Running 4/4" "and Compose's output"
  assert_not_contains "$(cat "$log")" "Zk3-_abcDEF0123456789xyz" "the setup link is not in the log"
  assert_no_secret_leaks "$dir"
  local key
  for key in MESSAGE_ENCRYPTION_KEY PGCRYPTO_KEY WEB_SESSION_SIGNING_KEY POSTGRES_PASSWORD; do
    assert_not_contains "$(cat "$log")" "$(env_value "$dir/.env" "$key")" "the log never holds $key"
  done
  assert_file_exists "$dir/.backup-reminders-shown" "install covers the backup reminders"
}

test_install_failure_names_the_log_last() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  echo degraded > "$DOCKER_STUB_DIR/health-sequence"
  seed_backend_log 20 3
  run_install_plain HEALTH_MAX_SECONDS=1 "${STD_ARGS[@]}"
  [[ "$CODE" -ne 0 ]] || fail "expected a failure when the backend never gets healthy"
  assert_contains "$OUT" "ERROR: The backend did not become healthy" "the reason"
  assert_contains "$OUT" "problem number 3" "the backend's warnings"
  assert_contains "$OUT" "The install did not finish. Nothing was deleted" "and what was left"
  assert_eq "$(tail -n1 <<<"$OUT" | cut -c1-6)" "Log: /" "the log file is the last line"
  assert_file_exists "$(latest_log "$dir")" "the log exists"
}

test_install_ownership_failure_stops_before_the_pull() {
  new_case; local dir="$WORK/case-$CASE_N/inst"; std_args "$dir"
  : > "$CHOWN_STUB_DIR/chown-fail"; : > "$CHOWN_STUB_DIR/sudo-fail"
  run_install_plain "${STD_ARGS[@]}"
  assert_eq "$CODE" "1" "exit code"
  assert_contains "$OUT" "sudo chown -R 10001:10001 $dir/data/blobs" "the command"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log")" " pull" "no image was pulled"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log")" "up -d" "nothing was started"
}

test_update_removes_the_retired_update_sh() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  printf '#!/usr/bin/env bash\nexec ./collhive.sh update "$@"\n' > "$dir/update.sh"
  run_plain "$dir"
  assert_eq "$CODE" "0" "exit code"
  assert_file_absent "$dir/update.sh" "the retired update.sh is deleted"
  assert_contains "$OUT" "Removed update.sh: it is retired; use ./collhive.sh update" "and the one line says so"
  assert_file_contains "$dir/collhive.sh" "FIXTURE-COLLHIVE-SH-v2" "collhive.sh was replaced as before"
  # Nothing to remove: no line.
  seed_release "v3.0.0" "$FIXTURES/assets-v3"
  printf 'v3.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  cp "$COLLHIVE_SH" "$dir/collhive.sh"
  run_plain "$dir"
  assert_not_contains "$OUT" "Removed update.sh" "no line when there is none"
  # Also in verbose mode, and a dry run leaves it alone.
  new_case; dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  : > "$dir/update.sh"
  ENTRY_CMD=(./collhive.sh update); run_update "$dir" --dry-run
  assert_file_exists "$dir/update.sh" "a dry run deletes nothing"
  ENTRY_CMD=(./collhive.sh update --verbose); run_update "$dir"
  assert_file_absent "$dir/update.sh" "verbose deletes it too"
  assert_contains "$OUT" "Removed update.sh: it is retired; use ./collhive.sh update" "and says so"
}

# A 0.1.3 install requires an update.sh asset (and its line in SHA256SUMS) in every release it
# updates to, so each release still carries the retired shim. The old script installs the shim;
# the first run of the current one deletes it.
test_an_old_collhive_sh_still_updates_to_a_release_and_the_next_run_removes_update_sh() {
  local old_sh="$SCRIPT_DIR/fixtures/collhive-0.1.3.sh"
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  cp "$old_sh" "$dir/collhive.sh"; chmod +x "$dir/collhive.sh"
  ENTRY_CMD=(./collhive.sh update); run_update "$dir"
  assert_eq "$CODE" "0" "the old script finishes the update (output: $OUT)"
  assert_file_contains "$dir/update.sh" "Retired: kept as a release asset" "it installed the shim"
  assert_file_contains "$dir/collhive.sh" "FIXTURE-COLLHIVE-SH-v2" "and replaced itself"
  # The next run is the current script.
  cp "$COLLHIVE_SH" "$dir/collhive.sh"
  seed_release "v3.0.0" "$FIXTURES/assets-v3"
  printf 'v3.0.0\n' > "$RELEASE_STUB_DIR/prod-tag"
  run_plain "$dir"
  assert_eq "$CODE" "0" "the current script updates"
  assert_file_absent "$dir/update.sh" "and deletes the shim"
  assert_contains "$OUT" "Removed update.sh: it is retired; use ./collhive.sh update" "and says so"
}

test_a_refusal_before_anything_changed_keeps_no_log() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_deploy_dir "$dir" "2.0.0"
  run_plain "$dir" 1.0.0
  assert_eq "$CODE" "1" "a downgrade is refused"
  assert_contains "$OUT" "refusing a downgrade" "with the reason"
  assert_not_contains "$OUT" "Log:" "and names no log"
  assert_no_glob_match "$dir/logs/*" "none was kept"
  # A preflight failure before the backup: the same.
  new_case; dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  printf 'DOMAIN=same.example.com\nADMIN_DOMAIN=same.example.com\n' >> "$dir/.env"
  run_plain "$dir"
  assert_eq "$CODE" "1" "equal domains are refused"
  assert_not_contains "$OUT" "Log:" "no log named"
  assert_no_glob_match "$dir/logs/*" "no log kept"
}

test_a_failed_backup_keeps_the_log_and_changes_nothing_else() {
  new_case; local dir="$CASE_DEPLOY_DIR"
  seed_plain_update "$dir"
  : > "$DOCKER_STUB_DIR/pg-dump-fail"
  local compose_before; compose_before="$(cat "$dir/docker-compose.yml")"
  run_plain "$dir"
  assert_eq "$CODE" "1" "exit code"
  assert_contains "$OUT" "pg_dump failed" "the reason"
  assert_eq "$(cat "$dir/docker-compose.yml")" "$compose_before" "the compose file is untouched"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log")" " pull" "nothing was pulled"
  assert_not_contains "$(cat "$DOCKER_STUB_DIR/calls.log")" "up -d" "nothing was started"
  assert_eq "$(tail -n1 <<<"$OUT" | cut -c1-12)" "Log: ./logs/" "the log file is named last"
  assert_file_exists "$(latest_log "$dir")" "and kept"
}

test_progress_interval_must_be_a_positive_integer() {
  new_case; local dir="$CASE_DEPLOY_DIR" v
  seed_plain_update "$dir"
  for v in 0 -3 abc 1.5; do
    ENTRY_CMD=(./collhive.sh update); run_update "$dir" "PROGRESS_INTERVAL_SECONDS=$v"
    assert_eq "$CODE" "1" "PROGRESS_INTERVAL_SECONDS=$v is refused"
    assert_contains "$OUT" "PROGRESS_INTERVAL_SECONDS must be a positive integer" "naming the variable"
  done
}

run_extra_tests() {
  ENTRY_LABEL=""
  local t
  for t in \
    test_help_and_version \
    test_install_not_linux test_install_no_docker test_install_docker_permission_denied \
    test_install_docker_daemon_down test_install_compose_v1_refused test_install_compose_plugin_missing \
    test_install_ports_busy_names_the_process test_install_low_memory_stops_and_warns \
    test_install_low_disk_stops test_install_missing_tool \
    test_install_same_domain_twice test_install_invalid_hostname_and_email \
    test_install_existing_folder_refused test_install_existing_unwritable_folder_refused_and_never_chowned \
    test_install_existing_non_empty_folder_refused test_install_existing_empty_writable_folder_is_used_unchanged \
    test_install_folder_holding_only_the_downloaded_script_is_used test_install_ignores_a_generic_INSTALL_DIR_variable test_install_sudo_creates_only_a_folder_it_made_and_never_prompts_unattended \
    test_install_requires_sha256sums test_update_release_with_collhive_sh_but_no_sha256sums_stops \
    test_install_non_interactive_names_each_missing_answer \
    test_install_non_interactive_never_opens_the_terminal test_install_interactive_without_a_terminal_says_so \
    test_install_writes_env_and_leaves_the_rest_alone test_install_keys_file \
    test_install_sandbox_runner test_install_sandbox_runner_without_docker_group_stops \
    test_install_dry_run_creates_nothing test_install_checksum_mismatch_stops_before_env \
    test_install_setup_link_missing_prints_the_fallback \
    test_install_failure_after_start_leaves_the_folder_and_a_rerun_refuses \
    test_install_dns_check test_install_dns_check_matches_any_address test_install_through_github_release \
    test_install_memory_threshold_allows_for_memtotal test_install_non_numeric_thresholds_fail_loudly \
    test_install_keys_file_is_written_through_a_private_temp_file \
    test_update_interactive_skips_handled_keys_and_placeholders_and_quotes_dollars test_update_interactive_keeps_a_symlinked_env \
    test_install_interactive_wizard test_install_interactive_declined_custody_changes_nothing \
    test_install_interactive_declined_continue_changes_nothing \
    test_update_checksum_mismatch_stops test_update_release_without_sha256sums_warns_and_goes_on \
    test_update_checksum_mismatch_stops_on_the_github_path \
    test_update_interactive_offers_each_new_setting test_update_interactive_unset_default_adds_nothing \
    test_update_interactive_declined_changes_nothing test_update_interactive_for_qa_and_a_version \
    test_update_not_interactive_with_yes_dry_run_or_no_terminal \
    test_default_output_of_a_successful_update_is_short test_backup_reminders_are_shown_once \
    test_verbose_prints_everything_and_the_log_matches test_dry_run_shows_the_commands_and_writes_no_log \
    test_nothing_to_do_and_declined_leave_no_log test_ascii_terminals_get_ascii_marks \
    test_a_slow_step_prints_plain_progress_lines_without_a_terminal test_a_terminal_updates_one_line_in_place \
    test_a_dumb_or_unknown_terminal_gets_plain_lines \
    test_unhealthy_service_is_named_and_healthy_ones_are_not \
    test_ownership_is_fixed_before_the_release_is_downloaded_and_the_images_pulled \
    test_ownership_failure_without_a_terminal_prints_only_the_command \
    test_ownership_asks_before_an_interactive_sudo_and_runs_it_on_yes \
    test_ownership_no_to_sudo_prints_the_command_and_stops test_ownership_with_yes_never_asks \
    test_a_checksum_failure_after_an_interactive_sudo_chown_keeps_the_log \
    test_cached_or_passwordless_sudo_is_not_called_passwordless \
    test_failure_after_the_change_shows_the_reason_warnings_rollback_and_log \
    test_failure_with_a_log_that_is_not_json_shows_its_error_lines test_failure_without_jq_falls_back_to_the_last_lines \
    test_pull_failure_reads_like_the_other_post_change_failures test_no_secret_reaches_the_log_or_the_terminal \
    test_install_default_output_is_short_and_the_log_holds_no_secret test_install_failure_names_the_log_last \
    test_install_ownership_failure_stops_before_the_pull \
    test_update_removes_the_retired_update_sh \
    test_an_old_collhive_sh_still_updates_to_a_release_and_the_next_run_removes_update_sh \
    test_a_refusal_before_anything_changed_keeps_no_log test_a_failed_backup_keeps_the_log_and_changes_nothing_else \
    test_progress_interval_must_be_a_positive_integer; do
    run_test "$t"
  done
}


run_update_tests() {
  run_test test_resolve_prod_version
  run_test test_resolve_qa_version
  run_test test_resolve_explicit_version_no_release_lookup
  run_test test_runs_without_gh_or_token_and_sends_no_authorization
  run_test test_api_rate_limit_gets_one_clear_message
  run_test test_api_429_gets_the_rate_limit_message
  run_test test_api_403_without_exhausted_quota_is_a_generic_failure
  run_test test_already_current_exit_0_no_side_effects
  run_test test_already_current_but_crash_looping_does_not_short_circuit
  run_test test_force_reinstalls_even_when_current
  run_test test_backup_taken_by_default
  run_test test_no_backup_flag_skips_dump
  run_test test_stopped_stack_starts_postgres_for_backup
  run_test test_postgres_fails_to_start_dies_cleanly
  run_test test_no_backup_flag_with_stopped_stack_proceeds_without_starting_postgres
  run_test test_running_stack_backup_does_not_start_postgres_regression
  run_test test_equal_domains_die_at_preflight_nothing_touched
  run_test test_caddy_restarting_after_up_is_a_health_failure
  run_test test_caddy_running_after_up_passes
  run_test test_no_caddy_service_skips_caddy_check
  run_test test_compose_override_file_is_picked_up
  run_test test_empty_domain_dies_when_caddy_in_compose
  run_test test_empty_domains_ok_when_no_caddy_service
  run_test test_equal_domains_die_even_without_caddy_service
  run_test test_domains_equal_case_insensitively_die
  run_test test_domain_with_scheme_dies_hostnames_only
  run_test test_domain_with_port_dies_hostnames_only
  run_test test_caddy_deliberately_stopped_before_update_skips_gate
  run_test test_caddy_new_service_never_starting_still_fails
  run_test test_postgres_started_but_never_healthy_dies_with_message
  run_test test_external_postgres_topology_gets_accurate_remedy
  run_test test_postgres_in_compose_survives_slow_multiline_services
  run_test test_env_key_warning
  run_test test_caddyfile_unchanged_gets_replaced
  run_test test_caddyfile_first_run_unresolvable_previous_release_stops
  run_test test_caddyfile_customisation_message_shows_reverse_proxy_diff
  run_test test_caddyfile_customised_is_kept_and_stops
  run_test test_caddyfile_written_in_place_and_reloaded
  run_test test_probe_via_caddy_failure_is_advisory_by_default
  run_test test_strict_probe_makes_probe_failure_fatal
  run_test test_pull_then_up_with_remove_orphans
  run_test test_blob_dir_chown_succeeds_directly
  run_test test_blob_dir_falls_back_to_sudo_when_plain_chown_fails
  run_test test_blob_dir_stops_before_up_when_chown_and_sudo_both_fail
  run_test test_blob_dir_respects_custom_blob_data_path
  run_test test_blob_dir_step_is_previewed_not_executed_in_dry_run
  run_test test_pull_failure_triggers_rollback
  run_test test_up_failure_triggers_rollback
  run_test test_rollback_block_ordering_and_stamped_names
  run_test test_assets_dir_skips_pull
  run_test test_health_degraded_then_ok
  run_test test_health_extends_on_migration_in_progress
  run_test test_health_failure_prints_logs_and_rollback
  run_test test_downgrade_refused_by_default
  run_test test_downgrade_allowed_with_flag
  run_test test_self_update_only_on_success
  run_test test_dry_run_touches_nothing
  run_test test_dry_run_with_assets_dir_previews_real_diff
  run_test test_missing_required_files_preflight
  run_test test_env_example_asset_renamed_by_github_is_found
  run_test test_missing_required_asset_dies_loudly
  run_test test_accept_caddyfile_installs_when_unresolvable
  run_test test_unresolvable_caddyfile_names_missing_asset_reason
  run_test test_reverse_proxy_diff_ignores_line_number_shifts
  run_test test_downgrade_guard_skip_is_logged_for_non_semver
  run_test test_health_gate_asks_for_the_liveness_probe_not_the_chat_runner_check
  run_test test_enabled_compose_profiles_are_passed_and_their_services_verified
  run_test test_a_missing_profile_service_fails_the_update

  run_test test_missing_backend_service_does_not_abort_or_short_circuit
  run_test test_missing_postgres_service_dry_run
  run_test test_missing_caddy_service_dry_run
  run_test test_missing_postgres_and_caddy_services_dry_run
  run_test test_missing_postgres_service_real_run
  run_test test_missing_caddy_service_real_run
  run_test test_missing_postgres_and_caddy_services_real_run
}

# TEST_ONLY_EXTRA=1 skips the update suite and runs only the install,
# checksum and interactive cases -- a shortcut while working on those.

if [[ -z "${TEST_ONLY_EXTRA:-}" ]]; then
  ENTRY_CMD=(./collhive.sh update --verbose); ENTRY_LABEL=""
  run_update_tests
  # The same cases again in the default (quiet) mode, which moves the detail to the log file:
  # the assertions on that detail are skipped (see with_log), everything else -- exit codes,
  # refusals, rollback blocks, file states -- still applies.
  ENTRY_CMD=(./collhive.sh update); ENTRY_LABEL="quiet: "; QUIET_PASS=1
  run_update_tests
  QUIET_PASS=""
fi

run_extra_tests

echo
echo "================================================================"
printf '%d passed, %d failed\n' "$PASS_COUNT" "$FAIL_COUNT"
[[ "$FAIL_COUNT" -eq 0 ]]
