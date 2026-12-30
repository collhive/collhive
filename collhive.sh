#!/usr/bin/env bash
# CollHive — the one host script, shipped as a release asset: `collhive.sh install` sets up
# a fresh deployment, `collhive.sh update` upgrades a running one.
#
#   collhive.sh install [options]   # the wizard: checks the machine, asks a few questions,
#                                   # writes .env, starts the stack (see "collhive.sh --help")
#   collhive.sh update [options]    # everything below
#   collhive.sh --help | help       # usage of both
#   collhive.sh --version           # the release this script was shipped with
#
# What `update` handles: three images, a version-pinned compose file so .env is never
# touched, a two-stage QA/prod release model (--qa selects the newest GitHub prerelease),
# a Caddyfile customisation guard (the compose services/images were renamed, and the
# file's reverse_proxy upstreams point at them), and health measured through the backend
# container itself (it publishes no port — see docker-compose.prod.yml's file header).
#
# Run `update` from the deployment directory (where .env, docker-compose.yml and Caddyfile
# live — the install folder "Installing a published release" in DEPLOYMENT.md sets up):
#
#   ./collhive.sh update                # upgrade to the latest PRODUCTION release
#   ./collhive.sh update 0.3.0          # or a specific version (no leading v)
#   ./collhive.sh update --qa           # upgrade to the latest QA (prerelease) build
#   ./collhive.sh update --no-backup    # skip the pre-update pg_dump
#   ./collhive.sh update --dry-run      # print what would happen, touching nothing
#   ./collhive.sh update --force        # reinstall even if already on the target version
#   ./collhive.sh update --allow-downgrade  # allow installing an OLDER version than what's running
#   ./collhive.sh update --accept-caddyfile # install the release's Caddyfile without comparing it
#                                   # against any baseline (see step 5 in DEPLOYMENT.md)
#   ./collhive.sh update --strict-probe     # fail the update if either hostname isn't reachable
#                                   # through Caddy afterward (advisory-only by default)
#   ./collhive.sh update --yes          # never ask (see "interactive" below)
#
# `update` is interactive when stdin and stdout are both terminals (and neither --yes nor
# --dry-run is given): it shows the running and the target version and a link to the release
# notes, asks to confirm, and offers each setting the release added to env.example. Without a
# terminal (cron, CI, a pipe), or with --yes or --dry-run, it asks nothing.
#
# Output: one short line per step on the terminal. The full output (every command, Compose's
# own output, every health poll) goes to logs/update-<timestamp>.log (install-<timestamp>.log
# for `install`) in the install folder, mode 0600, whose path is the last line printed;
# --verbose prints it all to the terminal too. A --dry-run writes no log and prints every
# command it would run.
#
# See DEPLOYMENT.md "Upgrading a running deployment" for the full walkthrough and
# "What collhive.sh update does" for a step-by-step of exactly what this runs.
#
# Design note: every side effect in this script is routed through the one run() helper
# below (dry-run echoes instead of executing) — with a handful of narrow, documented
# exceptions where a step has real try/fallback branching that a single command can't
# express (the Caddyfile-customisation stop and pg_dump's temp-then-rename in install_assets
# and _pg_dump_to, do_backup's postgres-not-running start-and-wait branching with its own two
# distinct die messages, apply_caddyfile_reload's "skip if no caddy service", and
# self_update's "can't write here, save a .new copy instead" fallback): those gate their own
# body on $DRY_RUN directly, same shape as run(), rather than forcing branching logic through
# one call.
set -euo pipefail

# The release this script was shipped with, e.g. 1.4.0. The release workflow rewrites this
# one line in the copy it attaches (release-qa.yml); a checkout keeps "unreleased".
COLLHIVE_SH_VERSION="unreleased"

GITHUB_REPO="collhive/collhive"
COMPOSE_FILE="docker-compose.yml"
CADDY_FILE="Caddyfile"
# Sibling override file `docker compose` would auto-merge under a BARE `docker compose up`
# (no -f at all) -- but this script always passes its own `-f "$COMPOSE_FILE"`, which per
# Compose's own documented behaviour SUPPRESSES that automatic merge entirely (an operator's own docker-compose.override.yml -- a port remap, an extra service --
# was silently ignored by every real invocation this script made). See compose() below.
COMPOSE_OVERRIDE_FILE="docker-compose.override.yml"
# The canonical LOCAL name for the .env.example-equivalent asset, used for --assets-dir and
# as the filename this script normalises whatever GitHub actually calls it to (see
# ENV_EXAMPLE_ASSET_CANDIDATES below).
ENV_EXAMPLE="env.example"
ASSET_NAMES=(docker-compose.yml Caddyfile env.example)
# Taken when the release carries it, skipped with a log line when it doesn't: a release that
# predates collhive.sh (an `update --allow-downgrade` to an old version) has no such asset.
OPTIONAL_ASSET_NAMES=(collhive.sh)
# The checksum list every release since collhive.sh publishes over all its assets. A release
# without it (an older one) is installed with a warning, so downgrades within policy work.
CHECKSUMS_FILE="SHA256SUMS"

# --- install's machine requirements ---
# Thresholds, with the reason for each. Overridable by environment purely so the harness and
# the CI install job (which builds three images first, so has less free disk than a fresh
# host) can move them; a real install never sets them.
#  - Memory: Postgres, the backend (its chat runner runs in-process), the two Next.js servers
#    and Caddy all run at once, and chat turns, uploads and sandboxes need room on top of
#    that. Under 2 GB the stack cannot be expected to start reliably (stop); under 4 GB it
#    runs but is tight (warn). These are sizing estimates, not measurements.
#  - Disk: three images, then Postgres, attachments (data/blobs) and the pre-update dumps
#    grow from there, and a pull during an update holds the old and the new images at once.
#    10 GB free is a conservative floor to start with.
MIN_MEMORY_MB_STOP="${MIN_MEMORY_MB_STOP:-2048}"
# MemTotal is what the kernel leaves after its own reservations, so a "4 GB" machine reports
# about 3.8 GiB: warn under 3.5 GiB, not under 4096 MB.
MIN_MEMORY_MB_WARN="${MIN_MEMORY_MB_WARN:-3584}"
MIN_DISK_GB="${MIN_DISK_GB:-10}"
# The oldest Docker Compose v2 this script accepts. A conservative floor, not a measured
# one: docker-compose.prod.yml uses profiles, `depends_on` with `condition`, `deploy.replicas`
# and `${VAR:?}`/`${VAR:-}` interpolation, and the scripts use `ps --format`, `up
# --remove-orphans` and `logs --no-color --tail`; all of that is in the Compose v2 releases
# from 2.20 (September 2023) on, which is also what every current Docker Engine package ships.
MIN_COMPOSE_VERSION="2.20.0"

# GitHub rewrites a leading-dot asset filename on upload: an asset uploaded as
# `.env.example` comes back named `default.env.example`. release-qa.yml uploads it as `env.example` (no leading dot)
# specifically to dodge this going forward, but this script stays tolerant of a release
# that predates that fix (or any future GitHub behaviour change) by trying each of these
# names, in order, against the live release. Order matters: the first one found wins.
ENV_EXAMPLE_ASSET_CANDIDATES=(env.example default.env.example .env.example)

# The record of what collhive.sh itself last installed as Caddyfile — the baseline the
# customisation guard diffs the operator's current Caddyfile against when it exists (see
# caddyfile_is_customised). Dotfile, deployment-local, never shipped by a release.
CADDYFILE_SIDECAR=".caddyfile-installed-by-update.sh"

# ASSETS_DIR: when set, skip GitHub entirely and take the release assets from this
# directory instead (the requested version is then taken as given, not resolved against a
# real release, and "docker compose pull" is skipped too — see do_pull_and_up). This is
# what CI's docker-build job uses to smoke-test this script against images it just built,
# and it's what makes this script exercisable offline, with no live GitHub release and no
# registry access.
ASSETS_DIR="${ASSETS_DIR:-}"

# The terminal every question is asked on (`install`'s wizard, `update`'s interactive mode).
# Always the controlling terminal, never stdin, so `bash collhive.sh install` works from a
# pipe too. Overridable by environment purely so the harness can prove --non-interactive
# never opens it.
PROMPT_TTY="${PROMPT_TTY:-/dev/tty}"

DRY_RUN=false
YES=false
NO_BACKUP=false
FORCE=false
QA_MODE=false
ALLOW_DOWNGRADE=false
ACCEPT_CADDYFILE=false
STRICT_PROBE=false
VERSION_ARG=""

# Set by resolve_version() / main(), read later in the run.
TARGET_VERSION=""
BACKUP_DIR=""
TMP_DIR=""
STAMP=""
# Set by fetch_release_caddyfile() on failure / caddyfile_is_customised() -- read by
# install_assets() to compose an accurate stop message.
CADDYFILE_FETCH_REASON=""
CADDYFILE_CUSTOMISED_REASON=""
# Set by do_backup() when IT had to start postgres itself (the stack was stopped) -- read by
# print_rollback() so its "up -d postgres" line can say that's a no-op when that's already
# the case.
POSTGRES_STARTED_FOR_BACKUP=false
# Set by `install` only, when it may ask for a sudo password: lets _ensure_blob_dir_ownership
# try a plain `sudo` after `sudo -n` (which never prompts) failed. Always false for `update`,
# which must never block waiting for a password.
SUDO_INTERACTIVE=false
# Interactive `update` (see read_release_notes): the target release's metadata it
# already fetched for the notes, whether the assets were already downloaded, and whether the
# new-settings step already covered env.example's new keys (so install_assets does not warn
# about them a second time).
RELEASE_JSON_CACHE=""
ASSETS_PREFETCHED=false
NEW_SETTINGS_OFFERED=false
# `install` sets this: it never goes on without a SHA256SUMS to check against.
REQUIRE_CHECKSUMS=false

# --- output: what the operator sees, and what goes to the log file ---------------------------
#
# The terminal gets one short line per step. Everything else -- the commands run, Compose's own
# output, every poll -- goes to logs/<command>-<timestamp>.log in the install folder, or to the
# terminal too with --verbose. File descriptors 3 and 4 are the terminal's stdout and stderr,
# kept aside before stdout and stderr are pointed at the log.
#
#   say / say_err  a line the operator sees (and the log keeps)
#   log            detail: the log only (the terminal too with --verbose or --dry-run)
#   warn           a short "!" line on the terminal, the full text in the log
#   step_begin / step_ok / step_fail / step_tick   a step's one line; on a terminal it
#                  updates in place with the elapsed seconds, without one it prints a
#                  plain line at most every PROGRESS_INTERVAL_SECONDS
exec 3>&1 4>&2

VERBOSE=false
# QUIET: the terminal shows steps only (no --verbose, no --dry-run). SPLIT: stdout and stderr
# are the log file. LOG_BUFFERING: the log file is not open yet (install, before its folder
# exists), so log lines wait in LOG_BUFFER.
QUIET=false
SPLIT=false
LOG_BUFFERING=false
LOG_BUFFER=""
LOG_FILE=""
# Set when a run leaves nothing worth keeping (nothing to do, declined, a precondition).
LOG_DISCARD=false
# `update` keeps no log for a run that stops before it has changed anything (a refusal, a failed
# check): DISCARD_BEFORE_CHANGE is set by it, UPDATE_CHANGED once a file was written.
DISCARD_BEFORE_CHANGE=false
UPDATE_CHANGED=false
TEE_PID=""
IS_TTY=false
# A terminal that is dumb, or whose type is unknown (TERM unset), gets plain lines: it cannot
# be trusted to honour the escape sequence that rewrites a line.
if [[ -t 1 && "${TERM:-dumb}" != "dumb" ]]; then IS_TTY=true; fi
# A plain progress line at most this often, where there is no terminal to update in place.
PROGRESS_INTERVAL_SECONDS="${PROGRESS_INTERVAL_SECONDS:-30}"
if ! [[ "$PROGRESS_INTERVAL_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
  printf '[collhive] ERROR: PROGRESS_INTERVAL_SECONDS must be a positive integer number of seconds (got %q).\n' "$PROGRESS_INTERVAL_SECONDS" >&2
  exit 1
fi
STEP_LABEL=""
STEP_T0=0
STEP_LAST=0
STEP_PAINTED=-1
STEP_SHOWN=false

case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in
  *[Uu][Tt][Ff]-8*|*[Uu][Tt][Ff]8*) SYM_OK="✓"; SYM_ARROW="→"; SYM_DOTS="…" ;;
  *) SYM_OK="[ok]"; SYM_ARROW="->"; SYM_DOTS="..." ;;
esac

# A line for the log only: the file when it is stdout, else the buffer waiting for it.
_log_only() {
  if $SPLIT; then
    printf '%s\n' "$1"
  elif $LOG_BUFFERING; then
    LOG_BUFFER+="$1"$'\n'
  fi
}

log() {
  local line="[collhive] $*"
  if $QUIET; then
    _log_only "$line"
  else
    printf '%s\n' "$line" >&2
    if $LOG_BUFFERING; then LOG_BUFFER+="$line"$'\n'; fi
  fi
}

# Clears a step's in-place line before something else is printed over it.
_step_unpaint() {
  if $STEP_SHOWN; then
    printf '\r\033[K' >&3
    STEP_PAINTED=-1
  fi
}

# Text for the log (the terminal too with --verbose or --dry-run), without a prefix.
_detail() {
  if $QUIET; then _log_only "$1"; else printf '%s\n' "$1" >&2; fi
}

# A line the operator sees on stdout. $*: the text, printed as is.
say() {
  if $QUIET; then
    _step_unpaint
    printf '%s\n' "$*" >&3
    _log_only "$*"
  else
    printf '%s\n' "$*"
    if $LOG_BUFFERING; then LOG_BUFFER+="$*"$'\n'; fi
  fi
}

# Reads stdin and says it.
_say_stdin() {
  local text
  text=$(cat)
  if [[ -n "$text" ]]; then say "$text"; fi
}

die() {
  local line="[collhive] ERROR: $*"
  if $DISCARD_BEFORE_CHANGE && ! $UPDATE_CHANGED; then LOG_DISCARD=true; fi
  if $QUIET; then
    _log_only "$line"
    _step_unpaint
    printf '%s\n' "$line" >&4
  else
    printf '%s\n' "$line" >&2
  fi
  exit 1
}

# An error line that does not end the run (the caller returns failure itself).
say_err() {
  local line="[collhive] ERROR: $*"
  if $QUIET; then
    _log_only "$line"
    _step_unpaint
    printf '%s\n' "$line" >&4
  else
    printf '%s\n' "$line" >&2
  fi
}

# warn SHORT [LONG]: SHORT is the one line the terminal shows, LONG the full text for the log
# (and for --verbose and --dry-run, which show the log's text).
warn() {
  local short="$1" long="${2:-$1}"
  log "WARNING: $long"
  if $QUIET; then
    _step_unpaint
    printf '  ! %s\n' "$short" >&3
  fi
}

# Every line a --dry-run would otherwise print as it previews a step goes through this.
dryrun_note() { printf '[dry-run] %s\n' "$*"; }

# --- steps ------------------------------------------------------------------------------------

_step_suffix() {
  local el=$((SECONDS - STEP_T0))
  if ((el >= 2)); then printf ' (%d s)' "$el"; fi
}

step_begin() {
  STEP_LABEL="$1"
  STEP_T0=$SECONDS
  STEP_LAST=$SECONDS
  STEP_PAINTED=-1
  STEP_SHOWN=false
  if $DRY_RUN; then return 0; fi
  log "$1"
  step_tick
}

# Called from a wait loop or while a command runs: repaints the one in-place line on a terminal
# (once a second), or prints a plain line at most every PROGRESS_INTERVAL_SECONDS without one.
step_tick() {
  [[ -n "$STEP_LABEL" ]] || return 0
  $QUIET || return 0
  local el=$((SECONDS - STEP_T0))
  if $IS_TTY; then
    if ((el != STEP_PAINTED)); then
      printf '\r\033[K  %s %s (%d s)' "$SYM_DOTS" "$STEP_LABEL" "$el" >&3
      STEP_PAINTED=$el
      STEP_SHOWN=true
    fi
  elif ((SECONDS - STEP_LAST >= PROGRESS_INTERVAL_SECONDS)); then
    printf '  %s %s (%d s)\n' "$SYM_DOTS" "$STEP_LABEL" "$el" >&3
    _log_only "  $SYM_DOTS $STEP_LABEL ($el s)"
    STEP_LAST=$SECONDS
  fi
}

# The step is done. $1: the line to show (default: the step's own label).
step_ok() {
  local msg="${1:-$STEP_LABEL}"
  if $DRY_RUN; then return 0; fi
  say "  $SYM_OK $msg$(_step_suffix)"
  STEP_LABEL=""
  STEP_SHOWN=false
}

# The step failed: the in-place line is cleared so the error reads cleanly.
step_fail() {
  _step_unpaint
  STEP_LABEL=""
  STEP_SHOWN=false
}

# A step that was left out on purpose.
step_skip() {
  if $DRY_RUN; then return 0; fi
  say "  - $1"
}

# Runs a command in the background so the step's line keeps counting while it works; the
# command's own output goes to the log. Only for commands that change no variable of this
# shell (a pull, an up, a dump): it runs in a subshell. Plain foreground without --verbose's
# or --dry-run's terminal, where the command's output is wanted anyway.
_with_progress() {
  if ! $QUIET; then
    "$@"
    return
  fi
  local pid rc=0
  "$@" &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    step_tick
    sleep 0.2
  done
  wait "$pid" || rc=$?
  return "$rc"
}

# --- the log file -----------------------------------------------------------------------------

# Opens logs/<kind>-<stamp>.log under $2 (a folder that exists), mode 0600, writes what was
# buffered before it existed, and points stdout and stderr at it (through tee with --verbose).
# Not for --dry-run, which touches nothing. A log that cannot be written is not fatal: the
# run goes on with everything on the terminal.
_log_open() {
  local kind="$1" dir="$2/logs" file
  if $DRY_RUN; then return 0; fi
  file="$dir/$kind-${STAMP:-$(date +%Y%m%d-%H%M%S)}.log"
  if [[ -e "$file" ]]; then file="$dir/$kind-${STAMP:-x}-$$.log"; fi
  if ! { mkdir -p "$dir" && ( umask 077; : > "$file" ) && chmod 0600 "$file"; } 2>/dev/null; then
    printf '  ! Could not write a log file in %s -- showing everything here instead.\n' "$dir" >&3
    QUIET=false
    return 0
  fi
  LOG_FILE="$file"
  {
    printf '[collhive] collhive.sh %s (%s), %s\n' "$kind" "$COLLHIVE_SH_VERSION" "$(date '+%Y-%m-%d %H:%M:%S %z')"
    printf '%s' "$LOG_BUFFER"
  } >> "$LOG_FILE"
  LOG_BUFFER=""
  LOG_BUFFERING=false
  if $VERBOSE; then
    exec > >(tee -a "$LOG_FILE") 2>&1
    TEE_PID=$!
  else
    exec >> "$LOG_FILE" 2>&1
    SPLIT=true
  fi
}

# Points stdout and stderr back at the terminal (waiting for tee to flush), after which
# nothing more is written to the log.
_log_close_output() {
  if [[ -n "$TEE_PID" || "$SPLIT" == true ]]; then
    exec 1>&3 2>&4
    if [[ -n "$TEE_PID" ]]; then wait "$TEE_PID" 2>/dev/null || true; fi
  fi
  TEE_PID=""
  SPLIT=false
  QUIET=false
}

# At exit: the output is the terminal's again, and the last line names the log file -- except
# for a run that did nothing worth a log.
_log_finish() {
  _step_unpaint
  _log_close_output
  [[ -n "$LOG_FILE" ]] || return 0
  if $LOG_DISCARD; then
    rm -f "$LOG_FILE"
    rmdir "$(dirname "$LOG_FILE")" 2>/dev/null || true
    return 0
  fi
  printf 'Log: %s\n' "$LOG_FILE"
}

# Every wait loop's own *_POLL_INTERVAL_SECONDS constant is passed straight to `sleep`
# inside a `while` whose exit condition is time-based, never attempt-counted -- a 0 (or
# negative, or non-numeric) interval would spin that loop hammering `docker compose
# exec`/`ps` with no delay at all until its deadline, which is never what an override is
# for. Called once, right after each constant is defined below, rather than
# validated ad hoc inside each loop. Accepts a fractional value (e.g. "0.05") -- `sleep`
# itself takes one fine -- so this is checked with a regex/string comparison throughout,
# never bash's `(( ))`, which is integer-only and would error out on a fractional operand
# (scripts/test-update-sh.sh deliberately uses a fast fractional poll
# interval so a "healthy" scenario's success never depends on wall-clock speed).
_require_positive_interval() {
  local name="$1" value="$2"
  # An explicit if/fi, not a bare `[[ ]] &&` (fetch_assets's own comment on this exact
  # trap, elsewhere in this file, applies verbatim here too): a false `[[ ]] && die` as a
  # function's LAST statement would become the function's own nonzero return, which
  # `set -e` treats as a real failure at the (untested) call site -- so this stays an
  # explicit if/fi on principle, not because it was ever caught failing that way; it
  # wasn't. The genuine committed defect here was narrower:
  # the FIRST version of this guard matched only `^[0-9]+$` -- integers -- and rejected the
  # fractional poll interval (0.05, see scripts/test-update-sh.sh) this whole mechanism
  # exists to allow, with `HEALTH_POLL_INTERVAL_SECONDS must be a positive integer number
  # of seconds (got '0.05')`. Widened to accept a fractional value below; `sleep` itself
  # takes one fine, so this is checked with a regex/string comparison throughout, never
  # bash's `(( ))`, which is integer-only and would error out on that same fractional
  # operand.
  if [[ ! "$value" =~ ^[0-9]+(\.[0-9]+)?$ ]] || [[ "$value" =~ ^0(\.0+)?$ ]]; then
    die "$name must be a positive number of seconds (got '$value')."
  fi
}

# The single choke point for most side effects this script performs: `run "<description>"
# -- <real argv...>`. --dry-run prints the description and does nothing; otherwise the real
# argv runs (a plain external command, or a shell function defined below — bash dispatches
# both identically through "$@", which is what lets a step needing output redirection
# (pg_dump) be a tiny real function while still going through this one gate).
run() {
  local desc="$1"
  shift
  if [[ "${1:-}" == "--" ]]; then
    shift
  fi
  if $DRY_RUN; then
    dryrun_note "$desc"
  else
    log "\$ $desc"
    "$@"
  fi
}

# THE single place every real `docker compose` invocation in this script goes through
# -- `compose <args...>` == `docker compose -f "$COMPOSE_FILE" [-f
# "$COMPOSE_OVERRIDE_FILE"] <args...>`, adding the override file's own -f ONLY when it
# actually exists next to $COMPOSE_FILE, so a bare `docker compose up` and this script's own
# `up` end up merging the exact same files. Kept as a plain function (not routed through
# run()) so every caller -- reads, `run "desc" -- compose ...` calls, and the handful of
# direct-branching call sites (do_backup, apply_caddyfile_reload, check_caddy_after_up) --
# can use it identically via bash's normal "$@" dispatch.
compose() {
  local args=(-f "$COMPOSE_FILE") profile
  [[ -f "$COMPOSE_OVERRIDE_FILE" ]] && args+=(-f "$COMPOSE_OVERRIDE_FILE")
  # Opt-in profiles (`chat-runners`, `environments`; chat-runner slice): the
  # COMPOSE_PROFILES of the environment, else of .env -- the same variable a bare
  # `docker compose up` honours. Passed explicitly so the services of those profiles are
  # pulled, recreated and verified by THIS script too, instead of keeping the old image.
  for profile in $(compose_profiles); do
    args+=(--profile "$profile")
  done
  docker compose "${args[@]}" "$@"
}

# The profiles to run, one per line ("" when none). Defined before use at call time only.
compose_profiles() {
  local raw="${COMPOSE_PROFILES:-}"
  [[ -n "$raw" ]] || raw=$(read_env_var COMPOSE_PROFILES)
  tr ',' '\n' <<<"$raw" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' | grep -v '^$' || true
}

# After `up -d`, every service of an enabled opt-in profile must be present: a runner that
# stayed on the old image (or never started) would run old code against the new schema.
verify_profile_services() {
  local profile svc missing=()
  for profile in $(compose_profiles); do
    case "$profile" in
      chat-runners) svcs=(chat-runner) ;;
      environments) svcs=(sandbox-runner egress-proxy) ;;
      *) svcs=() ;;
    esac
    for svc in "${svcs[@]}"; do
      [[ -n "$(compose ps -q "$svc" 2>/dev/null)" ]] || missing+=("$svc")
    done
  done
  if ((${#missing[@]})); then
    say_err "these services of an enabled compose profile are not running after the update: ${missing[*]} (COMPOSE_PROFILES=$(compose_profiles | paste -sd, -))."
    return 1
  fi
}

# Reads KEY= from .env, CR- and quote-stripped (a CRLF .env, or a quoted value like
# DOMAIN="example.com", is common enough that every reader should handle it the same way —
# ONE helper, not several copies of the same three parameter expansions).
read_env_var() {
  local key="$1" raw
  raw=$(grep -E "^${key}=" .env 2>/dev/null | tail -n1 | cut -d= -f2-)
  raw="${raw%$'\r'}"
  raw="${raw%\"}"; raw="${raw#\"}"
  raw="${raw%\'}"; raw="${raw#\'}"
  printf '%s' "$raw"
}

# BLOB_UID/BLOB_GID -- pinned to match
# the `collhive` account backend/Dockerfile's runtime stage creates
# (`useradd --system --uid 10001 ...`). Keep these two literals in sync
# with that file if it's ever changed -- there is no single source of
# truth shared between a Dockerfile and a shell script, so this comment
# is it.
BLOB_UID=10001
BLOB_GID=10001

# Ensures the BLOB_DATA_PATH host directory (default ./data/blobs) exists
# and is owned by the backend container's fixed uid/gid BEFORE compose ever
# starts it -- the bug this closes: Compose
# creates a missing bind-mount source root-owned (the daemon runs as
# root), the backend container runs as non-root `USER collhive`, and the
# entrypoint's own writability check then fails on the very first `up -d`
# (or the first upgrade that introduces the mount) with a crash loop.
#
# Runs FIRST, before the release files are downloaded and swapped and before any image is
# pulled, so a failure here changes nothing and needs no rollback. A folder that already has
# the right owner is left alone. Otherwise it tries plain `chown` (this script is already
# root -- rare but possible, e.g. inside another container), then `sudo -n` (never prompts:
# it works with a NOPASSWD rule or a cached sudo login). If both fail and there is a terminal
# (and no --yes), it asks, then runs an interactive `sudo chown -R`; without a terminal, or on
# no, it prints the exact command and fails. It deliberately NEVER falls back to a
# world-writable `chmod 1777` (a world-LISTABLE blob root would let any local user on this
# host enumerate every attachment owner's user id via `ls`, even though the individual files
# stay locked down at 0600 -- a real information leak, not a hardening shortcut worth taking to
# avoid one more manual step).
#
# On failure it prints only the problem and the command, so the caller leaves without a log
# or a rollback block (see ensure_blob_dir_ownership_or_stop).
_ensure_blob_dir_ownership() {
  local blob_dir abs_dir want="${BLOB_UID}:${BLOB_GID}" have
  blob_dir=$(read_env_var BLOB_DATA_PATH)
  blob_dir="${blob_dir:-./data/blobs}"
  mkdir -p "$blob_dir"
  abs_dir=$(cd "$blob_dir" 2>/dev/null && pwd -P || printf '%s' "$blob_dir")

  have=$(stat -c %u:%g "$blob_dir" 2>/dev/null || true)
  if [[ "$have" == "$want" ]]; then
    log "$blob_dir is already owned by $want."
    return 0
  fi
  if chown "$want" "$blob_dir" 2>/dev/null; then
    UPDATE_CHANGED=true
    step_done_line "Set the owner of the attachments folder ($blob_dir) to $want"
    return 0
  fi
  if sudo -n chown "$want" "$blob_dir" 2>/dev/null; then
    UPDATE_CHANGED=true
    step_done_line "Set the owner of the attachments folder ($blob_dir) to $want, using sudo (it needed no password)"
    return 0
  fi

  # A terminal to ask on: install already told the operator that sudo may ask for a password
  # (SUDO_INTERACTIVE); update asks the question itself, and never with --yes.
  local may_sudo=false
  if $SUDO_INTERACTIVE; then
    may_sudo=true
  elif ! $YES && ! $NON_INTERACTIVE && ! $DRY_RUN && { : <"$PROMPT_TTY"; } 2>/dev/null; then
    if _ask_yes_no "The attachments folder must be owned by the backend's user (${want}). Run \`sudo chown -R ${want} ${abs_dir}\` now?" no; then
      may_sudo=true
    fi
  fi
  if $may_sudo; then
    if sudo chown -R "$want" "$blob_dir"; then
      UPDATE_CHANGED=true
      step_done_line "Set the owner of the attachments folder ($blob_dir) to $want, using sudo (you approved it)"
      return 0
    fi
  fi

  log "$blob_dir is not owned by $want and this script could not fix it: plain chown failed (not root) and sudo is not available without a password. Refusing to start the stack with the wrong owner rather than falling back to a world-writable directory."
  say_err "The attachments folder $abs_dir must be owned by the backend's user ($want), and this script could not set that itself."
  say "Run this, then try again:"
  say "  sudo chown -R ${want} ${abs_dir}"
  return 1
}

# A finished line that is not a step of its own (nothing was waited for).
step_done_line() {
  log "$1"
  if $DRY_RUN; then return 0; fi
  say "  $SYM_OK $1"
}

# The first thing that can fail without the stack having changed: stops the run (exit 1, no log
# kept, no rollback block) when the attachments folder's owner cannot be fixed. In a dry run it
# shows the step.
ensure_blob_dir_ownership_or_stop() {
  if $DRY_RUN; then
    dryrun_note "mkdir -p \${BLOB_DATA_PATH:-./data/blobs} && chown ${BLOB_UID}:${BLOB_GID} (sudo -n as a fallback; with a terminal it asks before an interactive 'sudo chown -R'; stops here if all fail)"
    return 0
  fi
  if ! _ensure_blob_dir_ownership; then
    LOG_DISCARD=true
    exit 1
  fi
}

usage_update() {
  cat <<'EOF'
Usage: collhive.sh update [version] [options]

  version            SemVer to install (e.g. 0.3.0, no leading v), or "latest"
                      (default: latest PRODUCTION release).

Options:
  --qa                Install the latest QA release (newest GitHub prerelease) instead of
                       the latest production one. Mutually exclusive with an explicit
                       version. NOTE: because promoting a QA release (promote-prod.yml)
                       flips its OWN prerelease flag to false, --qa can resolve to a version
                       OLDER than what you're already running right after a promotion (the
                       just-promoted build is no longer a prerelease, so the "newest
                       prerelease" search can land on an earlier, still-pending one). See
                       --allow-downgrade below.
  --no-backup          Skip the pre-update pg_dump.
  --dry-run            Print every command this would run, without running it.
  --yes                Never ask. In a terminal this runs as it would without one: no
                        questions, the defaults, no new settings added to .env.
  --verbose, -v         Print everything to the terminal as well (the commands, Compose's
                        own output, every health poll). By default the terminal shows one
                        line per step, and the full output goes to
                        logs/update-<timestamp>.log in this folder (mode 0600), whose path
                        is the last line printed.
  --force              Reinstall even if already on the target version.
  --allow-downgrade    Allow installing a version OLDER than what's currently running
                        (refused by default — migrations only ever run forward, so an
                        older backend against an already-migrated-forward database is very
                        likely to break at startup; this does not roll back the schema).
  --accept-caddyfile    Install the release's Caddyfile without comparing it against any
                        baseline, and record it as the new baseline (the sidecar file).
                        Use this when the customisation guard can't resolve a baseline to
                        compare against (e.g. the currently-installed release shipped no
                        Caddyfile asset at all) and you've confirmed by hand — reviewing
                        Caddyfile.new from the failed run first — that installing it is
                        correct.
  --strict-probe        After a healthy backend, fail the update (and roll back) if either
                        hostname isn't reachable through Caddy. Off by default: that probe
                        is advisory only, since the host running this script often can't reach
                        its own public hostname (no NAT hairpinning, split-horizon DNS) even
                        when everything is actually fine.
  --assets-dir DIR      Skip GitHub entirely; take docker-compose.yml, Caddyfile,
                        env.example and collhive.sh from this directory instead, and skip
                        `docker compose pull` (the referenced images are assumed already
                        present locally). Requires an explicit version argument — there is
                        no release to resolve "latest"/"--qa" against. (offline / CI)
  -h, --help            Show this help.

Interactive mode:
  With a terminal on both stdin and stdout (and neither --yes nor --dry-run), the update
  first shows the running and the target version and a link to the release notes, asks
  "Update to X?", and offers each setting the release added to env.example that .env lacks
  (Enter keeps the default). Any other run -- cron, CI, a pipe, --yes, --dry-run -- asks nothing.

GitHub:
  The repository and its releases are public: this script needs no GitHub account, token
  or CLI, only curl and jq. It reads GitHub's unauthenticated API, which allows 60
  requests per hour per IP address; if that limit is hit it says so, and a retry later
  works.
EOF
}

parse_update_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run) DRY_RUN=true; shift ;;
      --yes) YES=true; shift ;;
      --no-backup) NO_BACKUP=true; shift ;;
      --force) FORCE=true; shift ;;
      --qa) QA_MODE=true; shift ;;
      --allow-downgrade) ALLOW_DOWNGRADE=true; shift ;;
      --accept-caddyfile) ACCEPT_CADDYFILE=true; shift ;;
      --strict-probe) STRICT_PROBE=true; shift ;;
      --verbose|-v) VERBOSE=true; shift ;;
      --assets-dir)
        [[ $# -ge 2 ]] || die "--assets-dir requires a value"
        ASSETS_DIR="$2"
        shift 2
        ;;
      --assets-dir=*) ASSETS_DIR="${1#*=}"; shift ;;
      -h|--help) usage_update; exit 0 ;;
      --*) die "Unknown option: $1 (see --help)" ;;
      *)
        [[ -z "$VERSION_ARG" ]] || die "Unexpected extra argument: $1"
        VERSION_ARG="${1#v}"
        shift
        ;;
    esac
  done
  if [[ "$VERSION_ARG" == "latest" ]]; then
    VERSION_ARG=""
  fi
  if $QA_MODE && [[ -n "$VERSION_ARG" ]]; then
    die "--qa and an explicit version are mutually exclusive."
  fi
  if [[ -n "$ASSETS_DIR" && -z "$VERSION_ARG" ]]; then
    die "--assets-dir requires an explicit version argument (e.g. './collhive.sh update 9.9.9 --assets-dir DIR') -- there is no GitHub release to resolve \"latest\"/\"--qa\" against."
  fi
}

# --- semver -----------------------------------------------------------------------------

looks_like_semver() {
  [[ "${1:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

# True (exit 0) if semver $1 is strictly older than semver $2. Both must already look like
# X.Y.Z (checked by the caller via looks_like_semver) -- this does no validation itself.
semver_lt() {
  local a="$1" b="$2"
  [[ "$a" == "$b" ]] && return 1
  local -a A B
  IFS=. read -r -a A <<<"$a"
  IFS=. read -r -a B <<<"$b"
  local i ai bi
  for i in 0 1 2; do
    ai="${A[$i]:-0}"; bi="${B[$i]:-0}"
    if ((10#$ai < 10#$bi)); then return 0; fi
    if ((10#$ai > 10#$bi)); then return 1; fi
  done
  return 1
}

# --- GitHub access -----------------------------------------------------------------------

require_curl_jq() {
  command -v curl >/dev/null 2>&1 || die "curl not found on PATH (needed to read GitHub's release API)."
  command -v jq >/dev/null 2>&1 || die "jq not found on PATH (needed to read GitHub's release API)."
}

GITHUB_RATE_LIMIT_MESSAGE="GitHub's unauthenticated API rate limit (60 requests per hour per IP address) was reached. Wait a while and run this script again."

# GET one GitHub API URL, unauthenticated (the repository is public), printing the body.
# Returns 0 on a 2xx, 2 on the unauthenticated rate limit (an HTTP 429, or a 403 whose
# x-ratelimit-remaining header is 0) and 1 on any other failure (no network, 404, other
# 403, ...). Needs $TMP_DIR, which main() creates first.
github_api_get() {
  local url="$1" out code hdr
  out="$(mktemp "$TMP_DIR/api-XXXXXX")" || return 1
  hdr="$(mktemp "$TMP_DIR/hdr-XXXXXX")" || { rm -f "$out"; return 1; }
  code=$(curl -sS -L --connect-timeout 10 --max-time 60 -H 'Accept: application/vnd.github+json' \
    -D "$hdr" -o "$out" -w '%{http_code}' "$url") \
    || { rm -f "$out" "$hdr"; return 1; }
  case "$code" in
    2??) rm -f "$hdr"; cat "$out"; rm -f "$out"; return 0 ;;
    429) rm -f "$out" "$hdr"; return 2 ;;
    403)
      # Only a 403 that says the quota is used up is the rate limit; any other 403 is a plain failure.
      if grep -qi '^x-ratelimit-remaining:[[:space:]]*0[[:space:]]*$' "$hdr"; then
        rm -f "$out" "$hdr"; return 2
      fi
      rm -f "$out" "$hdr"; return 1 ;;
    *) rm -f "$out" "$hdr"; return 1 ;;
  esac
}

# Dies with the rate-limit message when github_api_get's status $1 is 2, else with $2.
github_api_die() {
  if (($1 == 2)); then
    die "$GITHUB_RATE_LIMIT_MESSAGE"
  fi
  die "$2"
}

# Newest non-draft, non-prerelease release's tag ("prod") -- the same release
# promote-prod.yml's --latest flag marks. Sets TARGET_VERSION (no leading v). In
# --dry-run, prints the command that would resolve it and leaves TARGET_VERSION empty --
# the rest of the dry run then shows "<resolved at update time>" wherever the real version
# would otherwise appear.
fetch_latest_prod_version() {
  if $DRY_RUN; then
    dryrun_note "curl -sS -L --connect-timeout 10 --max-time 60 -H 'Accept: application/vnd.github+json' https://api.github.com/repos/$GITHUB_REPO/releases/latest"
    return
  fi
  require_curl_jq
  local tag json
  json=$(github_api_get "https://api.github.com/repos/$GITHUB_REPO/releases/latest") \
    || github_api_die $? "Failed to look up the latest production release via the GitHub API."
  tag=$(printf '%s' "$json" | jq -r '.tag_name') \
    || die "Failed to look up the latest production release via the GitHub API."
  [[ -n "$tag" && "$tag" != "null" ]] || die "Could not determine the latest production release's tag."
  TARGET_VERSION="${tag#v}"
}

# Newest non-draft PRE-release's tag ("--qa") -- CollHive cuts QA as a GitHub prerelease
# (release-qa.yml) and only marks it "latest" once promote-prod.yml flips it. There is no
# single-release REST endpoint for "the latest prerelease" (only .../releases/latest, which
# explicitly excludes prereleases), so this lists releases (newest first) and takes the
# first prerelease. NOTE: right after a promotion, the just-promoted release is no
# longer a prerelease, so this can resolve to an OLDER version than what's running -- the
# downgrade guard in main() is what catches that, not this function.
fetch_latest_qa_version() {
  if $DRY_RUN; then
    dryrun_note "curl -sS -L --connect-timeout 10 --max-time 60 -H 'Accept: application/vnd.github+json' https://api.github.com/repos/$GITHUB_REPO/releases?per_page=30"
    dryrun_note "# then: jq -r '[.[] | select(.prerelease and (.draft|not))][0].tag_name'"
    return
  fi
  require_curl_jq
  local tag json
  json=$(github_api_get "https://api.github.com/repos/$GITHUB_REPO/releases?per_page=30") \
    || github_api_die $? "Failed to look up the latest QA (prerelease) release via the GitHub API."
  tag=$(printf '%s' "$json" | jq -r '[.[] | select(.prerelease and (.draft|not))][0].tag_name') \
    || die "Failed to look up the latest QA (prerelease) release via the GitHub API."
  [[ -n "$tag" && "$tag" != "null" ]] || die "No QA (prerelease) release found for $GITHUB_REPO."
  TARGET_VERSION="${tag#v}"
}

resolve_version() {
  if [[ -n "$ASSETS_DIR" ]]; then
    TARGET_VERSION="$VERSION_ARG"
    return
  fi
  if [[ -n "$VERSION_ARG" ]]; then
    TARGET_VERSION="$VERSION_ARG"
  elif $QA_MODE; then
    fetch_latest_qa_version
  else
    fetch_latest_prod_version
  fi
}

# What version is currently deployed here, read from CONFIGURATION -- `docker compose
# config` (falls back to a plain grep of the compose file on disk if docker/compose isn't
# available, e.g. for a --dry-run preview with no daemon at all) -- NEVER from a running
# container's own state. A crash-looping backend (e.g. stuck
# behind a refused migration) is still "on" whatever version its image tag says regardless
# of its runtime state, and inspecting the container itself risked reading a stale or
# misleading value instead of the deployment's own configured intent. See
# backend_container_state() below for the SEPARATE "is it actually running" check used to
# decide whether "already on target" is safe to report.
current_version() {
  local ref
  if command -v docker >/dev/null 2>&1 && [[ -f "$COMPOSE_FILE" ]]; then
    ref=$(compose config 2>/dev/null \
      | grep -E '^[[:space:]]*image:[[:space:]]*.*collhive-backend:' | head -n1 \
      | sed -E 's/^[[:space:]]*image:[[:space:]]*//')
  fi
  if [[ -z "${ref:-}" && -f "$COMPOSE_FILE" ]]; then
    ref=$(grep -E '^[[:space:]]*image:[[:space:]]*.*collhive-backend:' "$COMPOSE_FILE" 2>/dev/null | head -n1 | sed -E 's/^[[:space:]]*image:[[:space:]]*//')
  fi
  if [[ -z "${ref:-}" ]]; then
    printf '<unknown>'
  else
    printf '%s' "${ref##*:}"
  fi
}

# Is the backend container actually RUNNING right now (not crash-looping, not absent)?
# Used only to decide whether "current == target" is safe to report as "nothing to do" -- a
# crash-looping backend must never be reported as already current. Empty output means
# "unknown" (no docker, or the service doesn't exist yet) -- main() treats that the same as
# "not running" for the short-circuit.
backend_container_state() {
  command -v docker >/dev/null 2>&1 || { printf ''; return; }
  [[ -f "$COMPOSE_FILE" ]] || { printf ''; return; }
  # `|| true` (here and in the other state reads below): current Docker Compose exits
  # non-zero for a service that is not in the compose file, and under `set -e` that would end
  # the script silently. A failed lookup reads as empty, i.e. "not running".
  compose ps backend --format '{{.State}}' 2>/dev/null | head -n1 || true
}

# Is the postgres service's container actually RUNNING right now? Same "empty means
# not-running/unknown" convention as backend_container_state() above, but read BEFORE the
# backup step so it can decide whether IT needs to start postgres itself (a
# stopped stack -- `docker compose stop` before upgrading, a legitimate sequence -- used to
# reach pg_dump anyway and die with a message that blamed pg_dump for what was really "the
# container was never up"). Real `docker compose ps --format '{{.State}}' <svc>` prints
# NOTHING AT ALL for a stopped/never-started service (only running containers are listed by
# default, unlike `docker compose ps -a`), so empty output here means "not running", exactly
# like backend_container_state()'s empty-string case.
postgres_container_state() {
  command -v docker >/dev/null 2>&1 || { printf ''; return; }
  [[ -f "$COMPOSE_FILE" ]] || { printf ''; return; }
  compose ps --format '{{.State}}' postgres 2>/dev/null | head -n1 || true
}

# Does this deployment even HAVE a postgres service at all? Same idea as caddy_in_compose()
# above -- an external-Postgres topology (DATABASE_URL pointed at a managed/external
# database, see DEPLOYMENT.md) has no postgres service in the compose file, so do_backup
# below must not try to "start" a service that was never defined (the old
# "could not start postgres" die message was actively misleading there -- there was nothing
# to start).
postgres_in_compose() {
  command -v docker >/dev/null 2>&1 || return 1
  # Capture, THEN match -- never `| grep -q` directly.
  # `grep -q` exits the instant it matches; the producer (still writing, on a multi-line
  # services list) then gets SIGPIPE and exits 128+13=141, which `set -o pipefail` (line
  # near the top of this file) reports as the PIPELINE's status -- turning a successful
  # lookup that happened to match early into an apparent failure. Confirmed live: `postgres`
  # is the FIRST line `docker compose config --services` prints in the shipped compose
  # file, so this exact pattern here was intermittently dying with "no postgres service" on
  # a real, fully-configured deployment -- not a test artifact, not a slow host, a real bug.
  local services
  services=$(compose config --services 2>/dev/null) || return 1
  grep -qx postgres <<<"$services"
}

# --- Pre-update backup ---------------------------------------------------------------------

# Starts JUST postgres (do_backup's own doing -- do_pull_and_up brings the rest of the stack
# up later regardless of whether this ran) and waits for its own compose healthcheck
# (pg_isready, docker-compose.prod.yml) to report "healthy", polling `docker compose ps
# --format '{{.Health}}' postgres`. Bounded at POSTGRES_START_MAX_SECONDS (default 60) -- both constants are overridable via env purely so
# scripts/test-update-sh.sh can shrink the window; a real deployment never needs to set
# either.
POSTGRES_START_MAX_SECONDS="${POSTGRES_START_MAX_SECONDS:-60}"
POSTGRES_START_POLL_INTERVAL_SECONDS="${POSTGRES_START_POLL_INTERVAL_SECONDS:-2}"
_require_positive_interval "POSTGRES_START_POLL_INTERVAL_SECONDS" "$POSTGRES_START_POLL_INTERVAL_SECONDS"

# Deadline is $SECONDS-based, not a manually incremented counter -- see
# wait_for_caddy_running()'s own comment for why that matters. Elapsed/total in the log line
# stay relative to THIS function's own start either way.
wait_for_postgres_health() {
  local start=$SECONDS deadline=$((SECONDS + POSTGRES_START_MAX_SECONDS)) health
  while ((SECONDS < deadline)); do
    health=$(compose ps --format '{{.Health}}' postgres 2>/dev/null | head -n1 || true)
    log "[$((SECONDS - start))s/${POSTGRES_START_MAX_SECONDS}s] postgres health: ${health:-<none>}"
    [[ "$health" == "healthy" ]] && return 0
    step_tick
    sleep "$POSTGRES_START_POLL_INTERVAL_SECONDS"
  done
  return 1
}

# Real function (not inlined) so run() can dispatch to it uniformly. Writes to a .tmp name
# and renames only on success -- streaming straight to the
# real destination would leave a 0-byte or truncated "dump" behind if pg_dump failed
# partway, since the shell creates/truncates a `>` redirect target before the command even
# runs.
_pg_dump_to() {
  local dest="$1" tmp="${1}.tmp"
  # $POSTGRES_USER/$POSTGRES_DB below must expand inside the POSTGRES CONTAINER's own
  # shell (this sh -c runs there via `compose exec`), not in this script -- deliberately
  # single-quoted. shellcheck's usual "sh -c" recognition, which would otherwise suppress
  # SC2016 on its own, doesn't see through the compose() wrapper (a plain command starting
  # with `docker` there, not a user-defined function) -- hence the explicit disable below.
  # shellcheck disable=SC2016
  if compose exec -T postgres sh -c \
    'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -F c' > "$tmp"; then
    mv "$tmp" "$dest"
  else
    rm -f "$tmp"
    die "pg_dump failed; aborting before touching anything else. (Pass --no-backup to skip this step, at your own risk.)"
  fi
}

do_backup() {
  local postgres_state="$1" dir
  dir="backups/pre-update-${STAMP}"
  BACKUP_DIR="$dir"
  step_begin "Backing up the database"

  # An external-Postgres topology (DATABASE_URL pointed elsewhere -- see
  # DEPLOYMENT.md) has no postgres service in the compose file at all -- don't try to
  # "start" one, and don't let the OLD, misleading message ("could not start postgres")
  # blame a service that was never defined. Checked regardless of $DRY_RUN (a structural
  # fact about this deployment, not a preview of an action) -- same convention as
  # caddy_in_compose() elsewhere in this script.
  if ! postgres_in_compose; then
    die "This deployment has no postgres service (an external-Postgres topology) -- pass --no-backup, or dump your own database yourself before upgrading."
  fi

  # A backup needs postgres actually running. Gated on $DRY_RUN directly, not run()
  # (documented exception -- see the file header): starting postgres and waiting for it to
  # become healthy is real try/fallback branching with two distinct die messages, not one
  # command a single run() call could express.
  if $DRY_RUN; then
    dryrun_note "docker compose -f $COMPOSE_FILE ps --format '{{.State}}' postgres  -- if not 'running': docker compose -f $COMPOSE_FILE up -d postgres, then wait <= ${POSTGRES_START_MAX_SECONDS}s for its healthcheck (docker compose ps --format '{{.Health}}' postgres) before the dump below; left running afterward either way"
  elif [[ "$postgres_state" != "running" ]]; then
    log "postgres is not running; starting it for the backup."
    if ! compose up -d postgres; then
      die "Could not start postgres for the pre-update backup (docker compose up -d postgres failed). Either start it yourself first (docker compose up -d postgres) and re-run, or pass --no-backup to skip the backup at your own risk."
    fi
    if ! wait_for_postgres_health; then
      die "postgres was started for the pre-update backup but never reported healthy within ${POSTGRES_START_MAX_SECONDS}s. Either start it yourself and confirm it becomes healthy (docker compose up -d postgres), then re-run, or pass --no-backup to skip the backup at your own risk."
    fi
    POSTGRES_STARTED_FOR_BACKUP=true
    log "postgres is now running and healthy -- leaving it running (the update's own 'docker compose up -d --remove-orphans' step below starts everything else; see the rollback block if the update fails before then)."
  fi

  run "mkdir -p $dir" -- mkdir -p "$dir"
  run "docker compose -f $COMPOSE_FILE exec -T postgres pg_dump ... > $dir/collhive.dump (via a .tmp + rename)" -- _with_progress _pg_dump_to "$dir/collhive.dump"

  # Reminder, not a copy: PGCRYPTO_KEY / MESSAGE_ENCRYPTION_KEY are what make this dump
  # meaningful (see DEPLOYMENT.md "Backups") -- this script deliberately does not copy
  # them anywhere, they belong in a separate durable location (secrets manager, vault).
  if $DRY_RUN; then
    dryrun_note "reminder: $dir/collhive.dump is only restorable with the SAME PGCRYPTO_KEY and MESSAGE_ENCRYPTION_KEY currently in .env -- back those up separately (not copied by this script; see DEPLOYMENT.md 'Backups')"
  else
    log "Wrote $dir/collhive.dump"
    step_ok "Backed up the database ($dir/collhive.dump)"
    log "REMINDER: this dump is only restorable with the SAME PGCRYPTO_KEY / MESSAGE_ENCRYPTION_KEY currently in .env -- back those up separately (not copied here; see DEPLOYMENT.md 'Backups')."
  fi

  # Attachment ciphertext written on this release lives
  # under BLOB_DATA_PATH (default ./data/blobs), NOT in this dump -- this
  # script does not copy it (too large to copy on every upgrade). A real
  # backup is the dump above PLUS that directory, copied with your own
  # backup tooling -- see DEPLOYMENT.md "Backups".
  if $DRY_RUN; then
    dryrun_note "note: BLOB_DATA_PATH (default ./data/blobs) is NOT part of this dump -- back it up separately with your own tooling; see DEPLOYMENT.md 'Backups'"
  else
    log "NOTE: BLOB_DATA_PATH (default ./data/blobs) is NOT part of this dump -- back it up separately with your own tooling; see DEPLOYMENT.md 'Backups'."
  fi
}

# --- Fetch + install release assets ---------------------------------------------------------

# Checks every asset in $1 against the release's SHA256SUMS (also in $1, if the release has
# one) with `sha256sum -c`, before anything is used. A mismatch, or an asset the list has no
# entry for, stops the run. A release without SHA256SUMS is stopped, unless it predates collhive.sh (an old one reached by an update), which is let
# through with a warning, so downgrades within policy still work.
verify_asset_checksums() {
  local dir="$1" sums="$1/$CHECKSUMS_FILE" f line checks="$1/.checks" out count=0
  if [[ ! -f "$sums" ]]; then
    # Every release that carries collhive.sh also carries SHA256SUMS, so a missing list there
    # is a broken or tampered release, never an old one. `install` always requires it. Only
    # an update to an old release that predates collhive.sh may go on, with a warning.
    if $REQUIRE_CHECKSUMS || [[ -f "$dir/collhive.sh" ]]; then
      die "This release publishes no $CHECKSUMS_FILE -- refusing to use files that cannot be verified. (Only a release that predates collhive.sh may lack it.)"
    fi
    warn "This release publishes no $CHECKSUMS_FILE (it predates it): the downloaded files were NOT verified." \
      "this release publishes no $CHECKSUMS_FILE (it predates it) -- the downloaded files were NOT verified."
    return 0
  fi
  : > "$checks"
  for f in "${ASSET_NAMES[@]}" "${OPTIONAL_ASSET_NAMES[@]}"; do
    [[ -f "$dir/$f" ]] || continue
    line=$(grep -E "^[0-9a-fA-F]{64}[[:space:]]+[*]?${f//./\\.}\$" "$sums" | head -n1 || true)
    [[ -n "$line" ]] || die "$CHECKSUMS_FILE has no entry for $f -- refusing to use it."
    printf '%s\n' "$line" >> "$checks"
    count=$((count + 1))
  done
  if ! out=$(cd "$dir" && sha256sum -c "$checks" 2>&1); then
    die "Checksum mismatch -- refusing to use the downloaded files (nothing was installed): $(grep -v ': OK$' <<<"$out" | tr '\n' ' ')"
  fi
  rm -f "$checks"
  log "Verified $count files against $CHECKSUMS_FILE."
}

# Downloads/copies docker-compose.yml, Caddyfile, env.example (and collhive.sh,
# when the release carries it) and the release's SHA256SUMS into $1, then verifies them.
# Assets are looked up by name in the release's metadata and downloaded from each one's
# public `browser_download_url`; a name the release does not carry is caught by the
# existence check after the downloads, below.
fetch_assets() {
  local dest="$1"

  if [[ -n "$ASSETS_DIR" ]]; then
    log "--assets-dir=$ASSETS_DIR set: using local assets instead of GitHub."
    local f
    for f in "${ASSET_NAMES[@]}"; do
      [[ -f "$ASSETS_DIR/$f" ]] || die "--assets-dir ($ASSETS_DIR) is missing $f"
      cp "$ASSETS_DIR/$f" "$dest/$f"
    done
    for f in "${OPTIONAL_ASSET_NAMES[@]}"; do
      if [[ -f "$ASSETS_DIR/$f" ]]; then
        cp "$ASSETS_DIR/$f" "$dest/$f"
      else
        log "--assets-dir ($ASSETS_DIR) has no $f -- keeping the one already here."
      fi
    done
    if [[ -f "$ASSETS_DIR/$CHECKSUMS_FILE" ]]; then
      cp "$ASSETS_DIR/$CHECKSUMS_FILE" "$dest/$CHECKSUMS_FILE"
    fi
    verify_asset_checksums "$dest"
    return
  fi

  local tag="v${TARGET_VERSION:-<resolved at update time>}"

  if $DRY_RUN; then
    dryrun_note "curl -sS -L --connect-timeout 10 --max-time 60 -H 'Accept: application/vnd.github+json' https://api.github.com/repos/$GITHUB_REPO/releases/tags/$tag"
    dryrun_note "# then, for each asset's public 'browser_download_url': curl -fsSL --connect-timeout 10 --max-time 300 -o $dest/<name> <browser_download_url>"
    dryrun_note "verify docker-compose.yml, and Caddyfile actually landed, and find whichever of ${ENV_EXAMPLE_ASSET_CANDIDATES[*]} this release actually shipped for env.example (GitHub renames a leading-dot asset name on upload)"
    dryrun_note "download $CHECKSUMS_FILE and check every asset against it with sha256sum -c (a release without one is used with a warning)"
    return
  fi

  require_curl_jq
  local release_json name asset_url
  # The interactive step already read this release's metadata (for its notes); reuse it.
  release_json="$RELEASE_JSON_CACHE"
  if [[ -z "$release_json" ]]; then
    release_json=$(github_api_get "https://api.github.com/repos/$GITHUB_REPO/releases/tags/$tag") \
      || github_api_die $? "Failed to fetch release $tag metadata from the GitHub API."
  fi
  for name in docker-compose.yml Caddyfile; do
    asset_url=$(printf '%s' "$release_json" | jq -r --arg n "$name" '.assets[] | select(.name==$n) | .browser_download_url')
    [[ -n "$asset_url" && "$asset_url" != "null" ]] || die "Release $tag has no asset named $name."
    curl -fsSL --connect-timeout 10 --max-time 300 -o "$dest/$name" "$asset_url" \
      || die "Failed to download asset $name from release $tag."
  done
  local candidate found_env=""
  for candidate in "${ENV_EXAMPLE_ASSET_CANDIDATES[@]}"; do
    asset_url=$(printf '%s' "$release_json" | jq -r --arg n "$candidate" '.assets[] | select(.name==$n) | .browser_download_url')
    if [[ -n "$asset_url" && "$asset_url" != "null" ]]; then
      curl -fsSL --connect-timeout 10 --max-time 300 -o "$dest/$candidate" "$asset_url" \
        || die "Failed to download asset $candidate from release $tag."
      found_env="$candidate"
      break
    fi
  done
  [[ -n "$found_env" ]] || log "Release $tag has no ${ENV_EXAMPLE}-equivalent asset -- there will be nothing to warn about new .env keys against."
  for name in "${OPTIONAL_ASSET_NAMES[@]}" "$CHECKSUMS_FILE"; do
    asset_url=$(printf '%s' "$release_json" | jq -r --arg n "$name" '.assets[] | select(.name==$n) | .browser_download_url')
    if [[ -n "$asset_url" && "$asset_url" != "null" ]]; then
      curl -fsSL --connect-timeout 10 --max-time 300 -o "$dest/$name" "$asset_url" \
        || die "Failed to download asset $name from release $tag."
    elif [[ "$name" != "$CHECKSUMS_FILE" ]]; then
      log "Release $tag has no $name asset (it predates it) -- keeping the one already here."
    fi
  done

  # Verify what actually landed.
  local f
  for f in docker-compose.yml Caddyfile; do
    [[ -f "$dest/$f" ]] || die "Release $tag did not provide $f (asset missing or renamed)."
  done
  if [[ ! -f "$dest/$ENV_EXAMPLE" ]]; then
    local candidate
    for candidate in "${ENV_EXAMPLE_ASSET_CANDIDATES[@]}"; do
      if [[ "$candidate" != "$ENV_EXAMPLE" && -f "$dest/$candidate" ]]; then
        mv "$dest/$candidate" "$dest/$ENV_EXAMPLE"
        break
      fi
    done
  fi
  # Tidy up any OTHER candidate copies that may also have been downloaded (only one should ever exist
  # on a well-formed release, but don't leave stray files behind either way). Written as an
  # explicit if/fi, not a bare `[[ ]] && rm -f` -- fetch_assets is called as an untested bare
  # statement in main(), and a false condition on the LAST thing a function executes becomes
  # that function's own (nonzero) return status, which set -e then treats as a real failure
  # at the call site with no die() and no error message. Verified the hard way: an earlier
  # draft of this exact loop silently killed the whole script here, right after a completely
  # successful download, with `fetch_assets` never reaching its return at all.
  local candidate
  for candidate in "${ENV_EXAMPLE_ASSET_CANDIDATES[@]}"; do
    if [[ "$candidate" != "$ENV_EXAMPLE" && -f "$dest/$candidate" ]]; then
      rm -f "$dest/$candidate"
    fi
  done
  verify_asset_checksums "$dest"
}

# Downloads just the Caddyfile from the release currently installed here (version $1) into
# $2. Returns failure (never dies) and sets CADDYFILE_FETCH_REASON to a human-readable
# explanation -- the caller (caddyfile_is_customised) treats an unresolvable lookup as
# "customised", not as a reason to crash the whole update, and surfaces the reason in its
# own stop message (e.g. "release v0.0.1 has no Caddyfile asset" when the installed
# release has no Caddyfile asset attached).
fetch_release_caddyfile() {
  local version="$1" dest="$2"
  CADDYFILE_FETCH_REASON=""

  if [[ -z "$version" || "$version" == "<unknown>" ]]; then
    CADDYFILE_FETCH_REASON="the currently-installed version could not be determined"
    return 1
  fi
  if [[ -n "$ASSETS_DIR" ]]; then
    CADDYFILE_FETCH_REASON="--assets-dir is set -- this lookup needs GitHub, which offline mode deliberately skips"
    return 1
  fi

  local tag="v${version}"
  if ! command -v curl >/dev/null 2>&1; then
    CADDYFILE_FETCH_REASON="curl is not on PATH"
    return 1
  fi
  if ! command -v jq >/dev/null 2>&1; then
    CADDYFILE_FETCH_REASON="jq is not on PATH"
    return 1
  fi
  local release_json asset_url rc=0
  release_json=$(github_api_get "https://api.github.com/repos/$GITHUB_REPO/releases/tags/$tag" 2>/dev/null) || rc=$?
  if ((rc == 2)); then
    CADDYFILE_FETCH_REASON="$GITHUB_RATE_LIMIT_MESSAGE"
    return 1
  fi
  if ((rc != 0)) || [[ -z "$release_json" ]]; then
    CADDYFILE_FETCH_REASON="could not reach the GitHub API"
    return 1
  fi
  asset_url=$(printf '%s' "$release_json" | jq -r '.assets[] | select(.name=="Caddyfile") | .browser_download_url' 2>/dev/null)
  if [[ -z "$asset_url" || "$asset_url" == "null" ]]; then
    CADDYFILE_FETCH_REASON="release $tag has no Caddyfile asset"
    return 1
  fi
  curl -fsSL --connect-timeout 10 --max-time 300 -o "$dest" "$asset_url" 2>/dev/null || { CADDYFILE_FETCH_REASON="the download failed"; return 1; }

  if [[ ! -f "$dest" ]]; then
    CADDYFILE_FETCH_REASON="the download did not produce a usable file"
    return 1
  fi
  return 0
}

# Warn about any KEY= present in the new env.example but absent from the current .env.
# Never touches .env itself -- informational only.
warn_new_env_keys() {
  local example="$1" key missing=()
  while IFS= read -r key; do
    [[ -n "$key" ]] || continue
    if ! grep -q "^${key}=" .env 2>/dev/null; then
      log "New variable in this release's env.example, not present in .env: $key (see $example for its default)"
      missing+=("$key")
    fi
  done < <(grep -oE '^[A-Za-z_][A-Za-z0-9_]*=' "$example" | sed 's/=$//')
  if ((${#missing[@]})); then
    local list
    list=$(printf '%s, ' "${missing[@]}")
    warn "New settings in this release that .env does not have (their defaults apply): ${list%, }. See env.example."
  fi
}

# --- interactive update -----------------------------------------------------------------------

# A secret-looking setting: its value is read without echo and never shown back.
_is_secret_setting() {
  [[ "$1" =~ (KEY|SECRET|TOKEN|PASSWORD|PASSPHRASE) ]]
}

# The comment lines directly above KEY= in env.example $1 (a blank line ends a block), with
# their leading "# " removed.
_env_comment_block() {
  awk -v k="$2" '
    /^#/ { blk = blk $0 "\n"; next }
    /^[[:space:]]*$/ { blk = ""; next }
    { if (index($0, k "=") == 1) { printf "%s", blk; exit } blk = "" }
  ' "$1" | sed -E 's/^# ?//'
}

# Appends KEY=value to .env atomically (a temp file in this folder, then mv), keeping .env's
# mode (0600 by default). A value that .env's own syntax would misread (leading/trailing
# space, " #") is single-quoted.
_append_env_var() {
  local key="$1" value="$2" tmp mode
  UPDATE_CHANGED=true
  if _needs_env_quoting "$value"; then
    value="'${value}'"
  fi
  # A symlinked .env is written THROUGH the link (the temp file goes next to the real file and
  # replaces it), so the link survives.
  local target
  target=$(readlink -f .env 2>/dev/null || echo .env)
  mode=$(stat -c %a "$target" 2>/dev/null || echo 600)
  tmp=$(mktemp "$(dirname "$target")/.env.XXXXXX")
  cat "$target" > "$tmp"
  if [[ -s "$tmp" && -n "$(tail -c1 "$tmp")" ]]; then
    printf '\n' >> "$tmp"
  fi
  printf '%s=%s\n' "$key" "$value" >> "$tmp"
  chmod "$mode" "$tmp"
  mv "$tmp" "$target"
}

_needs_env_quoting() {
  [[ "$1" =~ ^[[:space:]]|[[:space:]]$|[[:space:]]#|\$ ]]
}

# The release's page, shown instead of its notes.
_release_url() {
  printf 'https://github.com/%s/releases/tag/v%s' "$GITHUB_REPO" "$1"
}

# One line out of a release's notes (its GitHub body): the first line that says something, its
# markdown marks removed, cut to 100 characters.
_notes_summary() {
  local line
  line=$(printf '%s\n' "$1" | sed -E 's/\r$//; /^[[:space:]]*(#|$)/d; s/^[[:space:]]*([-*+]|[0-9]+\.)[[:space:]]+//; s/\*\*//g; s/`//g' | head -n1)
  if ((${#line} > 100)); then line="${line:0:99}${SYM_DOTS}"; fi
  printf '%s' "$line"
}

# What the update is about to do, in the terms of the header line: the running and the target
# version once, a one-line summary of the release's notes and a link to them.
print_update_header() {
  local current="$1" target_display="$2" summary="${3:-}" qa=""
  if $QA_MODE; then qa=" (QA)"; fi
  say "CollHive update: $current $SYM_ARROW $target_display$qa"
  if [[ -n "$summary" ]]; then say "  $summary"; fi
  if [[ -n "$TARGET_VERSION" && -z "$ASSETS_DIR" ]]; then
    say "  Release notes: $(_release_url "$TARGET_VERSION")"
  fi
}

# Interactive mode: reads the target release's notes (the release's metadata is kept for
# fetch_assets) and sets RELEASE_SUMMARY, the one line the header shows.
RELEASE_SUMMARY=""
read_release_notes() {
  local notes=""
  RELEASE_SUMMARY=""
  if [[ -n "$ASSETS_DIR" ]]; then
    return 0
  elif RELEASE_JSON_CACHE=$(github_api_get "https://api.github.com/repos/$GITHUB_REPO/releases/tags/v${TARGET_VERSION}" 2>/dev/null); then
    notes=$(printf '%s' "$RELEASE_JSON_CACHE" | jq -r '.body // ""' 2>/dev/null || true)
    RELEASE_SUMMARY=$(_notes_summary "$notes")
  else
    RELEASE_JSON_CACHE=""
    RELEASE_SUMMARY="(could not read the release notes from GitHub)"
  fi
}

# Asks "Update to X?" on the terminal. Before any change.
confirm_update() {
  printf '\n' >"$PROMPT_TTY"
  if ! _ask_yes_no "Update to ${TARGET_VERSION}?" no; then
    say "Cancelled -- nothing was changed."
    LOG_DISCARD=true
    exit 0
  fi
}

# The keys a deployment's .env always carries from install on (the ones `install` writes, and
# the database names): never offered as "new", even if an old .env lacks one. Whether a key is
# new SINCE THE RUNNING RELEASE can't be told from .env alone, so this is the guard.
_is_install_handled_key() {
  local k
  for k in "${OWNED_ENV_KEYS[@]}" POSTGRES_USER POSTGRES_DB ENVIRONMENT; do
    if [[ "$1" == "$k" ]]; then return 0; fi
  done
  return 1
}

# An example value that is a stand-in, not a real default: Enter on it adds nothing.
_is_placeholder_value() {
  [[ -z "$1" || "$1" == *example.com* || "$1" == *changeme* || "$1" == *"<"*">"* ]]
}

# For each KEY= in the release's env.example $1 that .env lacks (the keys warn_new_env_keys
# would list): shows its comment block and default and asks for a value. Enter keeps the
# default; the value is appended to .env, or nothing is added when the default is unset.
# Secrets are read without echo and never shown back.
offer_new_settings() {
  local example="$1" key default default_shown value block secret
  while IFS= read -r key; do
    [[ -n "$key" ]] || continue
    if grep -q "^${key}=" .env 2>/dev/null || _is_install_handled_key "$key"; then
      continue
    fi
    default=$(grep -E "^${key}=" "$example" | head -n1 | cut -d= -f2-)
    default="${default%$'\r'}"
    if _is_placeholder_value "$default"; then
      default_shown="$default"; default=""
    else
      default_shown="$default"
    fi
    secret=false
    if _is_secret_setting "$key"; then secret=true; fi
    block=$(_env_comment_block "$example" "$key")
    {
      printf '\nNew setting in this release: %s\n' "$key"
      if [[ -n "$block" ]]; then printf '%s\n' "$block"; fi
      if [[ -z "$default" && -n "$default_shown" ]]; then
        printf 'Example value: %s  (a placeholder: Enter adds nothing)\n' "$default_shown"
      elif [[ -z "$default" ]]; then
        printf 'Default: (unset)\n'
      elif $secret; then
        printf 'Default: (a secret -- not shown)\n'
      else
        printf 'Default: %s\n' "$default"
      fi
    } >"$PROMPT_TTY"
    while true; do
      printf '%s [Enter keeps the default]: ' "$key" >"$PROMPT_TTY"
      value=""
      if $secret; then
        IFS= read -rs value <"$PROMPT_TTY" || die "No answer could be read from the terminal ($PROMPT_TTY)."
        printf '\n' >"$PROMPT_TTY"
      else
        IFS= read -r value <"$PROMPT_TTY" || die "No answer could be read from the terminal ($PROMPT_TTY)."
      fi
      value="${value%$'\r'}"
      [[ -n "$value" ]] || value="$default"
      if [[ "$value" == *"'"* ]] && _needs_env_quoting "$value"; then
        printf 'That value cannot be written safely (a quote plus spaces or " #"); try another.\n' >"$PROMPT_TTY"
        continue
      fi
      break
    done
    if [[ -n "$value" ]]; then
      _append_env_var "$key" "$value"
      log "Added $key to .env."
    else
      log "$key left unset (its default)."
    fi
  done < <(grep -oE '^[A-Za-z_][A-Za-z0-9_]*=' "$example" | sed 's/=$//')
  NEW_SETTINGS_OFFERED=true
}

# Is the operator's CURRENT Caddyfile customised (e.g. `tls internal` for "Internal / no
# public DNS") relative to what this script should treat as its own baseline?
#
#  - If $CADDYFILE_SIDECAR exists (written every time this script itself last replaced
#    Caddyfile), compare against THAT -- fast, no network needed.
#  - If not (this deployment has never been updated by collhive.sh before), NEVER default to
#    "unchanged": fetch the CURRENTLY-INSTALLED release's own
#    shipped Caddyfile instead (via current_version()) and compare against THAT. If it
#    can't be resolved, treat the deployment as customised and stop -- the safe default is
#    "don't silently overwrite", not "assume it's fine". Sets CADDYFILE_CUSTOMISED_REASON
#    to "differs" (a real baseline was found and doesn't match) or "unresolvable" (no
#    baseline could be obtained at all) so install_assets can print the right stop message
#    for each (these need different advice).
caddyfile_is_customised() {
  CADDYFILE_CUSTOMISED_REASON=""

  if [[ -f "$CADDYFILE_SIDECAR" ]]; then
    if cmp -s "$CADDY_FILE" "$CADDYFILE_SIDECAR"; then
      return 1
    fi
    CADDYFILE_CUSTOMISED_REASON="differs"
    return 0
  fi

  local baseline="$TMP_DIR/previous-release-caddyfile"
  if fetch_release_caddyfile "$(current_version)" "$baseline"; then
    if cmp -s "$CADDY_FILE" "$baseline"; then
      return 1
    fi
    CADDYFILE_CUSTOMISED_REASON="differs"
    return 0
  fi

  CADDYFILE_CUSTOMISED_REASON="unresolvable"
  say "Could not resolve the currently-installed release's own Caddyfile to compare against (${CADDYFILE_FETCH_REASON:-no baseline recorded here yet}) -- treating $CADDY_FILE as customised, out of caution."
  return 0
}

# Applies the Caddyfile customisation guard FIRST (a stale Caddyfile whose
# reverse_proxy upstreams point at renamed compose services takes both hostnames down with
# every container reporting healthy), before touching anything else, so a detected
# customisation genuinely changes nothing -- not even the compose file. Only once that
# check clears (or --accept-caddyfile overrides it) does this back up (stamped .bak.$STAMP)
# and replace the compose file and Caddyfile together, and warn about newly-added
# .env keys.
install_assets() {
  local src="$1"

  if [[ ! -f "$src/$COMPOSE_FILE" || ! -f "$src/$CADDY_FILE" ]]; then
    # Only reachable in a plain (no --assets-dir) --dry-run: nothing was actually
    # downloaded to preview against yet (fetch_assets skips the real download there). A
    # real run, and an --assets-dir dry run (fetch_assets copies for real either way --
    # see above), always have both files.
    dryrun_note "resolve whether $CADDY_FILE is customised (sidecar compare, or fetch the currently-installed release's own Caddyfile -- see caddyfile_is_customised), unless --accept-caddyfile is set; if customised, keep yours, write $CADDY_FILE.new, print the diff (incl. just the reverse_proxy line changes), and stop"
    dryrun_note "cp $COMPOSE_FILE $COMPOSE_FILE.bak.$STAMP && mv <downloaded $COMPOSE_FILE> $COMPOSE_FILE"
    dryrun_note "cp $CADDY_FILE $CADDY_FILE.bak.$STAMP && write the new $CADDY_FILE IN PLACE (cat >, not mv) && cp $CADDY_FILE $CADDYFILE_SIDECAR"
    dryrun_note "warn about any new env.example key not yet in .env"
    return
  fi

  if $ACCEPT_CADDYFILE; then
    log "--accept-caddyfile: installing the release's Caddyfile without comparing it against any baseline."
  elif caddyfile_is_customised; then
    run "cp $src/$CADDY_FILE $CADDY_FILE.new" -- cp "$src/$CADDY_FILE" "$CADDY_FILE.new"
    if [[ "$CADDYFILE_CUSTOMISED_REASON" == "unresolvable" ]]; then
      if ! $DRY_RUN; then
        say "--- diff -u $CADDY_FILE $CADDY_FILE.new ---"
        diff -u "$CADDY_FILE" "$src/$CADDY_FILE" | _say_stdin || true
      fi
      die "Could not determine whether $CADDY_FILE has been customised (see the message above). If you have NOT changed it by hand, re-run with --accept-caddyfile to install $CADDY_FILE.new and record it as the baseline. If you HAVE, review the diff above (and $CADDY_FILE.new) first, merge your changes into it, then re-run with --accept-caddyfile. Nothing else was changed."
    fi
    say "Caddyfile has been customised locally (differs from what this script should treat as its own baseline) -- NOT overwriting it, and not touching $COMPOSE_FILE either."
    if ! $DRY_RUN; then
      say "--- diff -u $CADDY_FILE $CADDY_FILE.new ---"
      diff -u "$CADDY_FILE" "$src/$CADDY_FILE" | _say_stdin || true
      local rp_diff
      # Deliberately NOT `grep -n`: prefixing with a LINE NUMBER makes every reverse_proxy
      # line "differ" the moment an earlier line shifts the numbering (e.g. the operator's
      # own customisation adds a line above it) -- diffing on bare content only shows lines
      # whose TEXT actually changed.
      rp_diff="$(diff <(grep 'reverse_proxy' "$CADDY_FILE") <(grep 'reverse_proxy' "$src/$CADDY_FILE") 2>/dev/null || true)"
      if [[ -n "$rp_diff" ]]; then
        say "--- routing (reverse_proxy) lines that changed -- these are what to merge into your customisation ---"
        say "$rp_diff"
      fi
    fi
    die "Caddyfile customisation detected. Merge the changes above ($CADDY_FILE.new) into your $CADDY_FILE by hand, then re-run ./collhive.sh update -- or, once reviewed, re-run with --accept-caddyfile to install $CADDY_FILE.new directly and record it as the new baseline. Nothing else was changed."
  fi

  run "cp $COMPOSE_FILE $COMPOSE_FILE.bak.$STAMP" -- cp "$COMPOSE_FILE" "$COMPOSE_FILE.bak.$STAMP"
  run "mv $src/$COMPOSE_FILE $COMPOSE_FILE" -- mv "$src/$COMPOSE_FILE" "$COMPOSE_FILE"
  run "cp $CADDY_FILE $CADDY_FILE.bak.$STAMP" -- cp "$CADDY_FILE" "$CADDY_FILE.bak.$STAMP"
  # Written IN PLACE (cat >, not mv): docker-compose.prod.yml bind-mounts this file
  # into the caddy container. A `mv` from $TMP_DIR (usually a different filesystem) swaps
  # the destination's INODE rather than editing it, and a running container's bind mount
  # keeps following the OLD, now-unlinked inode until the container is recreated -- so a
  # plain `mv` here can leave Caddy silently serving the previous Caddyfile forever. `cat >`
  # truncates and rewrites the SAME inode, which a bind mount sees immediately; Caddy still
  # needs telling to re-read it, though -- see apply_caddyfile_reload, called from main()
  # after the stack is back up.
  run "write the new $CADDY_FILE in place (cat >, preserving the inode Caddy's bind mount is attached to)" -- _write_caddyfile_in_place "$src/$CADDY_FILE"
  run "cp $CADDY_FILE $CADDYFILE_SIDECAR" -- cp "$CADDY_FILE" "$CADDYFILE_SIDECAR"

  if [[ -f "$src/$ENV_EXAMPLE" ]] && ! $NEW_SETTINGS_OFFERED; then
    warn_new_env_keys "$src/$ENV_EXAMPLE"
  fi
}

_write_caddyfile_in_place() {
  cat "$1" > "$CADDY_FILE"
}

# --- Pull, restart, wait for health ----------------------------------------------------------

# Returns failure (never lets a pull/up failure fall through silently) so main() can
# route it through the SAME log-tail + rollback-block failure handler as a health-check
# failure, instead of `set -e` just killing the script mid-upgrade with no guidance.
do_pull_and_up() {
  local started_label="${1:-Started the new version}"
  if [[ -n "$ASSETS_DIR" ]]; then
    log "--assets-dir set: images are assumed already present locally (offline/CI) -- skipping 'docker compose pull'."
    step_skip "Did not pull images (--assets-dir: they are taken as already present)"
  else
    step_begin "Pulling the new images"
    run "docker compose -f $COMPOSE_FILE pull" -- _with_progress compose pull || return 1
    step_ok "Pulled the new images"
  fi
  # The attachments folder's owner was checked and fixed before anything was downloaded or
  # swapped (ensure_blob_dir_ownership_or_stop), so this step cannot fail on it.
  step_begin "Starting the new version"
  run "docker compose -f $COMPOSE_FILE up -d --remove-orphans" -- _with_progress compose up -d --remove-orphans || return 1
  run "verify the services of the enabled compose profiles (COMPOSE_PROFILES) are running" -- verify_profile_services || return 1
  step_ok "$started_label"
}

caddy_in_compose() {
  command -v docker >/dev/null 2>&1 || return 1
  # Capture, then match -- see postgres_in_compose()'s own comment for why. caddy is defined LAST in the shipped compose file, which happened to
  # make this specific call luckier in practice (grep must read every earlier line before
  # it can match, so the producer is usually done by the time grep -q would exit) -- but
  # "usually" is exactly the kind of load/ordering-dependent luck this fix removes.
  local services
  services=$(compose config --services 2>/dev/null) || return 1
  grep -qx caddy <<<"$services"
}

# Applies the just-installed Caddyfile. install_assets writes it in place specifically
# so the running container's bind mount stays valid (see the comment there) -- but Caddy
# doesn't watch the file for changes on its own, so it still needs telling. `caddy reload`
# is the lighter of the two options docker-compose.prod.yml's own topology supports (no
# container restart, Caddy's own supported mechanism for exactly this) over
# `--force-recreate caddy`. Skips gracefully, not fatally, when this deployment has no
# caddy service at all (e.g. "Replacing Caddy with an existing ingress" in DEPLOYMENT.md).
apply_caddyfile_reload() {
  if $DRY_RUN; then
    dryrun_note "docker compose -f $COMPOSE_FILE exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile  # skipped if this deployment has no running caddy service"
    return 0
  fi
  if ! caddy_in_compose; then
    return 0
  fi
  local cid
  cid=$(compose ps -q caddy 2>/dev/null || true)
  if [[ -z "$cid" ]]; then
    log "caddy is defined in $COMPOSE_FILE but wasn't running before this update -- the 'docker compose up' above starts it fresh with the new Caddyfile already in place, so no reload is needed."
    return 0
  fi
  if compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile; then
    log "Caddy reloaded the new Caddyfile."
  else
    warn "'caddy reload' failed -- Caddy may still be serving the OLD Caddyfile. Restart it by hand: docker compose -f $COMPOSE_FILE restart caddy" \
      "'caddy reload' failed -- Caddy may still be serving the OLD Caddyfile. Restart it by hand: docker compose -f $COMPOSE_FILE restart caddy"
  fi
}

# Is caddy actually RUNNING (not restarting/exited) right now? A crash-looping Caddy
# (DOMAIN == ADMIN_DOMAIN -- "ambiguous site definition"; or something else already holding
# 80/443) is invisible to wait_for_health above, since the backend has no dependency on
# Caddy and answers its own healthcheck regardless. Same "empty means not running" reading
# as backend_container_state()/postgres_container_state() above -- real `docker compose ps
# --format ...` (no `-a`) prints nothing for a container that isn't currently up.
caddy_container_state() {
  command -v docker >/dev/null 2>&1 || { printf ''; return; }
  [[ -f "$COMPOSE_FILE" ]] || { printf ''; return; }
  compose ps --format '{{.State}}' caddy 2>/dev/null | head -n1 || true
}

# Caddy's state BEFORE this update touches anything -- read with
# `-a`/`--all`, UNLIKE caddy_container_state() above, specifically so "never existed at all"
# (a genuinely NEW caddy service -- `-a` shows nothing either) can be told apart from
# "exists, but isn't running" (the operator deliberately stopped it, e.g. `docker compose
# stop caddy`, before running this script -- `-a` shows its real last state, e.g. "exited").
# check_caddy_after_up() uses this distinction to decide whether the post-update gate below
# applies at all: a caddy the operator had already taken down on purpose shouldn't make the
# WHOLE update fail just because it's still down afterward, but a caddy that's either
# already running OR brand new must still come up clean.
caddy_container_state_before_update() {
  command -v docker >/dev/null 2>&1 || { printf ''; return; }
  [[ -f "$COMPOSE_FILE" ]] || { printf ''; return; }
  compose ps -a --format '{{.State}}' caddy 2>/dev/null | head -n1 || true
}

# Polls caddy_container_state() for up to CADDY_HEALTH_MAX_SECONDS (default 30 -- much
# shorter than the backend's own health window: by the time wait_for_health has returned,
# caddy (started by the SAME `docker compose up -d` call) has had that whole window to come
# up too, so this only needs to cover the tail of its own, much faster, startup). Both
# constants overridable via env purely so scripts/test-update-sh.sh can shrink the window; a
# real deployment never needs to set either. Uses $SECONDS (bash's own wall-clock counter,
# running since the WHOLE script started) for the deadline itself -- not a manually
# incremented counter, which drifts short of real elapsed time the moment one iteration
# (the `docker compose ps` call itself) takes non-trivial wall time -- while
# still logging elapsed/total relative to THIS function's own start, same shape as before.
CADDY_HEALTH_MAX_SECONDS="${CADDY_HEALTH_MAX_SECONDS:-30}"
CADDY_HEALTH_POLL_INTERVAL_SECONDS="${CADDY_HEALTH_POLL_INTERVAL_SECONDS:-2}"
_require_positive_interval "CADDY_HEALTH_POLL_INTERVAL_SECONDS" "$CADDY_HEALTH_POLL_INTERVAL_SECONDS"

wait_for_caddy_running() {
  local start=$SECONDS deadline=$((SECONDS + CADDY_HEALTH_MAX_SECONDS)) state
  while ((SECONDS < deadline)); do
    state=$(caddy_container_state)
    log "[$((SECONDS - start))s/${CADDY_HEALTH_MAX_SECONDS}s] caddy state: ${state:-<none>}"
    [[ "$state" == "running" ]] && return 0
    step_tick
    sleep "$CADDY_HEALTH_POLL_INTERVAL_SECONDS"
  done
  return 1
}

# Called from main() right after the backend reports healthy, with caddy's OWN
# pre-update state (from caddy_container_state_before_update(), read during preflight).
# Skips gracefully, not fatally, when this deployment has no caddy
# service at all -- same convention as apply_caddyfile_reload()/probe_via_caddy() above.
# ALSO skips -- logging why -- when caddy demonstrably existed but was NOT running before
# this update even started: that's the operator having deliberately taken it down, and this
# update is not the place to second-guess that. Otherwise (already running, OR genuinely new
# -- never existed before) the gate applies: on a genuine failure, prints caddy's own last
# 30 log lines and the two most likely causes, then returns failure -- main() routes that
# through handle_failure(), the SAME rollback-block path a pull/up or backend-health failure
# takes (this "counts as" a health failure, not a separate, easy-to-miss
# warning).
check_caddy_after_up() {
  local caddy_state_before="$1"
  if $DRY_RUN; then
    dryrun_note "docker compose ps --format '{{.State}}' caddy  -- polled every ${CADDY_HEALTH_POLL_INTERVAL_SECONDS}s for up to ${CADDY_HEALTH_MAX_SECONDS}s; skipped if this deployment has no caddy service, or if caddy was already stopped (deliberately) before this update; on failure, prints the last 20 warnings or errors of caddy's log"
    return 0
  fi
  caddy_in_compose || return 0
  if [[ -n "$caddy_state_before" && "$caddy_state_before" != "running" ]]; then
    warn "Caddy was not running before this update (state: $caddy_state_before); not checking it afterwards." \
      "caddy was not running before this update started (state: $caddy_state_before) -- treating that as deliberate and skipping the post-update running check."
    return 0
  fi
  wait_for_caddy_running && return 0
  say_err "Caddy is not running. Likely causes: (1) DOMAIN and ADMIN_DOMAIN resolve to the SAME hostname -- Caddy logs \"ambiguous site definition\" and refuses to start; (2) something else on this host already has port 80 or 443 bound."
  return 1
}

# Best-effort verification that both hostnames are actually reachable THROUGH Caddy after
# the upgrade -- NOT fatal by default: the failure modes
# below are common and don't mean the upgrade itself failed -- no NAT hairpinning (the
# default on most cloud hosts when DOMAIN resolves to a public/elastic IP -- the instance
# often can't reach itself on it), split-horizon/internal DNS resolving the hostname
# differently here than for real clients, curl simply not being installed, or a transient
# network blip. Pass --strict-probe to make a failed probe fail the whole update (and roll
# back) instead of just warning. Skips entirely (not even a warning) when this deployment
# has no caddy service (caller checks caddy_in_compose first) or DOMAIN/ADMIN_DOMAIN aren't
# set in .env (a non-default topology -- see "Replacing Caddy with an existing ingress").
probe_via_caddy() {
  local domain admin_domain public_url environment scheme
  domain=$(read_env_var DOMAIN)
  admin_domain=$(read_env_var ADMIN_DOMAIN)
  public_url=$(read_env_var PUBLIC_URL)
  environment=$(read_env_var ENVIRONMENT)

  if [[ -z "$domain" || -z "$admin_domain" ]]; then
    log "DOMAIN/ADMIN_DOMAIN not set in .env -- skipping the through-Caddy reachability probe."
    return 0
  fi

  if ! command -v curl >/dev/null 2>&1; then
    warn "curl is not installed, so the check that the hostnames answer through Caddy was skipped." \
      "curl not found on PATH -- skipping the through-Caddy reachability probe (advisory only; pass --strict-probe if a missing curl should fail the update)."
    return 1
  fi

  scheme="https"
  [[ "$public_url" == http://* ]] && scheme="http"
  local curl_extra=()
  if [[ "$scheme" == "https" && "$environment" != "production" && "$environment" != "prod" ]]; then
    # Caddy's own local CA ("tls internal", the "Internal / no public DNS" recipe's Local
    # CA option) -- curl won't trust it without -k. That recipe's plain-HTTP sub-option
    # never reaches this branch at all (scheme is "http" there, not "https").
    curl_extra+=(-k)
  fi

  local host ok=true
  for host in "$domain" "$admin_domain"; do
    if $DRY_RUN; then
      dryrun_note "curl -fsS ${curl_extra[*]:-} -o /dev/null $scheme://$host/"
      continue
    fi
    if curl -fsS "${curl_extra[@]}" -o /dev/null "$scheme://$host/" 2>/dev/null; then
      log "Reachable through Caddy: $scheme://$host/"
    else
      warn "Could not reach $scheme://$host/ through Caddy from this host. Often harmless (no route to its own public name); --strict-probe makes it fatal." \
        "could not reach $scheme://$host/ through Caddy after the update. This is often benign, not a real failure -- likely causes: this host can't reach its own public hostname (no NAT hairpinning for $host from here, common on cloud hosts), split-horizon/internal DNS resolving $host differently than real clients will, or a transient network blip. Verify from a real client if you're unsure. Not treated as a failure by default; pass --strict-probe to make this fatal."
      ok=false
    fi
  done
  if $ok && ! $DRY_RUN; then
    say "  $SYM_OK Reachable at $scheme://$domain and $scheme://$admin_domain"
  fi
  $ok
}

# The backend publishes no port (docker-compose.prod.yml's file header) -- reached the same
# way its own healthcheck reaches it, from inside the container. GET /api/health can return
# HTTP 200 with {"status":"degraded",...} when the database ping fails
# (backend/api/health.py), so this parses the body and requires status=="ok", not just a
# successful request. It asks for ?probe=liveness (database + bus only): the upgrade gate
# must not wait on, or fail for, the chat_runner check (no runner alive / a waiting queue),
# which is informational for the container.
backend_health_status() {
  compose exec -T backend python -c \
    "import json,urllib.request; print(json.load(urllib.request.urlopen('http://127.0.0.1:8000/api/health?probe=liveness', timeout=3))['status'])" \
    2>/dev/null
}

backend_log_shows_migration_in_progress() {
  # Capture, then match -- see postgres_in_compose()'s own comment for why. This one fails in the DANGEROUS direction: an early "alembic" line in
  # the 20-line tail -> grep -q exits -> SIGPIPE -> pipeline reports failure -> this
  # function wrongly says "no migration in progress" -> wait_for_health does NOT extend the
  # window, which is the one case the extension mechanism exists for.
  local tail
  tail=$(compose logs --no-color --tail=20 backend 2>/dev/null) || return 1
  grep -qi 'alembic' <<<"$tail"
}

# Time-based, not attempt-based: HEALTH_MAX_SECONDS (default
# 600 = 10 minutes) is the normal window, but if the backend's own log tail still shows an
# alembic migration running as that window closes, the deadline EXTENDS (by another
# HEALTH_MAX_SECONDS each time, up to HEALTH_ABSOLUTE_MAX_SECONDS total) rather than
# aborting a genuinely-still-working migration. All three are overridable via env purely so
# scripts/test-update-sh.sh can exercise this without a real multi-minute wait -- a real
# deployment never needs to set any of them. The backend entrypoint runs `alembic upgrade
# head` before binding a port (backend/docker-entrypoint.sh), so a REFUSED MIGRATION (e.g.
# 0099's persona-name collision guard -- see DEPLOYMENT.md) means `exec` above keeps failing
# ("unreachable") for the whole window rather than ever seeing "degraded" -- the failure
# branch in main() then prints the container's own log tail, which carries the migration's
# RuntimeError verbatim.
HEALTH_MAX_SECONDS="${HEALTH_MAX_SECONDS:-600}"
HEALTH_POLL_INTERVAL_SECONDS="${HEALTH_POLL_INTERVAL_SECONDS:-2}"
HEALTH_ABSOLUTE_MAX_SECONDS="${HEALTH_ABSOLUTE_MAX_SECONDS:-3600}"
_require_positive_interval "HEALTH_POLL_INTERVAL_SECONDS" "$HEALTH_POLL_INTERVAL_SECONDS"

# Deadline (and its extension) are $SECONDS-based, not a manually
# incremented counter that assumes every iteration takes exactly
# HEALTH_POLL_INTERVAL_SECONDS -- the `docker compose exec` health probe itself can take
# real wall time, and a counter that ignores that drifts SHORT of the real deadline (more
# polls than the window actually allows). $SECONDS is bash's own wall-clock counter, running
# since the WHOLE script started, so `start` below captures where it stood on entry and
# every logged elapsed/total figure stays relative to THAT, unchanged from before.
wait_for_health() {
  if $DRY_RUN; then
    dryrun_note "docker compose exec -T backend python -c '...GET /api/health...'  # polled every ${HEALTH_POLL_INTERVAL_SECONDS}s for up to ${HEALTH_MAX_SECONDS}s, extended (up to ${HEALTH_ABSOLUTE_MAX_SECONDS}s total) for as long as the backend's own log keeps showing an alembic migration in progress"
    return 0
  fi

  step_begin "Waiting for the backend to become healthy"
  local status start=$SECONDS deadline=$((SECONDS + HEALTH_MAX_SECONDS)) absolute_deadline=$((SECONDS + HEALTH_ABSOLUTE_MAX_SECONDS))
  # Two nested loops, not one with a pre-emptive "about to hit the deadline" check: the old pre-emptive check compared HEALTH_POLL_INTERVAL_SECONDS against
  # the deadline inside bash's integer-only `(( ))`, which errors out the moment that
  # interval is fractional (scripts/test-update-sh.sh now uses 0.05s so a "healthy"
  # scenario's success never depends on wall-clock speed). The interval is now used ONLY as
  # a `sleep` argument (a plain string, fractional or not) -- the extend decision is made
  # exactly once, right when the inner loop's own deadline is actually reached, which is
  # both simpler and equally correct: either way, the decision is "would extending help,
  # RIGHT NOW that we've hit the wall".
  while true; do
    while ((SECONDS < deadline)); do
      status=$(backend_health_status || echo "unreachable")
      log "[$((SECONDS - start))s/$((deadline - start))s] backend health: $status"
      if [[ "$status" == "ok" ]]; then
        step_ok "Backend healthy"
        return 0
      fi
      step_tick
      sleep "$HEALTH_POLL_INTERVAL_SECONDS"
    done
    if ((deadline < absolute_deadline)) && backend_log_shows_migration_in_progress; then
      deadline=$((deadline + HEALTH_MAX_SECONDS))
      ((deadline > absolute_deadline)) && deadline=$absolute_deadline
      log "Backend log shows a migration still in progress -- extending the health window to $((deadline - start))s."
      continue
    fi
    return 1
  done
}

# How many lines of a service's log the failure report shows, and how many it reads to find them.
LOG_EXCERPT_LINES=20
LOG_EXCERPT_READ_LINES=500

# The warnings and errors out of a service's recent log, not its access log: the last
# $LOG_EXCERPT_LINES lines that are WARNING, ERROR or CRITICAL. The backend (and Caddy) log
# JSON with a `level` field, read with jq; a line that is not JSON (a migration's traceback)
# is kept when it mentions a warning, error or exception. Without jq, or with a log that has
# no JSON line at all, the plain last lines are shown instead. A setup link is never shown.
# $1 = the compose service.
print_log_excerpt() {
  local svc="$1" raw plain json_count found
  if $DRY_RUN; then
    dryrun_note "docker compose logs --no-color --tail=$LOG_EXCERPT_READ_LINES $svc  # the last $LOG_EXCERPT_LINES warnings or errors are shown"
    return 0
  fi
  raw=$(compose logs --no-color --tail="$LOG_EXCERPT_READ_LINES" "$svc" 2>&1 || true)
  # The log file keeps the tail an operator would have been shown before.
  log "last 100 lines of the $svc log:"
  _detail "$(printf '%s\n' "$raw" | tail -n 100 | _scrub_secrets)"
  plain=$(printf '%s\n' "$raw" | sed -E 's/^[A-Za-z0-9_.-]+[[:space:]]+\| //' | _scrub_secrets)
  found=""
  if command -v jq >/dev/null 2>&1; then
    json_count=$(printf '%s\n' "$plain" | jq -R 'try (fromjson | select(type == "object")) catch empty' 2>/dev/null | grep -c '^{' || true)
    found=$(printf '%s\n' "$plain" | jq -R -r '
      (try fromjson catch null) as $j
      | if ($j | type) == "object" then
          ((($j.level // "") | tostring | ascii_upcase) as $l
           | if ($l == "WARNING" or $l == "WARN" or $l == "ERROR" or $l == "CRITICAL" or $l == "FATAL")
             then "\($j.ts // $j.time // "") \($l) \($j.logger // ""): \($j.msg // $j.message // "")"
             else empty end)
        elif test("warning|error|critical|exception|traceback"; "i") then .
        else empty end' 2>/dev/null | tail -n "$LOG_EXCERPT_LINES" | cut -c1-300 || true)
    if [[ -z "$found" && "${json_count:-0}" -gt 0 ]]; then
      say "  The $svc log has no warnings or errors in its last $LOG_EXCERPT_READ_LINES lines."
      return 0
    fi
  fi
  if [[ -z "$found" ]]; then
    found=$(printf '%s\n' "$plain" | tail -n "$LOG_EXCERPT_LINES" | cut -c1-300)
    [[ -z "$found" ]] || say "  The last $LOG_EXCERPT_LINES lines of the $svc log:"
  else
    say "  The last warnings and errors from the $svc log:"
  fi
  if [[ -n "$found" ]]; then say "$(printf '%s\n' "$found" | sed 's/^/    /')"; fi
}

# A one-time setup link is a credential: its token never reaches the terminal or the log.
_scrub_secrets() {
  sed -E 's#(/setup/)[A-Za-z0-9_-]+#\1<hidden>#g'
}

# After the stack has been changed: the reason, the log excerpt of $2 (default backend), the
# rollback block, and -- as the last line, from the exit handler -- where the log file is. The
# ONE place a post-change failure ends up, so nothing after install_assets can fail silently.
handle_failure() {
  local reason="$1" svc="${2:-backend}"
  step_fail
  say_err "$reason"
  print_log_excerpt "$svc"
  print_rollback | _say_stdin
  exit 1
}

# Ordering: down everything first (so a broken new backend isn't churning while we
# restore config), THEN restore the old compose/Caddyfile, THEN bring postgres up alone to
# pg_restore into it, THEN bring the rest up under the restored (old) images -- restoring
# files while the failed new version is still running risks it retrying against
# half-reverted config; restoring the data before the old images are back up risks the OLD
# backend racing a migration against a database still mid-restore. `down --remove-orphans`
# too: on a rename release (shaped), the OLD compose file being restored may define
# services under different names than what's currently running, and a plain `down` only
# stops what ITS OWN file defines.
print_rollback() {
  # This recipe is advice for a HUMAN to type by hand (or paste), not another compose()
  # call this script makes itself -- so it needs the real, literal -f flag(s) spelled out
  # here rather than relying on the compose() function (which won't exist in their shell).
  # Same conditional as compose() itself: include the override file's own
  # -f if one is sitting next to $COMPOSE_FILE, so this recipe matches what the script
  # itself has been running against the whole time.
  local compose_f=(-f "$COMPOSE_FILE")
  [[ -f "$COMPOSE_OVERRIDE_FILE" ]] && compose_f+=(-f "$COMPOSE_OVERRIDE_FILE")
  cat <<EOF

--------------------------------------------------------------------------------
UPDATE FAILED. To roll back:

  docker compose ${compose_f[*]} down --remove-orphans
  mv $COMPOSE_FILE.bak.$STAMP $COMPOSE_FILE
  mv $CADDY_FILE.bak.$STAMP $CADDY_FILE
EOF
  if [[ -n "$BACKUP_DIR" ]]; then
    if $POSTGRES_STARTED_FOR_BACKUP; then
      cat <<EOF
  # postgres was left running after this script started it for the pre-update backup (the
  # stack was stopped when the update began) -- but the 'down --remove-orphans'
  # step above already stops it again, so by the time you reach the line below, postgres
  # is down and this command does real work; it is not a no-op to skip.
EOF
    fi
    cat <<EOF
  docker compose ${compose_f[*]} up -d postgres
  # Wait for postgres to report healthy, then restore the pre-update dump. The keys must
  # already be the SAME PGCRYPTO_KEY and MESSAGE_ENCRYPTION_KEY that were in .env when the
  # dump was taken (see DEPLOYMENT.md "Restoring a dump") -- put them back in .env FIRST if
  # you changed them:
  docker compose ${compose_f[*]} exec -T postgres sh -c 'pg_restore -U "\$POSTGRES_USER" -d "\$POSTGRES_DB" --clean --if-exists' < $BACKUP_DIR/collhive.dump
EOF
  fi
  cat <<EOF
  docker compose ${compose_f[*]} up -d --remove-orphans
EOF
  if [[ -z "$BACKUP_DIR" ]]; then
    cat <<EOF

No pre-update dump was taken (--no-backup), so a schema-changing migration cannot be undone
this way -- restore from your own most recent backup instead (see DEPLOYMENT.md "Backups").
EOF
  fi
  echo "--------------------------------------------------------------------------------"
}

# Replaces collhive.sh (this script) with the copy just downloaded/copied, last, only once
# everything else has succeeded. If its real path isn't writable, the new copy is saved beside
# it as collhive.sh.new instead of being lost when $src is cleaned up. A release that carries no
# collhive.sh (an old one, reached with --allow-downgrade) leaves this script alone. It also
# removes the retired update.sh from the install folder, if one is still there.
self_update() {
  local src="$1" self_path self_dir
  self_path=$(readlink -f "$0" 2>/dev/null || realpath "$0" 2>/dev/null || echo "$0")
  self_dir=$(dirname "$self_path")

  if $DRY_RUN; then
    dryrun_note "mv $src/collhive.sh $self_path  # (falls back to ./collhive.sh.new next to it if $self_path isn't writable)"
    dryrun_note "rm update.sh  # only if one is still in this folder: it is retired"
    return
  fi

  if [[ -f "$src/collhive.sh" ]]; then
    _replace_script "$src/collhive.sh" "$self_path" collhive.sh
  fi
  remove_retired_update_sh "$self_dir"
}

# update.sh was retired: it only ran `collhive.sh update`. An old install still has one.
remove_retired_update_sh() {
  local dir f removed=false
  for dir in "$@" "."; do
    f="$dir/update.sh"
    if [[ -f "$f" ]] && rm -f "$f" 2>/dev/null; then removed=true; fi
  done
  if $removed; then say "  Removed update.sh: it is retired; use ./collhive.sh update"; fi
}

# $1 = the new copy, $2 = where it goes, $3 = its name (for the messages).
_replace_script() {
  local new="$1" dest="$2" name="$3"
  if mv "$new" "$dest" 2>/dev/null; then
    chmod +x "$dest" 2>/dev/null || true
    log "$name replaced with the v${TARGET_VERSION} release copy at $dest"
  elif cp "$new" "./$name.new" 2>/dev/null; then
    warn "Could not replace $dest (not writable?). The new version was saved to $(pwd)/$name.new -- review it, then: mv $name.new $name && chmod +x $name" \
      "Could not replace $dest (not writable?). The new version was saved to $(pwd)/$name.new -- review it, then 'mv $name.new $name && chmod +x $name'."
  else
    warn "Could not replace $dest, and could not save the new copy either. Re-download $name from the release page."
  fi
}

cmd_update() {
  parse_update_args "$@"

  [[ -f "$COMPOSE_FILE" ]] || die "$COMPOSE_FILE not found in $(pwd) -- run this from the deployment directory (where .env, $COMPOSE_FILE, and $CADDY_FILE live)."
  [[ -f .env ]] || die ".env not found in $(pwd) -- run this from the deployment directory."
  [[ -f "$CADDY_FILE" ]] || die "$CADDY_FILE not found in $(pwd) -- run this from the deployment directory."

  if $DRY_RUN; then
    dryrun_note "command -v docker && docker compose version"
  else
    command -v docker >/dev/null 2>&1 || die "docker not found on PATH."
    docker compose version >/dev/null 2>&1 || die "'docker compose' (the Compose plugin) is not available."
  fi

  # A bare `docker compose up` auto-merges a sibling docker-compose.override.yml --
  # this script's own explicit `-f "$COMPOSE_FILE"` (via compose() above) would otherwise
  # silently suppress that merge entirely. Purely informational -- compose() itself decides
  # whether to add the override file's own -f on every call, this just tells the operator it
  # noticed.
  if [[ -f "$COMPOSE_OVERRIDE_FILE" ]]; then
    log "$COMPOSE_OVERRIDE_FILE found next to $COMPOSE_FILE -- every compose call below also passes -f $COMPOSE_OVERRIDE_FILE, same as a bare 'docker compose up' would."
  fi

  # DOMAIN == ADMIN_DOMAIN (case-insensitively) makes the generated
  # Caddyfile define the SAME site block twice -- Caddy refuses to adapt it ("ambiguous
  # site definition: <host>") and Docker restarts it forever, while every other container
  # (and this script's own backend-only health check below) reports fine. Two independent
  # halves: (1) EMPTINESS only matters when Caddy is actually part of this deployment -- a
  # caddy-less "Replacing Caddy with an existing ingress" topology (DEPLOYMENT.md) may
  # legitimately leave one or both unset, so that half is gated on caddy_in_compose()
  # (which needs docker, hence running this AFTER the docker-present check above). (2)
  # EQUALITY runs whenever BOTH happen to be set, regardless of topology -- two hostnames
  # that are set at all must never be the same value, Caddy or not. Compared case-
  # insensitively; either value carrying a scheme or a port (anything but a bare hostname
  # -- `://` or a colon aren't valid in one) is ITSELF a preflight error, not silently
  # normalised away.
  local domain admin_domain
  domain=$(read_env_var DOMAIN)
  admin_domain=$(read_env_var ADMIN_DOMAIN)
  if caddy_in_compose; then
    if [[ -z "$domain" || -z "$admin_domain" ]]; then
      die "DOMAIN and ADMIN_DOMAIN must both be set in .env when caddy is part of this deployment (e.g. chat.example.com and admin.example.com)."
    fi
  fi
  if [[ -n "$domain" && -n "$admin_domain" ]]; then
    local bare_hostname_re='^[A-Za-z0-9.-]+$'
    if [[ ! "$domain" =~ $bare_hostname_re || ! "$admin_domain" =~ $bare_hostname_re ]]; then
      die "DOMAIN and ADMIN_DOMAIN must be bare hostnames only -- no scheme, no port (got DOMAIN='$domain', ADMIN_DOMAIN='$admin_domain'; e.g. chat.example.com, not https://chat.example.com or chat.example.com:8443)."
    fi
    # Normalise before comparing (s): lowercased via `tr`, not
    # bash 4+'s `${var,,}` -- this script's shebang doesn't claim bash >= 4, and `${var,,}`
    # is a PARSE error on bash 3.2 (macOS's shipped /bin/bash), which would kill the whole
    # script before it printed anything, on exactly the platform least likely to run
    # `docker compose` locally but most likely to run this script BY HAND to inspect one.
    # A trailing root-zone dot ("chat.example.com.") is also stripped -- DNS treats it as
    # the SAME name as "chat.example.com", so without this an operator who wrote one with
    # a trailing dot and the other without would sail past this exact check.
    local domain_norm admin_domain_norm
    domain_norm=$(printf '%s' "${domain%.}" | tr '[:upper:]' '[:lower:]')
    admin_domain_norm=$(printf '%s' "${admin_domain%.}" | tr '[:upper:]' '[:lower:]')
    if [[ "$domain_norm" == "$admin_domain_norm" ]]; then
      die "DOMAIN and ADMIN_DOMAIN must be two different hostnames pointing at this host (e.g. chat.example.com and admin.example.com)."
    fi
  fi

  # Created unconditionally, before anything that could need it -- including the API
  # response files version resolution writes, not just fetch_assets/install_assets below.
  TMP_DIR=$(mktemp -d)
  trap '_update_exit' EXIT
  STAMP="$(date +%Y%m%d-%H%M%S)"
  DISCARD_BEFORE_CHANGE=true

  # From here on the run has a log file (not in a dry run, which touches nothing): the full
  # output goes there, the terminal shows one line per step.
  if ! $DRY_RUN; then
    if ! $VERBOSE; then QUIET=true; fi
    _log_open update "."
  fi

  # Fail before any backup when GitHub will be needed but curl/jq are missing.
  if [[ -z "$ASSETS_DIR" ]] && ! $DRY_RUN; then require_curl_jq; fi

  if [[ -n "$ASSETS_DIR" ]]; then
    log "--assets-dir=$ASSETS_DIR set: skipping GitHub entirely."
  fi

  resolve_version

  local current target_display backend_state postgres_state caddy_state_before
  current="$(current_version)"
  target_display="${TARGET_VERSION:-<resolved at update time>}"
  backend_state="$(backend_container_state)"
  # Preflight: recorded here (not re-read inside do_backup) so "is postgres running"
  # is answered once, up front, same as backend_state above.
  postgres_state="$(postgres_container_state)"
  # Preflight: caddy's state BEFORE this update touches anything -- read with `-a`
  # (see caddy_container_state_before_update()'s own comment) so check_caddy_after_up() can
  # tell "already running" / "genuinely new" apart from "deliberately stopped already".
  caddy_state_before="$(caddy_container_state_before_update)"

  if [[ -n "$TARGET_VERSION" && "$current" == "$TARGET_VERSION" && "$backend_state" == "running" ]] && ! $FORCE; then
    say "Already on $TARGET_VERSION -- nothing to do (pass --force to reinstall anyway)."
    LOG_DISCARD=true
    exit 0
  fi

  # Interactive mode: stdin and stdout are both terminals, and neither --yes nor --dry-run
  # is given -- whatever release is targeted. Anything else (cron, CI, a pipe) runs exactly
  # as it always did, with no question asked.
  local interactive=false
  if ! $YES && ! $DRY_RUN && [[ -t 0 && -t 3 ]]; then interactive=true; fi
  if $interactive; then read_release_notes; fi

  print_update_header "$current" "$target_display" "$RELEASE_SUMMARY"
  if [[ -n "$backend_state" && "$backend_state" != "running" ]]; then
    warn "The backend container is '$backend_state', not running. It may be crash-looping." \
      "the backend container's state is '$backend_state', not 'running' -- it may be crash-looping (e.g. behind a previously refused migration). Not treating this deployment as already up to date."
  fi

  if [[ -n "$TARGET_VERSION" ]]; then
    if looks_like_semver "$current" && looks_like_semver "$TARGET_VERSION"; then
      if semver_lt "$TARGET_VERSION" "$current"; then
        if ! $ALLOW_DOWNGRADE; then
          die "Target $TARGET_VERSION is OLDER than the currently-installed $current -- refusing a downgrade. Migrations only ever run forward (there is no schema-downgrade path this script can drive), so installing an older backend against an already-migrated-forward database is very likely to break at startup. Pass --allow-downgrade if you really mean this -- you may also need to restore a pre-upgrade database dump separately; see DEPLOYMENT.md 'Restoring a dump'."
        fi
        warn "Installing $TARGET_VERSION over the newer $current (--allow-downgrade). The database schema is NOT rolled back." \
          "--allow-downgrade: installing $TARGET_VERSION over the newer $current anyway. This does NOT roll back the database schema -- if anything between $TARGET_VERSION and $current added a migration, restore a pre-upgrade dump yourself first if you need that too."
      fi
    elif [[ "$current" != "<unknown>" ]]; then
      log "Skipping the downgrade guard: '$current' or '$target_display' isn't a plain X.Y.Z version, so the two can't be compared."
    fi
  fi

  if $interactive; then confirm_update; fi

  # Everything that can fail without changing anything comes first: the attachments folder's
  # owner (it may need sudo), then the release files. Only then is the stack touched.
  ensure_blob_dir_ownership_or_stop

  if $interactive; then
    # The new settings come from the target's env.example, so its files are fetched (and
    # checked) now, still before anything is changed.
    fetch_release_files
    ASSETS_PREFETCHED=true
    if [[ -f "$TMP_DIR/$ENV_EXAMPLE" ]]; then
      offer_new_settings "$TMP_DIR/$ENV_EXAMPLE"
    fi
  fi

  # From here on files are written, so the log is kept whatever happens.
  UPDATE_CHANGED=true
  if $NO_BACKUP; then
    log "--no-backup: skipping the pre-update dump."
    step_skip "Skipped the database backup (--no-backup)"
  else
    do_backup "$postgres_state"
  fi

  if ! $ASSETS_PREFETCHED; then
    fetch_release_files
  fi
  install_assets "$TMP_DIR"

  if ! do_pull_and_up; then
    handle_failure "docker compose pull/up failed -- the output below is what the backend logged, then how to roll back."
  fi

  apply_caddyfile_reload

  if ! wait_for_health; then
    handle_failure "The backend did not become healthy after the update."
  fi

  if ! check_caddy_after_up "$caddy_state_before"; then
    handle_failure "caddy did not report running after the update." caddy
  fi

  if caddy_in_compose; then
    if ! probe_via_caddy && $STRICT_PROBE; then
      handle_failure "The backend is healthy, but --strict-probe is set and one or more hostnames were not reachable through Caddy after the update -- see the warnings above."
    fi
  fi

  log "backend is healthy."
  report_unhealthy_services
  self_update "$TMP_DIR"
  if $DRY_RUN; then
    say "Dry run: nothing was changed."
    return 0
  fi
  say "CollHive $target_display is running."
  print_backup_reminders_once
}

# Downloads (or copies) and verifies the release's files as one step.
fetch_release_files() {
  step_begin "Downloading the release files"
  fetch_assets "$TMP_DIR"
  if [[ -n "$ASSETS_DIR" ]]; then
    step_ok "Took the release files from $ASSETS_DIR and verified them"
  else
    step_ok "Downloaded and verified the release files"
  fi
}

# After a healthy backend: one line per service that is not running and healthy -- nothing at
# all when they all are (no `docker compose ps` table).
report_unhealthy_services() {
  if $DRY_RUN; then
    dryrun_note "docker compose ps --format '{{.Service}}|{{.State}}|{{.Health}}'  # only a service that is not running and healthy is reported"
    return 0
  fi
  local svc state health
  while IFS='|' read -r svc state health; do
    [[ -n "$svc" && -n "$state" ]] || continue
    if [[ "$state" != "running" || "$health" == "unhealthy" || "$health" == "starting" ]]; then
      warn "Service $svc is $state${health:+ ($health)}."
    fi
  done < <(compose ps --format '{{.Service}}|{{.State}}|{{.Health}}' 2>/dev/null || true)
}

# The backup reminders (the keys the dump needs, the attachments folder it does not hold) are
# shown once per install, marked by a dotfile, instead of on every update.
REMINDERS_MARKER=".backup-reminders-shown"
print_backup_reminders_once() {
  if $NO_BACKUP || [[ -f "$REMINDERS_MARKER" ]]; then return 0; fi
  say "Backups: a dump only restores with the same PGCRYPTO_KEY and MESSAGE_ENCRYPTION_KEY that are in .env, and the attachments folder (data/blobs) is not in it."
  say "  Keep both somewhere other than this server (see DEPLOYMENT.md \"Backups\"). This note is shown once."
  : > "$REMINDERS_MARKER" 2>/dev/null || true
}

# The EXIT handler of `update`.
_update_exit() {
  local rc=$?
  [[ -z "$TMP_DIR" ]] || rm -rf "$TMP_DIR"
  _log_finish
  return "$rc"
}

# =============================================================================================
# collhive.sh install — the wizard for a fresh install of the default setup (bundled Postgres,
# Caddy with automatic HTTPS, optionally the sandbox runner). Linux only; it never installs
# Docker. Reuses update's run()/dry-run discipline, fetch_assets (checksums included),
# _ensure_blob_dir_ownership, do_pull_and_up, wait_for_health and check_caddy_after_up.
# =============================================================================================

# Test seam for the memory check (see above).
PROC_MEMINFO="${PROC_MEMINFO:-/proc/meminfo}"
DEFAULT_INSTALL_DIR="/opt/collhive"
DOCKER_INSTALL_URL="https://docs.docker.com/engine/install/"
COMPOSE_INSTALL_URL="https://docs.docker.com/compose/install/linux/"
# The sandbox runner's address inside the compose network, and the profile that starts it.
# `chat-runners` (dedicated chat runner containers) is not needed by the default setup: the
# backend always runs one chat runner in-process (.env.example, "Opt-in compose profiles").
SANDBOX_RUNNER_INTERNAL_URL="http://sandbox-runner:8100"
SANDBOX_COMPOSE_PROFILE="environments"
KEYS_FILE_NAME="collhive-keys.txt"
# How long to look for the setup link in the backend's log after it is healthy: the seed
# writes it at startup, before the backend answers, so the first look normally finds it.
SETUP_LINK_WAIT_SECONDS="${SETUP_LINK_WAIT_SECONDS:-30}"
SETUP_LINK_POLL_INTERVAL_SECONDS="${SETUP_LINK_POLL_INTERVAL_SECONDS:-2}"
_require_positive_interval "SETUP_LINK_POLL_INTERVAL_SECONDS" "$SETUP_LINK_POLL_INTERVAL_SECONDS"

# The answers. Each starts from the flag or environment variable of the same bare name.
# Not a generic INSTALL_DIR: a stray variable of that name in someone's environment must never pick
# the folder. COLLHIVE_INSTALL_DIR is the private seam for unattended runs.
INSTALL_DIR="${COLLHIVE_INSTALL_DIR:-}"
ANSWER_DOMAIN="${DOMAIN:-}"
ANSWER_ADMIN_DOMAIN="${ADMIN_DOMAIN:-}"
ANSWER_ACME_EMAIL="${ACME_EMAIL:-}"
ANSWER_ADMIN_EMAIL="${BOOTSTRAP_ADMIN_EMAIL:-}"
SANDBOX_ANSWER=""   # "" = not given, yes | no
NON_INTERACTIVE=false
ASSUME_YES=false
# The secrets: generated into these variables, then written to files only. Never printed,
# logged, or passed in another command's argv.
SECRET_MESSAGE_KEY=""
SECRET_PGCRYPTO_KEY=""
SECRET_WEB_SESSION_KEY=""
SECRET_POSTGRES_PASSWORD=""
SECRET_RUNNER_TOKEN=""
DOCKER_GID_VALUE=""
SAVE_KEYS_FILE=true
INSTALL_STACK_STARTED=false
INSTALL_DIR_CREATED=false

usage_install() {
  cat <<'EOF'
Usage: collhive.sh install [options]

Sets up a new CollHive deployment: checks this machine, asks where to install and a few
questions, writes .env, downloads the release's files, starts the stack and prints the
first admin's one-time setup link. Linux with Docker Engine and Compose v2; it never
installs Docker. The default setup only: bundled Postgres, Caddy with automatic HTTPS,
and optionally the sandbox runner.

Every question has a flag, and an environment variable of the same bare name where one is
listed; a question with an answer given is not asked.

Options:
  --dir PATH             Install folder (env COLLHIVE_INSTALL_DIR). Asked, suggesting /opt/collhive.
  --domain HOST          Chat domain (env DOMAIN).
  --admin-domain HOST    Studio (admin portal) domain (env ADMIN_DOMAIN); differs from --domain.
  --acme-email EMAIL     Email for the certificates (env ACME_EMAIL).
  --admin-email EMAIL    The first admin's email (env BOOTSTRAP_ADMIN_EMAIL).
  --sandbox-runner       Turn on the sandbox runner for workspaces.
  --no-sandbox-runner    Leave it off (the default).
  --qa                   Install the latest QA (prerelease) release instead of the latest
                         production one.
  --version X.Y.Z        Install this release (no leading v). Not with --qa.
  --yes                  Accept the key-custody step without typing "yes" (needed with
                         --non-interactive).
  --non-interactive      Never ask: every answer comes from flags or the environment, and
                         the first missing one is named and stops the run.
  --dry-run              Print every action, touching nothing.
  --verbose, -v          Print everything to the terminal as well. By default the terminal
                         shows one line per step, and the full output goes to
                         logs/install-<timestamp>.log in the install folder (mode 0600,
                         never holding a key or the setup link), whose path is the last
                         line printed.
  --assets-dir DIR       Take docker-compose.yml, Caddyfile, env.example,
                         collhive.sh (and SHA256SUMS) from DIR instead of GitHub, and skip
                         `docker compose pull`. Requires --version. (offline / CI)
  -h, --help             Show this help.
EOF
}

parse_install_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dir|--domain|--admin-domain|--acme-email|--admin-email|--version|--assets-dir)
        [[ $# -ge 2 ]] || die "$1 requires a value"
        _set_install_option "$1" "$2"
        shift 2
        ;;
      --dir=*|--domain=*|--admin-domain=*|--acme-email=*|--admin-email=*|--version=*|--assets-dir=*)
        _set_install_option "${1%%=*}" "${1#*=}"
        shift
        ;;
      --sandbox-runner) SANDBOX_ANSWER=yes; shift ;;
      --no-sandbox-runner) SANDBOX_ANSWER=no; shift ;;
      --qa) QA_MODE=true; shift ;;
      --yes) ASSUME_YES=true; shift ;;
      --non-interactive) NON_INTERACTIVE=true; shift ;;
      --dry-run) DRY_RUN=true; shift ;;
      --verbose|-v) VERBOSE=true; shift ;;
      -h|--help) usage_install; exit 0 ;;
      *) die "Unknown option: $1 (see collhive.sh install --help)" ;;
    esac
  done
  if $QA_MODE && [[ -n "$VERSION_ARG" ]]; then
    die "--qa and --version are mutually exclusive."
  fi
  if [[ -n "$VERSION_ARG" ]] && ! looks_like_semver "$VERSION_ARG"; then
    die "--version must look like X.Y.Z, with no leading v (got '$VERSION_ARG')."
  fi
  if [[ -n "$ASSETS_DIR" && -z "$VERSION_ARG" ]]; then
    die "--assets-dir requires --version X.Y.Z -- there is no GitHub release to resolve \"latest\"/\"--qa\" against."
  fi
}

_set_install_option() {
  case "$1" in
    --dir) INSTALL_DIR="$2" ;;
    --domain) ANSWER_DOMAIN="$2" ;;
    --admin-domain) ANSWER_ADMIN_DOMAIN="$2" ;;
    --acme-email) ANSWER_ACME_EMAIL="$2" ;;
    --admin-email) ANSWER_ADMIN_EMAIL="$2" ;;
    --version) VERSION_ARG="${2#v}" ;;
    --assets-dir) ASSETS_DIR="$2" ;;
  esac
}

# --- preflight ----------------------------------------------------------------------------

# Prints the available memory in MB (MemTotal), or nothing if it can't be read.
_memory_mb() {
  local kb
  kb=$(awk '/^MemTotal:/ {print $2; exit}' "$PROC_MEMINFO" 2>/dev/null || true)
  [[ "$kb" =~ ^[0-9]+$ ]] || return 0
  printf '%s' "$((kb / 1024))"
}

# Prints the process holding TCP port $1 as "name" or "" when it can't be told, and returns
# 0 when the port is in use. Reads `ss -ltn` (or `netstat`) output.
_port_holder() {
  local port="$1" out line
  if command -v ss >/dev/null 2>&1; then
    out=$(ss -ltnp 2>/dev/null || ss -ltn 2>/dev/null || true)
  elif command -v netstat >/dev/null 2>&1; then
    out=$(netstat -ltnp 2>/dev/null || netstat -ltn 2>/dev/null || true)
  else
    return 1
  fi
  line=$(awk -v p=":${port}\$" '$4 ~ p {print; exit}' <<<"$out")
  [[ -n "$line" ]] || return 1
  # ss: users:(("nginx",pid=1,fd=6)); netstat: 123/nginx
  if [[ "$line" == *'users:(("'* ]]; then
    printf '%s' "$line" | sed -E 's/.*users:\(\("([^"]*)".*/\1/'
  elif [[ "$line" =~ [0-9]+/([^[:space:]]+)[[:space:]]*$ ]]; then
    printf '%s' "${BASH_REMATCH[1]}"
  fi
  return 0
}

# Every check here stops the wizard with one line saying what failed and how to fix it.
install_preflight_machine() {
  local os tool
  os=$(uname -s 2>/dev/null || echo unknown)
  [[ "$os" == "Linux" ]] || die "collhive.sh install supports Linux only (this is $os). Run it on a Linux host with Docker Engine and Compose v2."

  for tool in curl openssl sha256sum jq; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool is not installed -- install it with your package manager (for example: sudo apt-get install $tool) and run this again."
  done

  command -v docker >/dev/null 2>&1 || die "Docker is not installed. Install Docker Engine (this script never installs it): $DOCKER_INSTALL_URL"
  local info_err="$TMP_DIR/docker-info.err"
  if ! docker info >/dev/null 2>"$info_err"; then
    if grep -qi 'permission denied' "$info_err"; then
      die "The current user cannot use Docker (permission denied on its socket). Add yourself to the docker group (sudo usermod -aG docker \"\$USER\", then log out and in again), or run this script with sudo."
    fi
    die "The Docker daemon does not answer ('docker info' failed). Start it (for example: sudo systemctl start docker) and run this again."
  fi
  local compose_version
  compose_version=$(docker compose version --short 2>/dev/null || docker compose version 2>/dev/null || true)
  [[ -n "$compose_version" ]] || die "Docker Compose v2 is not available ('docker compose version' failed). Install the Compose plugin (v${MIN_COMPOSE_VERSION} or newer): $COMPOSE_INSTALL_URL"
  # `docker compose version` prints "Docker Compose version v2.27.0"; --short prints "2.27.0".
  compose_version=$(grep -oE '[0-9]+\.[0-9]+\.[0-9]+' <<<"$compose_version" | head -n1 || true)
  if [[ -z "$compose_version" ]]; then
    warn "Could not read the Docker Compose version; v${MIN_COMPOSE_VERSION} or newer is needed." \
      "could not read the Docker Compose version -- going on, but v${MIN_COMPOSE_VERSION} or newer is needed."
  elif semver_lt "$compose_version" "$MIN_COMPOSE_VERSION"; then
    die "Docker Compose $compose_version is too old (this needs v${MIN_COMPOSE_VERSION} or newer, and Compose v2, not the old docker-compose). Upgrade it: $COMPOSE_INSTALL_URL"
  fi

  local mem_mb
  mem_mb=$(_memory_mb)
  if [[ -z "$mem_mb" ]]; then
    warn "Could not read this machine's memory, so that check was skipped." \
      "could not read this machine's memory from $PROC_MEMINFO -- skipping that check."
  elif ((mem_mb < MIN_MEMORY_MB_STOP)); then
    die "This machine has ${mem_mb} MB of memory; CollHive needs at least ${MIN_MEMORY_MB_STOP} MB (4 GB or more is recommended). Use a bigger machine."
  elif ((mem_mb < MIN_MEMORY_MB_WARN)); then
    warn "This machine has ${mem_mb} MB of memory; 4 GB or more is recommended, and chat turns or sandboxes may run short." \
      "this machine has ${mem_mb} MB of memory; 4 GB or more is recommended, and chat turns or sandboxes may run short."
  fi

  local port holder
  for port in 80 443; do
    if holder=$(_port_holder "$port"); then
      die "Port $port is already in use${holder:+ by $holder} -- Caddy needs ports 80 and 443 for its certificates. Stop that service, or use an installation with your own proxy (see DEPLOYMENT.md)."
    fi
  done
  if ! command -v ss >/dev/null 2>&1 && ! command -v netstat >/dev/null 2>&1; then
    warn "Neither ss nor netstat is installed, so ports 80 and 443 were not checked." \
      "neither ss nor netstat is installed -- could not check that ports 80 and 443 are free."
  fi

  say "  $SYM_OK Machine checks passed: Linux, Docker and Compose ${compose_version:-?}, ${mem_mb:-?} MB memory, ports 80 and 443 free."
}

# The free space, in whole GB, of the filesystem $1 will live on (its nearest existing parent).
_free_disk_gb() {
  local path="$1" kb
  while [[ ! -e "$path" && "$path" != "/" ]]; do path=$(dirname "$path"); done
  kb=$(df -Pk "$path" 2>/dev/null | awk 'NR==2 {print $4}')
  [[ "$kb" =~ ^[0-9]+$ ]] || return 0
  printf '%s' "$((kb / 1024 / 1024))"
}

# --- questions ----------------------------------------------------------------------------

# Asks on the terminal. $1 = prompt text, $2 = default shown and used on Enter (may be
# empty). Sets REPLY_VALUE. Never reads stdin, so a pipe can't answer it.
_ask() {
  local prompt="$1" default="${2:-}" shown=""
  [[ -z "$default" ]] || shown=" [$default]"
  printf '%s%s: ' "$prompt" "$shown" >"$PROMPT_TTY"
  REPLY_VALUE=""
  IFS= read -r REPLY_VALUE <"$PROMPT_TTY" || die "No answer could be read from the terminal ($PROMPT_TTY)."
  REPLY_VALUE="${REPLY_VALUE%$'\r'}"
  [[ -n "$REPLY_VALUE" ]] || REPLY_VALUE="$default"
}

# A yes/no question. $1 = prompt, $2 = default (yes|no). Returns 0 for yes.
_ask_yes_no() {
  local prompt="$1" default="$2" hint="[y/N]"
  [[ "$default" == yes ]] && hint="[Y/n]"
  while true; do
    _ask "$prompt $hint" ""
    case "$(printf '%s' "$REPLY_VALUE" | tr '[:upper:]' '[:lower:]')" in
      y|yes) return 0 ;;
      n|no) return 1 ;;
      "") if [[ "$default" == yes ]]; then return 0; else return 1; fi ;;
      *) printf 'Please answer y or n.\n' >"$PROMPT_TTY" ;;
    esac
  done
}

# Lowercases and strips a trailing root-zone dot.
_norm_host() {
  local h="${1%.}"
  printf '%s' "$h" | tr '[:upper:]' '[:lower:]'
}

valid_hostname() {
  local h="$1"
  ((${#h} <= 253)) || return 1
  [[ "$h" =~ ^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$ ]]
}

# A basic email shape, limited to characters that are safe in .env and in a Caddyfile.
valid_email() {
  [[ "$1" =~ ^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$ ]]
}

# Collects one answer. $1 = variable to set, $2 = the flag's name (for messages), $3 = the
# validator function, $4 = prompt text, $5 = what is wrong when the validator says no, $6 =
# an optional default. The variable may already hold a flag/env value: validated, never asked.
_collect() {
  local var="$1" flag="$2" validator="$3" prompt="$4" problem="$5" default="${6:-}"
  local current="${!var}"
  if [[ -n "$current" ]]; then
    "$validator" "$current" || die "$flag: $problem (got '$current')."
    return 0
  fi
  if $NON_INTERACTIVE; then
    die "Missing answer: $flag is required with --non-interactive."
  fi
  while true; do
    _ask "$prompt" "$default"
    if [[ -n "$REPLY_VALUE" ]] && "$validator" "$REPLY_VALUE"; then
      printf -v "$var" '%s' "$REPLY_VALUE"
      return 0
    fi
    printf '%s\n' "That does not work: $problem." >"$PROMPT_TTY"
  done
}

_any_dir() { [[ -n "$1" ]]; }

# Warns (never stops) when a domain does not resolve to this host's public address.
check_dns_points_here() {
  local public_ip="" host addr found
  public_ip=$(curl -fsS --connect-timeout 5 --max-time 10 https://api.ipify.org 2>/dev/null || true)
  if [[ ! "$public_ip" =~ ^[0-9.]+$ && ! "$public_ip" =~ ^[0-9A-Fa-f:]+$ ]]; then
    warn "Could not find this host's public address, so the DNS check was skipped. Make sure both domains point here before Caddy asks for certificates." \
      "Could not find this host's public address -- skipping the DNS check. Make sure both domains point here before Caddy asks for certificates."
    return 0
  fi
  for host in "$ANSWER_DOMAIN" "$ANSWER_ADMIN_DOMAIN"; do
    found=$(getent ahosts "$host" 2>/dev/null | awk '{print $1}' | sort -u || true)
    if [[ -z "$found" ]]; then
      warn "$host does not resolve yet; certificates will fail until DNS points it at this host ($public_ip)." \
        "$host does not resolve yet -- certificates will fail until DNS points it at this host ($public_ip)."
      continue
    fi
    local match=false
    for addr in $found; do
      [[ "$addr" == "$public_ip" ]] && match=true
    done
    if $match; then
      say "  $SYM_OK $host resolves to this host ($public_ip)"
    else
      warn "$host resolves to $(printf '%s' "$found" | head -n1), not to this host ($public_ip); certificates will fail until DNS points here." \
        "$host resolves to $(printf '%s' "$found" | head -n1), not to this host ($public_ip) -- certificates will fail until DNS points here."
    fi
  done
}

install_collect_answers() {
  # The folder
  _collect INSTALL_DIR "--dir" _any_dir "Where should CollHive be installed?" "that is not a folder" "$DEFAULT_INSTALL_DIR"
  INSTALL_DIR="${INSTALL_DIR/#\~/$HOME}"
  INSTALL_DIR=$(realpath -m "$INSTALL_DIR")
  local entry
  for entry in .env docker-compose.yml data; do
    if [[ -e "$INSTALL_DIR/$entry" ]]; then
      die "$INSTALL_DIR already holds $entry -- this looks like an existing install. To update it, run: cd $INSTALL_DIR && ./collhive.sh update. To start clean instead, delete the folder (this deletes its data) and run install again."
    fi
  done
  [[ ! -e "$INSTALL_DIR" || -d "$INSTALL_DIR" ]] || die "$INSTALL_DIR exists and is not a folder."
  # An existing folder is used only if it is empty and already yours to write: this script
  # never changes the owner of a folder it did not create.
  if [[ -d "$INSTALL_DIR" ]]; then
    [[ -w "$INSTALL_DIR" ]] || die "$INSTALL_DIR already exists and you cannot write to it. This script does not change the owner of an existing folder: choose another folder (--dir), or make this one yours first (sudo chown $(id -un): $INSTALL_DIR)."
    # Allowed entries: the downloaded script itself and its checksum list (what `curl -O` leaves),
    # and the logs folder a run that stopped early left.
    local _entry _extra=""
    for _entry in "$INSTALL_DIR"/* "$INSTALL_DIR"/.[!.]* "$INSTALL_DIR"/..?*; do
      [[ -e "$_entry" || -L "$_entry" ]] || continue
      case "${_entry##*/}" in collhive.sh|SHA256SUMS|logs) ;; *) _extra="x" ;; esac
    done
    [[ -z "$_extra" ]] || die "$INSTALL_DIR already exists and is not empty (only collhive.sh, SHA256SUMS and logs may be there). Choose an empty or new folder (--dir)."
  fi
  local free_gb
  free_gb=$(_free_disk_gb "$INSTALL_DIR")
  if [[ -n "$free_gb" ]] && ((free_gb < MIN_DISK_GB)); then
    die "Only ${free_gb} GB are free where $INSTALL_DIR would live; CollHive needs at least ${MIN_DISK_GB} GB. Free some space or choose another folder (--dir)."
  fi

  # The domains
  _collect ANSWER_DOMAIN "--domain" valid_hostname "Chat domain (for example chat.example.com)" "it must be a hostname such as chat.example.com, with no scheme or port"
  ANSWER_DOMAIN=$(_norm_host "$ANSWER_DOMAIN")
  local admin_given=false
  [[ -z "$ANSWER_ADMIN_DOMAIN" ]] || admin_given=true
  while true; do
    _collect ANSWER_ADMIN_DOMAIN "--admin-domain" valid_hostname "Studio (admin) domain (for example admin.example.com)" "it must be a hostname such as admin.example.com, with no scheme or port"
    ANSWER_ADMIN_DOMAIN=$(_norm_host "$ANSWER_ADMIN_DOMAIN")
    if [[ "$ANSWER_ADMIN_DOMAIN" != "$ANSWER_DOMAIN" ]]; then
      break
    fi
    if $NON_INTERACTIVE || $admin_given; then
      die "The chat domain and the Studio domain must be two different hostnames (both are $ANSWER_DOMAIN)."
    fi
    printf 'The Studio domain must differ from the chat domain (%s).\n' "$ANSWER_DOMAIN" >"$PROMPT_TTY"
    ANSWER_ADMIN_DOMAIN=""
  done
  check_dns_points_here

  # The emails
  _collect ANSWER_ACME_EMAIL "--acme-email" valid_email "Email for the certificates (Let's Encrypt notices)" "it must look like name@example.com"
  _collect ANSWER_ADMIN_EMAIL "--admin-email" valid_email "Email of the first admin (they get the setup link)" "it must look like name@example.com"

  # The sandbox runner
  if [[ -z "$SANDBOX_ANSWER" ]]; then
    if $NON_INTERACTIVE; then
      SANDBOX_ANSWER=no
    elif _ask_yes_no "Turn on the sandbox runner for workspaces (code execution; needs access to the Docker socket)?" no; then
      SANDBOX_ANSWER=yes
    else
      SANDBOX_ANSWER=no
    fi
  fi
  if [[ "$SANDBOX_ANSWER" == yes ]]; then
    DOCKER_GID_VALUE=$(getent group docker 2>/dev/null | cut -d: -f3 || true)
    [[ "$DOCKER_GID_VALUE" =~ ^[0-9]+$ ]] || die "The sandbox runner needs the host's docker group id, and this host has no docker group (getent group docker). Create it with Docker's install, or answer no to the sandbox runner."
  fi

  # Key custody must be accepted before anything is written; with --non-interactive that
  # means --yes, and a missing one is named like any other missing answer.
  if $NON_INTERACTIVE && ! $ASSUME_YES; then
    die "Missing answer: --yes is required with --non-interactive (it accepts the key-custody step: the encryption keys can never be changed, and losing them loses the data)."
  fi

  resolve_version
}

print_install_summary() {
  local release="${TARGET_VERSION:-<resolved at install time>}"
  $QA_MODE && release="$release (QA)"
  cat <<EOF

About to install CollHive $release:

  Folder:          $INSTALL_DIR
  Chat domain:     $ANSWER_DOMAIN
  Studio domain:   $ANSWER_ADMIN_DOMAIN
  Certificates:    $ANSWER_ACME_EMAIL
  First admin:     $ANSWER_ADMIN_EMAIL
  Sandbox runner:  $SANDBOX_ANSWER

EOF
}

# --- secrets ------------------------------------------------------------------------------

generate_secrets() {
  # `openssl rand` prints to this function's own command substitution: the values live in
  # shell variables from here on and reach files only through builtins (printf), never argv.
  SECRET_MESSAGE_KEY=$(openssl rand -hex 32) || die "openssl could not generate a key."
  SECRET_PGCRYPTO_KEY=$(openssl rand -hex 32) || die "openssl could not generate a key."
  SECRET_WEB_SESSION_KEY=$(openssl rand -hex 32) || die "openssl could not generate a key."
  SECRET_POSTGRES_PASSWORD=$(openssl rand -hex 24) || die "openssl could not generate a password."
  if [[ "$SANDBOX_ANSWER" == yes ]]; then
    SECRET_RUNNER_TOKEN=$(openssl rand -hex 32) || die "openssl could not generate a token."
  fi
}

key_custody_step() {
  _say_stdin <<'EOF'

KEY CUSTODY -- please read.
  Two keys are about to be generated: MESSAGE_ENCRYPTION_KEY and PGCRYPTO_KEY.
  They can NEVER be changed afterwards. If they are lost, every stored message and every
  saved credential is lost with them, and no backup of the database can bring it back.
  They go into .env. Keep a copy somewhere that is not this server (a password manager or
  a secrets vault).

EOF
  if $ASSUME_YES; then
    log "--yes: key custody accepted."
    say "  $SYM_OK Key custody accepted (--yes)"
  else
    _ask "Type yes to confirm you understand" ""
    [[ "$(printf '%s' "$REPLY_VALUE" | tr '[:upper:]' '[:lower:]')" == "yes" ]] \
      || { say "Key custody was not accepted -- nothing was installed."; exit 0; }
  fi
  if $NON_INTERACTIVE; then
    SAVE_KEYS_FILE=true
  elif _ask_yes_no "Save a copy of the keys to $INSTALL_DIR/$KEYS_FILE_NAME (readable by you only)?" yes; then
    SAVE_KEYS_FILE=true
  else
    SAVE_KEYS_FILE=false
  fi
}

# --- the folder and its files -------------------------------------------------------------

# Creates $INSTALL_DIR owned by the current user. An existing folder was already checked
# (empty, writable) and is left exactly as it is. A new one is made with `sudo mkdir` only
# when its parent isn't ours to write to -- and only a folder this function itself created
# is ever chown'ed. Unattended runs use `sudo -n`: they never wait for a password.
_create_install_dir() {
  if [[ -e "$INSTALL_DIR" ]]; then
    return 0
  fi
  if mkdir -p "$INSTALL_DIR" 2>/dev/null; then
    return 0
  fi
  local sudo_cmd=(sudo)
  if $NON_INTERACTIVE; then sudo_cmd=(sudo -n); fi
  warn "Creating $INSTALL_DIR needs elevated rights (its parent folder is not yours); sudo may ask for your password." \
    "creating $INSTALL_DIR needs elevated rights (its parent folder is not yours): running sudo mkdir, then chown of that new folder to $(id -un)."
  "${sudo_cmd[@]}" mkdir -p "$INSTALL_DIR" || die "Could not create $INSTALL_DIR. Create it yourself and give it to your user (sudo mkdir -p $INSTALL_DIR && sudo chown $(id -un): $INSTALL_DIR), then run this again."
  "${sudo_cmd[@]}" chown "$(id -u):$(id -g)" "$INSTALL_DIR" || die "Could not give $INSTALL_DIR to your user (sudo chown $(id -un): $INSTALL_DIR)."
}

# The value the wizard sets for an env.example key, or fails (status 1) if it owns no such key.
_owned_env_value() {
  case "$1" in
    DOMAIN) printf '%s' "$ANSWER_DOMAIN" ;;
    ADMIN_DOMAIN) printf '%s' "$ANSWER_ADMIN_DOMAIN" ;;
    ACME_EMAIL) printf '%s' "$ANSWER_ACME_EMAIL" ;;
    BOOTSTRAP_ADMIN_EMAIL) printf '%s' "$ANSWER_ADMIN_EMAIL" ;;
    POSTGRES_PASSWORD) printf '%s' "$SECRET_POSTGRES_PASSWORD" ;;
    PGCRYPTO_KEY) printf '%s' "$SECRET_PGCRYPTO_KEY" ;;
    MESSAGE_ENCRYPTION_KEY) printf '%s' "$SECRET_MESSAGE_KEY" ;;
    WEB_SESSION_SIGNING_KEY) printf '%s' "$SECRET_WEB_SESSION_KEY" ;;
    # The compose file publishes no backend port (only Caddy is reachable from outside), so
    # trusting X-Forwarded-For from any peer is safe, and without it every login shares one
    # rate-limit bucket (Caddy's own address).
    FORWARDED_ALLOW_IPS) printf '*' ;;
    COMPOSE_PROFILES|DOCKER_GID|SANDBOX_RUNNER_URL|SANDBOX_RUNNER_TOKEN)
      # Only with the sandbox runner on.
      [[ "$SANDBOX_ANSWER" == yes ]] || return 1
      case "$1" in
        COMPOSE_PROFILES) printf '%s' "$SANDBOX_COMPOSE_PROFILE" ;;
        DOCKER_GID) printf '%s' "$DOCKER_GID_VALUE" ;;
        SANDBOX_RUNNER_URL) printf '%s' "$SANDBOX_RUNNER_INTERNAL_URL" ;;
        SANDBOX_RUNNER_TOKEN) printf '%s' "$SECRET_RUNNER_TOKEN" ;;
      esac
      ;;
    *) return 1 ;;
  esac
}

# The keys the wizard owns, in the order they are checked and appended.
OWNED_ENV_KEYS=(DOMAIN ADMIN_DOMAIN ACME_EMAIL BOOTSTRAP_ADMIN_EMAIL POSTGRES_PASSWORD PGCRYPTO_KEY MESSAGE_ENCRYPTION_KEY WEB_SESSION_SIGNING_KEY FORWARDED_ALLOW_IPS COMPOSE_PROFILES DOCKER_GID SANDBOX_RUNNER_URL SANDBOX_RUNNER_TOKEN)

# Writes $2 (a new .env) from the release's env.example $1: only the lines the wizard owns
# are set (a commented example line is uncommented where it is the key's first appearance),
# every other line stays as the example has it. Only builtins touch the values, so no secret
# ever appears in an argv. A key the example has no line for is appended at the end.
_write_env_file() {
  local example="$1" dest="$2" line key value emitted=" " k
  : > "$dest"
  chmod 0600 "$dest"
  while IFS= read -r line || [[ -n "$line" ]]; do
    key=""
    if [[ "$line" =~ ^(#[[:space:]]?)?([A-Z][A-Z0-9_]*)= ]]; then
      key="${BASH_REMATCH[2]}"
      # An uncommented line is the key's own; a commented one only counts for the keys the
      # example ships commented out (a `# DOMAIN=` in prose must not be taken for the real one).
      if [[ -n "${BASH_REMATCH[1]}" ]]; then
        case "$key" in
          BOOTSTRAP_ADMIN_EMAIL|FORWARDED_ALLOW_IPS|COMPOSE_PROFILES|DOCKER_GID|SANDBOX_RUNNER_URL|SANDBOX_RUNNER_TOKEN) ;;
          *) key="" ;;
        esac
      fi
    fi
    if [[ -n "$key" && "$emitted" != *" $key "* ]] && value=$(_owned_env_value "$key"); then
      if [[ "$key" == FORWARDED_ALLOW_IPS ]]; then
        printf '# Set by collhive.sh install: the backend publishes no port, so only Caddy can reach it and * is safe.\n' >> "$dest"
      fi
      printf '%s=%s\n' "$key" "$value" >> "$dest"
      emitted+="$key "
    else
      printf '%s\n' "$line" >> "$dest"
    fi
  done < "$example"
  for k in "${OWNED_ENV_KEYS[@]}"; do
    if [[ "$emitted" != *" $k "* ]] && value=$(_owned_env_value "$k"); then
      printf '%s=%s\n' "$k" "$value" >> "$dest"
    fi
  done
}

# Writes .env into the install folder: a temp file in the folder (mode 0600), then mv.
write_env() {
  local example="$1" tmp
  tmp=$(mktemp "$INSTALL_DIR/.env.XXXXXX")
  _write_env_file "$example" "$tmp"
  mv "$tmp" "$INSTALL_DIR/.env"
}

# Re-reads every key the wizard set with the script's own read_env_var: a value that does
# not come back would mean update and the compose file read something else than was meant.
verify_env_written() {
  local k want got
  for k in "${OWNED_ENV_KEYS[@]}"; do
    want=$(_owned_env_value "$k") || continue
    got=$(read_env_var "$k")
    [[ "$got" == "$want" ]] || die ".env was written, but $k does not read back as set (the example's line for it may have an unexpected shape). Nothing was started; fix .env or delete $INSTALL_DIR and run install again."
  done
  [[ "$(stat -c %a .env)" == "600" ]] || die ".env is not mode 0600."
}

write_keys_file() {
  local dest="$INSTALL_DIR/$KEYS_FILE_NAME" tmp
  # Always a new file made under umask 077, then moved over any older one: a keys file that
  # already existed with looser permissions is replaced, never reused.
  tmp="$INSTALL_DIR/.${KEYS_FILE_NAME}.$$"
  ( umask 077
    {
      printf '# CollHive key custody copy -- MOVE THIS FILE OFF THIS SERVER and keep it safe.\n'
      printf '# These two keys can never be changed; losing them loses every stored message and credential.\n'
      printf 'MESSAGE_ENCRYPTION_KEY=%s\n' "$SECRET_MESSAGE_KEY"
      printf 'PGCRYPTO_KEY=%s\n' "$SECRET_PGCRYPTO_KEY"
    } > "$tmp" )
  chmod 0600 "$tmp"
  mv -f "$tmp" "$dest"
}

# Moves the verified release files into the install folder and records the Caddyfile as
# the baseline the update's customisation guard compares against.
install_release_files() {
  local src="$1" f
  for f in docker-compose.yml Caddyfile env.example; do
    cp "$src/$f" "$INSTALL_DIR/$f"
  done
  if [[ -f "$src/collhive.sh" ]]; then
    cp "$src/collhive.sh" "$INSTALL_DIR/collhive.sh"
    chmod +x "$INSTALL_DIR/collhive.sh"
  fi
  cp "$INSTALL_DIR/$CADDY_FILE" "$INSTALL_DIR/$CADDYFILE_SIDECAR"
  # The key-custody step just covered what the update's backup reminders say.
  : > "$INSTALL_DIR/$REMINDERS_MARKER"
}

# --- after the stack is up ----------------------------------------------------------------

# The one-time line the bootstrap admin seed writes (backend/db/seed.py, seed_bootstrap_admin):
#   BOOTSTRAP ADMIN SETUP LINK (one-time, use it to set the admin password): <url> [email=...
# `docker compose logs` prefixes it with the service name and the log is JSON, so the link is
# matched up to the first space or quote.
find_setup_link() {
  compose logs --no-color backend 2>/dev/null \
    | grep -F 'BOOTSTRAP ADMIN SETUP LINK' \
    | sed -nE 's/.*use it to set the admin password\): (https?:\/\/[^ "\\]+\/setup\/[A-Za-z0-9_-]+).*/\1/p' \
    | tail -n1 || true
}

wait_for_setup_link() {
  local start=$SECONDS deadline=$((SECONDS + SETUP_LINK_WAIT_SECONDS)) link=""
  while true; do
    link=$(find_setup_link)
    [[ -z "$link" ]] || { printf '%s' "$link"; return 0; }
    ((SECONDS < deadline)) || break
    sleep "$SETUP_LINK_POLL_INTERVAL_SECONDS"
  done
  log "No setup link found in the backend's log after $((SECONDS - start))s."
  return 1
}

print_install_result() {
  local link="$1"
  cat <<EOF

================================================================================
CollHive is running.

  Chat:    https://$ANSWER_DOMAIN
  Studio:  https://$ANSWER_ADMIN_DOMAIN
EOF
  if [[ -n "$link" ]]; then
    cat <<EOF

  Setup link for $ANSWER_ADMIN_EMAIL (one-time -- open it now to set the admin password):
    $link
  (read from the backend's log: docker compose logs backend)
EOF
  else
    cat <<EOF

  The setup link was not found in the backend's log. Get a new one with:
    cd $INSTALL_DIR && docker compose exec backend python -m backend.cli bootstrap-admin --email $ANSWER_ADMIN_EMAIL
EOF
  fi
  cat <<EOF

Next steps:
  1. Sign in at the Studio with the setup link above and set the admin password.
  2. Set up single sign-on in Studio: System -> Identity & SSO.
  3. Add definition sources in Studio, to import environments and services.

Updates: cd $INSTALL_DIR && ./collhive.sh update
================================================================================
EOF
}

_install_exit() {
  local rc=$?
  [[ -z "$TMP_DIR" ]] || rm -rf "$TMP_DIR"
  _log_close_output
  if ((rc != 0)) && ! $DRY_RUN && $INSTALL_DIR_CREATED; then
    {
      printf '\n'
      if $INSTALL_STACK_STARTED; then
        printf '[collhive] The install did not finish. Nothing was deleted; the stack is left as it is in %s.\n' "$INSTALL_DIR"
        printf '[collhive] See what went wrong:  cd %s && docker compose -f %s logs --tail=100\n' "$INSTALL_DIR" "$COMPOSE_FILE"
      else
        printf '[collhive] The install did not finish. Nothing was deleted; %s is left as it is.\n' "$INSTALL_DIR"
      fi
      printf '[collhive] To start clean, delete %s (this deletes its data) and run install again; to carry on with the files that are there, use: cd %s && ./collhive.sh update\n' "$INSTALL_DIR" "$INSTALL_DIR"
    } >&2
  fi
  _log_finish
  return "$rc"
}

# The tunables that are numbers: a non-numeric one (a typo in a test or CI override) stops the
# run naming the variable, instead of being compared as text.
_validate_install_numbers() {
  local name
  for name in MIN_MEMORY_MB_STOP MIN_MEMORY_MB_WARN MIN_DISK_GB SETUP_LINK_WAIT_SECONDS; do
    [[ "${!name}" =~ ^[0-9]+$ ]] || die "$name must be a whole number (got '${!name}')."
  done
}

cmd_install() {
  parse_install_args "$@"
  _validate_install_numbers
  REQUIRE_CHECKSUMS=true
  TMP_DIR=$(mktemp -d)
  trap _install_exit EXIT
  STAMP="$(date +%Y%m%d-%H%M%S)"
  # The terminal shows one line per step; the log file (opened once the install folder
  # exists) gets everything, and what was logged meanwhile waits in a buffer for it.
  if ! $DRY_RUN; then
    LOG_BUFFERING=true
    if ! $VERBOSE; then QUIET=true; fi
  fi

  if ! $NON_INTERACTIVE && ! { : <"$PROMPT_TTY"; } 2>/dev/null; then
    die "No terminal to ask on ($PROMPT_TTY is not available). Run this from a terminal, or pass every answer as a flag with --non-interactive."
  fi

  install_preflight_machine
  install_collect_answers

  print_install_summary
  if ! $NON_INTERACTIVE; then
    _ask_yes_no "Continue?" yes || { say "Cancelled -- nothing was changed."; exit 0; }
  fi

  # Download and check the release's files first: a bad download or checksum stops here with
  # nothing created.
  step_begin "Downloading the release files"
  fetch_assets "$TMP_DIR"
  if [[ -n "$ASSETS_DIR" ]]; then
    step_ok "Took the release files from $ASSETS_DIR and verified them"
  else
    step_ok "Downloaded and verified the release files"
  fi

  generate_secrets
  key_custody_step

  if $DRY_RUN; then
    dryrun_note "mkdir -p $INSTALL_DIR  # (sudo mkdir + chown to you only if its parent isn't yours)"
  else
    _create_install_dir
    INSTALL_DIR_CREATED=true
    _log_open install "$INSTALL_DIR"
  fi
  if $SAVE_KEYS_FILE; then
    run "write $INSTALL_DIR/$KEYS_FILE_NAME (mode 0600) with MESSAGE_ENCRYPTION_KEY and PGCRYPTO_KEY -- move it off this server" -- write_keys_file
  fi
  run "write $INSTALL_DIR/.env from the release's env.example (mode 0600): the domains, the emails, the keys, the Postgres password${SANDBOX_ANSWER:+, the sandbox runner ($SANDBOX_ANSWER)}" -- write_env "$TMP_DIR/$ENV_EXAMPLE"
  run "copy docker-compose.yml, Caddyfile, env.example and collhive.sh into $INSTALL_DIR" -- install_release_files "$TMP_DIR"
  if ! $DRY_RUN; then say "  $SYM_OK Wrote $INSTALL_DIR/.env and the release files"; fi

  if ! $DRY_RUN; then
    cd "$INSTALL_DIR"
    verify_env_written
    if ! $NON_INTERACTIVE; then
      SUDO_INTERACTIVE=true
      log "The attachment folder data/blobs must be owned by uid ${BLOB_UID}:${BLOB_GID}, the backend container's own user; setting that may ask for your sudo password."
    fi
  fi

  # Before any image is pulled: a failure here has started nothing.
  if $DRY_RUN; then
    ensure_blob_dir_ownership_or_stop
  else
    _ensure_blob_dir_ownership || exit 1
  fi

  do_pull_and_up "Started CollHive" || die "docker compose pull/up failed -- see the log file for Compose's output."
  INSTALL_STACK_STARTED=true

  if ! wait_for_health; then
    step_fail
    print_log_excerpt backend
    die "The backend did not become healthy. See its log: cd $INSTALL_DIR && docker compose -f $COMPOSE_FILE logs --tail=100 backend"
  fi
  if ! check_caddy_after_up ""; then
    print_log_excerpt caddy
    die "Caddy is not running -- see the likely causes above."
  fi

  local link=""
  if $DRY_RUN; then
    dryrun_note "docker compose logs --no-color backend  # looked at for up to ${SETUP_LINK_WAIT_SECONDS}s for the one-time line 'BOOTSTRAP ADMIN SETUP LINK (...): <url>'"
  else
    link=$(wait_for_setup_link) || link=""
  fi
  # The result goes to the terminal only: the setup link is a credential and never belongs in a
  # log file. The output is pointed back at the terminal first (and a --verbose tee drained).
  _log_close_output
  print_install_result "$link"
}

# --- the subcommands ---------------------------------------------------------------------

usage() {
  cat <<'EOF'
Usage: collhive.sh <command> [options]

Commands:
  install    Set up a new deployment: checks this machine, asks a few questions, writes
             .env, starts the stack and prints the first admin's setup link.
  update     Upgrade a running deployment to a newer release.
  help       This text. `collhive.sh <command> --help` shows a command's options.

  --version  The release this script was shipped with.

EOF
  usage_install
  printf '\n'
  usage_update
}

main() {
  local cmd="${1:-}"
  case "$cmd" in
    install) shift; cmd_install "$@" ;;
    update) shift; cmd_update "$@" ;;
    help|-h|--help) usage ;;
    --version) printf 'collhive.sh %s\n' "$COLLHIVE_SH_VERSION" ;;
    "") usage >&2; exit 2 ;;
    *) die "Unknown command: $cmd (see --help)" ;;
  esac
}

main "$@"
