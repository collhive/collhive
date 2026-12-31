# Deployment

Containerized self-hosted deployment for CollHive.

> **Status.** All three images build; Postgres comes up healthy and gates
> the backend; the entrypoint runs `alembic upgrade head` (including the
> `pgcrypto` extension) and starts uvicorn; seeding populates the tenant
> config and the automation blocks; Caddy routes both hostnames; the admin
> portal loads, authenticates and writes configuration, and the employee
> web app loads, signs in and chats over WebSocket, through Caddy.
>
> **Not yet exercised**, so treat these as first-run territory: the
> **HTTPS/ACME path** (only the plain-HTTP internal mode has been run — see
> "Internal / no public DNS"), an **external Postgres** via `DATABASE_URL`,
> **the opt-in worker split** (see "Process roles"; tried against a
> non-container backend/worker pair, not yet inside this compose stack), and
> the **backup/restore round-trip** — the procedure under "Restoring a dump"
> is derived from the schema and the encryption model, not yet rehearsed
> against a real dump, so rehearse it on a throwaway stack before you rely
> on it. The "Known risk areas" section below lists what was predicted
> against what actually went wrong on a first run.

## What runs

| Service | Image | Purpose | Exposed? |
|---|---|---|---|
| `postgres` | `postgres:17-alpine` | Database (pgcrypto extension created by migration `0001`) | No — internal only |
| `backend` | built from `backend/Dockerfile` | FastAPI + PydanticAI orchestration layer | No — internal only (see "Exposing the backend" below) |
| `admin` | built from `apps/admin/Dockerfile` | Admin portal (Next.js, standalone output) | No — behind Caddy |
| `web` | built from `apps/web/Dockerfile` | Employee chat (Next.js, standalone output) | No — behind Caddy |
| `caddy` | `caddy:2-alpine` | Reverse proxy + automatic HTTPS | **Yes — the only exposed service** (80/443) |

This is the full published stack from `docker-compose.prod.yml`. One
exposed port range, one reverse proxy, everything else reachable only on
the internal compose network.

### Routing model: two hostnames (subdomains), not path-based `/admin`

The original design sketch for this phase proposed path routing
(`/` → the employee web app, `/admin` → admin portal) on a single hostname.
Building the Caddyfile surfaced a real blocker: `apps/admin` (the admin
portal) sets no Next.js `basePath`, so while its *pages* live under
`/admin/*`, its static asset requests (`/_next/static/...`) and its OIDC
callback route (`/auth/callback`) are **not** prefixed with `/admin` — a
naive `handle_path /admin/*` rule would 404 both under the employee web
app's fallback route. Fixing that requires a real `apps/admin` code change
(adding `basePath`), which is out of scope for a containerization phase.

Instead, this stack uses **two subdomains**, one per app, routed by Host
header — see `./Caddyfile` for the full reasoning:

- `DOMAIN` (e.g. `chat.example.com`) → the employee web app (`web` service)
- `ADMIN_DOMAIN` (e.g. `admin.example.com`) → admin portal (`studio` service)

Both need a DNS record pointing at the proxy's public IP. This is still
"one proxy, one exposed port range" — just two hostnames feeding the same
Caddy container — closer to the spirit of the original "operator manages
one thing, not three" goal than it might look at first glance.

## Installing a published release

This is the path a normal deployment takes. Building from source (the next
section) is for developing on CollHive, not for running it.

Each release publishes on its GitHub Releases page: a `docker-compose.yml`
with the image references pinned to that exact release, a matching
`env.example` (named without the leading dot the repo's own `.env.example`
has — GitHub rewrites a dot-prefixed asset filename on upload, so the
release workflow renames it before attaching it; see the leading-dot asset note in `collhive.sh`
below if you're scripting against a release's assets directly), the
default `Caddyfile` this release's images were built and tested against
(needed the moment a release's `reverse_proxy` upstreams
change, which this repo has no way to detect for you), `collhive.sh` (the
install and update script; see below),
`SHA256SUMS` (a checksum for each of the other assets) and release notes
listing the image digests.

The images are public on GHCR (`ghcr.io/collhive/collhive-backend`,
`collhive-studio` and `collhive-web`), so pulling them needs no `docker login`
and no GitHub token.

### Installing with the script

For the default setup — the bundled Postgres, Caddy with automatic HTTPS, and
optionally the sandbox runner — `collhive.sh install` does every step of the
manual recipe below. It needs Linux with Docker Engine and Compose v2; it never
installs Docker itself (it stops and links [Docker's install
guide](https://docs.docker.com/engine/install/)).

Two steps, download and then run, so you can read the script before it runs
(never pipe it into a shell, which would also run half a script after a broken
download):

```bash
curl -fsSLO https://github.com/collhive/collhive/releases/latest/download/collhive.sh
bash collhive.sh install
```

`releases/latest` is the newest **production** release. For a QA build, download
`collhive.sh` from that release's own page and run `bash collhive.sh install --qa`
(or `--version X.Y.Z`).

To check the download against the release's checksums first:

```bash
curl -fsSLO https://github.com/collhive/collhive/releases/latest/download/SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS    # expect: collhive.sh: OK
```

This catches a truncated or mismatched file; it is not a signature, so the
checksums are only as trustworthy as the release page they come from. The script
runs the same check on everything it downloads afterwards.

**What it checks** (each failure stops with one line saying what to fix): the
host is Linux; `curl`, `openssl`, `sha256sum` and `jq` are present; `docker` is
present, the daemon answers, the current user can use it (otherwise it names the
`docker` group, or says to run with `sudo`) and Compose is v2.20 or newer; at
least 2 GB of memory (it warns under 4 GB) and 10 GB free on the install
folder's filesystem; ports 80 and 443 are free (it names the process holding
them when it can).

**What it asks:**

- the install folder, suggesting `/opt/collhive` (created with `sudo mkdir` and
  a `chown` to you only if its parent isn't yours, and it says so). It refuses a
  folder that already holds a `.env`, a `docker-compose.yml` or a `data/` folder
  and points to `collhive.sh update`;
- the chat domain and the Studio domain: valid hostnames, and different. Each is
  resolved and compared with this host's public address; a mismatch is a warning
  ("certificates will fail until DNS points here"), not a stop;
- the certificate (ACME) email and the bootstrap admin's email;
- whether to turn on the sandbox runner for workspaces (default no; if yes it
  reads the host's `docker` group id for `DOCKER_GID`);
- the release: the latest production one, unless `--qa` or `--version X.Y.Z`;
- then a summary of the answers and "Continue?". All questions are read from the
  terminal (`/dev/tty`), so `bash collhive.sh install` works from a pipe too.

**What it writes.** It generates `MESSAGE_ENCRYPTION_KEY`, `PGCRYPTO_KEY` and
`WEB_SESSION_SIGNING_KEY` with `openssl rand -hex 32` and the Postgres password
with `openssl rand -hex 24`. First it shows the key-custody warning (the first
two keys can never be changed; losing them loses every stored message and
credential) and you type `yes` to go on. It offers to keep a copy of those two
keys in `collhive-keys.txt` in the folder (mode 0600 — **move it off the
server**). The keys are never printed or logged, and never passed as an argument
to another command. It then writes `.env` from the release's `env.example`,
changing only the lines it owns — the domains, the emails, the keys, the
Postgres password, and, with the sandbox runner on, `COMPOSE_PROFILES=environments`,
`DOCKER_GID`, `SANDBOX_RUNNER_URL` and a generated `SANDBOX_RUNNER_TOKEN` —
every other line stays as the example has it, mode 0600. It downloads the
release's `docker-compose.yml`, `Caddyfile`, `env.example`, and `collhive.sh`
into the folder (each checked against `SHA256SUMS` first; nothing is
created if a check fails), creates `data/blobs` owned by `10001:10001` (with
`sudo` only for that step, and it says why), pulls the images, starts the stack
and waits for the backend to be healthy.

**What it prints.** The chat URL, the Studio URL and the bootstrap admin's
one-time setup link, which it reads from the backend's log (the one line the
first-boot seed writes — see "First boot: local accounts" below; if it isn't
found it prints the `python -m backend.cli bootstrap-admin` command that makes
a new one), and three next steps: sign in, set up single sign-on in System →
Identity & SSO, and add definition sources.

**If it fails after the stack started,** it prints the reason, the backend's
last warnings or errors, the command for the logs
(`docker compose -f docker-compose.yml logs --tail=100` in the folder) and the
log file's path, and leaves everything in place — it deletes nothing. A re-run refuses because
`.env` exists: delete the folder for a clean start, or use `collhive.sh update`.

**Unattended.** `--non-interactive` never reads the terminal: every answer comes
from a flag or its environment variable and the first missing one is named. The
flags are `--dir` (`COLLHIVE_INSTALL_DIR`), `--domain` (`DOMAIN`), `--admin-domain`
(`ADMIN_DOMAIN`), `--acme-email` (`ACME_EMAIL`), `--admin-email`
(`BOOTSTRAP_ADMIN_EMAIL`), `--sandbox-runner` / `--no-sandbox-runner`, `--qa` /
`--version`, and `--yes`, which accepts the key-custody step without typing
(needed with `--non-interactive`). `--dry-run` prints every action and touches
nothing. `--verbose` prints everything to the terminal; by default it shows one
line per step and writes the full output to `logs/install-<timestamp>.log` in
the install folder (mode `0600`; it never holds a key or the setup link, and
the last line of the output names it). `collhive.sh install --help` lists them
all.

Out of scope for the script, still manual below: an external Postgres, your own
proxy (see "Replacing Caddy with an existing ingress"), internal hosts with no
public DNS (see "Internal / no public DNS"), and SSO (set in Studio afterwards).

### Installing by hand

For a setup the script doesn't cover. In an empty directory:

```bash
# Download docker-compose.yml, env.example, Caddyfile and collhive.sh from
# the release page into this directory (SHA256SUMS lists a checksum for each).
# If you've customised Caddyfile,
# merge this release's changes into your copy instead of overwriting it
# wholesale — see "Upgrading to the next release" below if you're upgrading
# rather than installing fresh.
chmod +x collhive.sh   # future upgrades are then just ./collhive.sh update
cp env.example .env
# Fill in .env — DOMAIN, ADMIN_DOMAIN, ACME_EMAIL, the Postgres credentials,
# and the three generated keys are what you need for the default,
# Caddy-fronted, bundled-Postgres topology. DOMAIN and ADMIN_DOMAIN MUST be
# two different hostnames — the same value on both makes Caddy refuse to
# start ("ambiguous site definition"); this is caught twice over: collhive.sh update's own preflight refuses to proceed if they match on an
# UPGRADE, and the backend container itself refuses to boot if they match
# on a FRESH install too (docker-entrypoint.sh — this section's own `docker
# compose up -d` below never runs collhive.sh at all, so that first check
# alone wouldn't have caught a first-time misconfiguration). DATABASE_URL and PUBLIC_URL are
# commented out on purpose — they derive sensible defaults from the values
# above; uncomment either only if you need to override it (see each
# variable's own comment). WEB_ALLOWED_ORIGIN is also commented out — left
# unset it defaults to empty (deliberately NOT derived from DOMAIN), and
# PUBLIC_URL's own fallback already covers the default topology; set it
# only if the chat origin needs to differ from PUBLIC_URL. Read the KEY
# CUSTODY warning at the top before generating anything — those two keys
# are set once and never rotated.

# Attachment storage — REQUIRED before the first `up -d`, not
# optional. BLOB_DATA_PATH (default ./data/blobs, next to this file) is a
# host directory Docker bind-mounts into the backend container; if it
# doesn't exist yet, the Docker daemon (running as root) creates it
# root-owned, and the backend runs as a non-root user (fixed uid/gid
# 10001:10001 — see backend/Dockerfile) that then cannot write to it — the
# container crash-loops on its own entrypoint check instead of starting.
# Create it with the right ownership FIRST — `collhive.sh update` does this
# automatically on every later upgrade, and `collhive.sh install` on a fresh
# one; a by-hand install (this one) needs
# it done by hand, once:
mkdir -p ./data/blobs && sudo chown -R 10001:10001 ./data/blobs
# No sudo / not root? There is no world-writable fallback (a world-LISTABLE blob root would let any local user on
# this host enumerate every attachment owner's user id) — get root or
# sudo access and run the command above; the stack will not start
# without it.

docker compose pull
docker compose up -d
```

There is no `--build`: the compose file has no `build:` sections, because you
are running images we built and tested rather than compiling your own.

> **Architecture: `linux/amd64` and `linux/arm64`.** The images are
> multi-platform, so `docker compose pull` fetches the right build for your
> host automatically — x86-64 servers and ARM hosts (Apple Silicon Macs, AWS
> Graviton) both run natively, with no emulation and no per-architecture tag
> to remember. If you want to confirm what you pulled:
>
> ```bash
> docker image inspect --format '{{.Architecture}}' ghcr.io/collhive/collhive-backend:prod
> ```

### Which tag am I getting?

| Tag | Points at |
|---|---|
| `X.Y.Z` | That exact release, permanently. **Use this** — the published compose pins it. |
| `:prod` | The most recently promoted release. Moves on each promotion. |
| `:latest` | Same as `:prod`. An untagged `docker pull` lands on the last *blessed* build, never on an untested one. |
| `:qa` | The most recent build, **not** promoted to production. Do not run this in production. |

A release is cut to `:qa` first, exercised, and only then promoted. Promotion
retags the **same image by digest** — production runs the identical artifact
that was tested, never a rebuild of the same source. The release notes list
the digests if you want to verify what you are running:

```bash
docker image inspect --format '{{index .RepoDigests 0}}' \
  ghcr.io/collhive/collhive-backend:prod
```

### Which version is running?

**Admin → Overview** shows it under the platform status: "CollHive 0.0.1 · commit … · built …". The version, commit and build time are baked into the backend image when a release is cut; nothing is configured. An image you built yourself (`docker compose build`) says "unreleased build". Admins can also ask the Studio Assistant, or call `GET /api/admin/system/version`. It is not public: an anonymous caller cannot learn the exact build.

### Upgrading a running deployment

```bash
./collhive.sh update
```

An old install may lack `collhive.sh` (and still carry the retired
`update.sh`, which an update removes). Download `collhive.sh` and `SHA256SUMS`
from the release page into the deployment directory (next to `.env`), check it,
then run it:

```bash
curl -fsSLO https://github.com/collhive/collhive/releases/latest/download/collhive.sh
curl -fsSLO https://github.com/collhive/collhive/releases/latest/download/SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS
chmod +x collhive.sh && ./collhive.sh update
```

Run from the deployment directory (where `.env`, `docker-compose.yml` and
`Caddyfile` already live). `collhive.sh` is a release asset — every release
attaches it alongside `docker-compose.yml`, `env.example` and `Caddyfile`
(see "Installing a published release" above); `collhive.sh install` puts it in
the install folder, and every successful update replaces it with the copy from
the release it installs, so you never need to fetch it again by hand.
A leftover `update.sh` in the folder is deleted by the update, with one line:
"Removed update.sh: it is retired; use ./collhive.sh update". Change any cron job
or script that calls `./update.sh` to `./collhive.sh update`, since the first
update deletes it. (Releases still attach a tiny `update.sh` that only runs
`collhive.sh update`, so that an older `collhive.sh` can update to them.)

Options: `./collhive.sh update 0.3.0` for a specific
version, `./collhive.sh update --qa` for the latest QA (prerelease) build instead of
the latest production one (see the downgrade note in step 2 below —
promoting a QA build can make a later `--qa` resolve BACKWARDS), `--dry-run`
to preview every command it would run without touching anything,
`--no-backup` to skip the pre-update dump, `--force`
to reinstall even if you're already on the target version,
`--allow-downgrade` to install an older version than what's running (refused
by default), `--accept-caddyfile` to break out of the Caddyfile
guard (step 5 below) when it can't resolve a baseline to compare against,
`--strict-probe` to make an unreachable hostname after the
upgrade fail the whole thing (step 7 below; off by default), `--verbose` to
print everything (below), and `--yes` (below). `./collhive.sh update --help`
lists all of them.

**What it prints.** One line per step, a tick when the step is done, and
nothing else:

```
CollHive update: 0.1.2 → 0.1.3 (QA)
  Answer check, definition settings, improve my prompt, …
  Release notes: https://github.com/collhive/collhive/releases/tag/v0.1.3

Update to 0.1.3? [y/N]: y
  ✓ Set the owner of the attachments folder (./data/blobs) to 10001:10001
  ✓ Downloaded and verified the release files
  ✓ Backed up the database (backups/pre-update-20261230-101500/collhive.dump)
  ✓ Pulled the new images (24 s)
  ✓ Started the new version
  ✓ Backend healthy (21 s)
  ✓ Reachable at https://chat.example.com and https://admin.example.com
CollHive 0.1.3 is running.
Backups: a dump only restores with the same PGCRYPTO_KEY and MESSAGE_ENCRYPTION_KEY that are in .env, and the attachments folder (data/blobs) is not in it.
  Keep both somewhere other than this server (see DEPLOYMENT.md "Backups"). This note is shown once.
Log: ./logs/update-20261230-101500.log
```

The versions appear once, the release notes as one line and a link. In a
terminal a step that takes a while is one line that counts the seconds in
place; without one (cron, CI, a pipe) there are no in-place updates, only the
finished lines, plus a plain progress line every 30 seconds for a long wait. A
problem that does not stop the update (a hostname that does not answer through
Caddy, a service that is not healthy, new settings your `.env` lacks) is one
`!` line. The backup reminders are shown the first time and not again (the
`.backup-reminders-shown` file in the folder records it; `install` creates it).

**The log file.** Everything else goes to `logs/update-<timestamp>.log` in the
deployment folder (`logs/install-<timestamp>.log` for `install`): the commands
run, Compose's own pull and start output, Caddy's output, every health poll,
the checksum lines and the reminders. It is created with mode `0600` because it
names your hostnames, it never holds a value from `.env` (keys, passwords) and
never the setup link, and the **last line of the output names it**, on success
and on failure. A run that did nothing (already up to date, declined at the
question, or stopped by a check before anything was written, such as a
refused downgrade or a failed preflight) keeps no log; once the first file is
written or an image is pulled, the log is kept.
`--verbose` (`-v`) prints all of it to the terminal as well, as the log holds
it. `--dry-run` writes no log and prints every command it would run.

**Interactive in a terminal.** When both stdin and stdout are terminals — for a
plain update, `--qa` or a version alike — `collhive.sh update` first shows the
version you are running and the target release (a one-line summary of its notes
and a link to them), asks "Update to X?" (default no), and then, for each
setting this release added to `env.example` that your `.env` lacks, shows its
comment and default and asks for a value. Enter keeps the default; the value is
appended to `.env` (written atomically, mode kept at 0600), and nothing is added
when the default is unset. A setting whose name suggests a secret is read
without echo and never shown back. Then the normal update runs. The other flags
(`--no-backup`, `--force`, `--allow-downgrade`, `--accept-caddyfile`,
`--strict-probe`) do not change whether it asks.

**Scripted and cron updates need no change.** Without a terminal (cron, CI, a
pipe) it asks nothing and runs with the same exit
codes as ever, and warns about new `env.example` settings instead of asking. Its output
is the short one above (and a warning when a release has no `SHA256SUMS`). For a run in a terminal that should not ask either, pass `--yes`: it
accepts the defaults and adds no new settings. `--dry-run` never asks.

The backend entrypoint runs `alembic upgrade head` before binding a port, so
schema migrations apply automatically and a failed migration aborts the
container rather than starting against a half-migrated database — this is
true whether you run `collhive.sh update` or the manual recipe below.

#### What collhive.sh update does

1. **Preflight** — `docker`/`docker compose` present, `.env`/
   `docker-compose.yml`/`Caddyfile` present in the current directory. If a
   sibling `docker-compose.override.yml` exists, every `docker compose`
   call this script makes from here on also passes `-f` for it — this script's own explicit `-f docker-compose.yml` would
   otherwise silently SUPPRESS Compose's normal auto-merge of that file
   (which only happens with no `-f` at all), so without this an operator's
   own override (a port remap, an extra service) was being ignored on
   every real invocation. `DOMAIN` and `ADMIN_DOMAIN` (read from `.env`)
   are checked next: if `caddy` is part of this deployment, both must be
   set; whenever both happen to be set at all (Caddy or not), they must
   also be different from each other, compared case-insensitively, and
   each must be a bare hostname — no scheme, no port (`chat.example.com`,
   not `https://chat.example.com` or `chat.example.com:8443`) — the same
   hostname on both makes Caddy refuse to start ("ambiguous site
   definition"), which every other container (and a naive health check)
   would otherwise miss entirely. The release lookups
   use GitHub's public API without any authentication, so no GitHub
   account, token or CLI is needed — only `curl` and `jq`. GitHub allows 60
   unauthenticated API requests per hour per IP address; if that limit is
   ever hit the script says so, and running it again later works.
2. **Resolve the target** — no argument: the newest production release
   (matching `promote-prod.yml`'s `:latest`); `--qa`: the newest QA
   (prerelease) build; `X.Y.Z`: that exact tag. Prints current → target
   (current is read from CONFIGURATION — `docker compose config`, falling
   back to the deployment's own `docker-compose.yml` on disk — never from a
   running container's state, so a crash-looping backend, e.g. one stuck
   behind a previously refused migration, is still correctly reported as
   whatever version it's pinned to, not silently skipped). If the target is
   OLDER than the current version (by SemVer), the update is **refused**
   unless `--allow-downgrade` — migrations only run forward, so an older
   backend against an already-migrated-forward database is very likely to
   break at startup; `--allow-downgrade` does not roll back the schema for
   you. Otherwise, exits `0` immediately if current already equals target
   AND the backend container is actually `running` (not crash-looping) —
   unless `--force`.
3. **Pre-update backup** (unless `--no-backup`) — first checks whether
   `postgres` is actually running (`docker compose ps --format '{{.State}}'
   postgres`). If it isn't — e.g. the stack was stopped
   (`docker compose stop`) before upgrading, a legitimate sequence that used
   to fail here with a misleading "pg_dump failed" — starts
   *just* postgres (`docker compose up -d postgres`) and waits up to 60s for
   its own healthcheck to report healthy before taking the dump; if it can't
   be started or never becomes healthy, the update dies naming the real
   cause and both remedies (start it yourself first — `docker compose up -d
   postgres` — and re-run, or pass `--no-backup` to skip the backup at your
   own risk). Postgres is left running either way — the later "Install" /
   "Pull, restart, wait for health" steps below bring up everything else
   regardless, and if the update fails before reaching them, the rollback
   block notes that postgres, once started for the backup, stays up rather
   than needing to be started again (its own `docker compose up -d postgres`
   line there is then a no-op unless you already ran the rollback's `down
   --remove-orphans` first). Once postgres is confirmed running, takes the
   same `pg_dump` pipeline "Backups" below documents, streamed to a `.tmp`
   file and renamed only on success (so a failed dump never leaves a 0-byte
   file behind), into `backups/pre-update-<stamp>/collhive.dump` — a `pg_dump`
   failure past this point is a real dump failure, not a "container wasn't
   even up" failure misreported as one. Reminder, not a copy: the dump is
   only meaningful under the SAME `PGCRYPTO_KEY` / `MESSAGE_ENCRYPTION_KEY`
   that are in `.env` right now — this script does not back those up
   anywhere; see "Backups" below for where they belong.
4. **Download the release assets** — `docker-compose.yml`, `Caddyfile`,
   `env.example`, `collhive.sh` and the release's `SHA256SUMS` —
   into a temp directory, then verifies each one actually landed and checks
   every asset against `SHA256SUMS` with `sha256sum -c`: a mismatch, or an asset
   the list has no entry for, stops the update before anything is installed. A
   release that carries `collhive.sh` but no `SHA256SUMS` is refused (and
   `install` always requires one); only an older release that predates
   `collhive.sh` (reached with `--allow-downgrade`) is let through with a
   warning, and it leaves the `collhive.sh` you have in place. In a terminal this step (and the
   questions about new settings) runs before the backup, as part of the
   interactive start above. Each asset is found by name in the release's
   metadata and downloaded from its public URL; a required asset the
   release lacks dies with its name. `env.example`
   specifically is looked for under three possible names (`env.example`,
   `default.env.example`, `.env.example`) since GitHub rewrites a
   leading-dot asset filename on upload — this repo's release workflow
   uploads it dot-free specifically to dodge that, but a release cut before
   that fix (or a future GitHub behaviour change) is still handled. Warns
   (doesn't fail) about any `KEY=` present in the new `env.example` but
   missing from your `.env`; a release with no `env.example`-equivalent
   asset at all just has nothing to warn against.
5. **Install** — the published `docker-compose.yml` is already
   version-pinned to the target release (`scripts/make-release-compose.py`
   substitutes `<name>:local` → `ghcr.io/…:<version>` at release time), so
   **`.env` is never touched** — unlike some other self-hosted apps'
   upgrade scripts, there is no image-tag line in `.env` for this script to
   edit. The Caddyfile-customisation guard (the rename hazard — see
   that section below) runs FIRST, before touching anything: it compares
   your current `Caddyfile` against a baseline — a dotfile it writes
   alongside it (`.caddyfile-installed-by-update.sh`) recording exactly what
   IT last installed, if this deployment has been updated by `collhive.sh update`
   before; otherwise, it downloads the Caddyfile from the release matching
   your CURRENTLY-installed version and compares against that instead
   (never assumes "unchanged" with no baseline to check). If it matches the
   baseline: backs up the current `docker-compose.yml`/`Caddyfile` to
   `<name>.bak.<timestamp>` (a fresh timestamp per run — the rollback block
   below names the exact files) and installs the new ones — the Caddyfile
   is written IN PLACE (`cat >`, not a `mv`), so the running `caddy`
   container's bind mount stays attached to the same file rather than being
   silently orphaned onto a deleted inode. If it DIFFERS: keeps yours
   untouched (and `docker-compose.yml` untouched too), writes the new one
   as `Caddyfile.new`, prints a full diff PLUS a second diff scoped to just
   the `reverse_proxy` lines that changed (so a real rename is
   easy to pick out from your own edits), and stops. If the baseline
   couldn't be resolved at all (GitHub unreachable or rate-limited, `--assets-dir` set, or
   the currently-installed release has no Caddyfile asset), the stop message says so
   explicitly and is worded differently from the "genuinely differs" case, since the advice differs
   too: **`./collhive.sh update --accept-caddyfile`** installs the release's
   Caddyfile without comparing it against anything and records it as the
   new baseline — use it once you've confirmed (by hand, or by reviewing
   `Caddyfile.new` from the failed run) that doing so is correct. Without
   it, an unresolvable-baseline deployment would otherwise be stuck: merging
   `Caddyfile.new` into your `Caddyfile` and re-running changes nothing,
   since there's still no baseline to resolve.
6. **Pull and restart** — `docker compose pull` (all three images, skipped
   under `--assets-dir`), then `docker compose up -d --remove-orphans` — the
   pull/up pair "Upgrading to the next release" below explains the
   `--remove-orphans` flag for. **A failure here (a bad tag, a registry
   outage, a Compose error) is never silent** — it goes straight to the same
   failure report as a health check failure (step 7).

   **The attachments folder is checked first, before anything is downloaded,
   swapped or pulled** (right after the question, in a terminal), so that
   failure leaves nothing to roll back. It creates `BLOB_DATA_PATH` (default
   `./data/blobs`) if it doesn't exist yet and gives it to `10001:10001` — the
   backend's fixed uid/gid — unless it is already theirs: plain `chown` first,
   then `sudo -n chown` (non-interactive; it never prompts, and works with a
   passwordless rule or a sudo login you already have; the line says "using
   sudo (it needed no password)"). **This is what makes the first upgrade
   introducing this mount not crash-loop** (without it, Docker creates the
   directory root-owned on first use and the non-root backend container can't
   write to it). If both fail and there is a terminal (and no `--yes`), it asks
   "The attachments folder must be owned by the backend's user (10001:10001).
   Run `sudo chown -R 10001:10001 <path>` now? [y/N]" and, on yes, runs that
   `sudo` interactively. With no terminal, with `--yes`, or on no, it prints
   just that command and exits non-zero — no log file, no rollback block, since
   nothing was changed (deliberately no `chmod 1777` world-writable fallback —
   that would make the directory world-*listable*, letting any local user on
   the host enumerate every attachment owner's user id).
7. **Apply the Caddyfile, wait for health, confirm Caddy is actually
   running, and (advisory) probe Caddy** — if `caddy` is part of this
   deployment and already running, reloads it (`caddy reload`, no
   container restart) so it actually picks up the file step 5 just wrote;
   skipped, not fatal, if there's no `caddy` service (e.g. "Replacing
   Caddy with an existing ingress" below). Then polls `GET /api/health`
   from *inside* the backend container (it publishes no port — see "What
   runs" above), the same way its own Docker healthcheck does, requiring
   `status: "ok"` in the body, not just a successful request — for up to
   10 minutes by default, automatically EXTENDED (up to an hour total) for
   as long as the backend's own log tail still shows an `alembic`
   migration running, so a genuinely slow migration isn't mistaken for a
   hang. Once the backend reports healthy, if `caddy` is part of this
   deployment, also confirms `caddy` itself is actually `running` (not
   restarting/exited) — `docker compose ps --format '{{.State}}' caddy`,
   polled for up to 30s — because the backend has no dependency on Caddy
   and reports healthy regardless, so a crash-looping Caddy (most commonly `DOMAIN` and `ADMIN_DOMAIN` resolving to the same
   hostname, which makes Caddy refuse to start with "ambiguous site
   definition"; or something else already holding port 80/443) would
   otherwise go unnoticed until a real client tried a hostname. **This
   check is fatal, not advisory** — unlike the reachability probe below —
   and prints the two likely causes and the last warnings or errors of Caddy's own
   log before failing. Once the backend is healthy and `caddy` is part of the
   deployment, also probes both `DOMAIN`/`ADMIN_DOMAIN` hostnames THROUGH
   Caddy if they're set in `.env` (`https://`, or `http://` if
   `PUBLIC_URL` is `http://`; `-k` under the "Internal / no public DNS"
   Local CA recipe) — but *this* probe is **advisory by default, not
   fatal**: the host running `collhive.sh update` often can't reach its own public
   hostname (no NAT hairpinning on most cloud hosts, split-horizon/internal
   DNS, or `curl` simply not being installed there), so an unreachable
   hostname prints a WARNING naming the likely cause and the upgrade still
   succeeds. Pass `--strict-probe` if you want that same failure to fail
   the whole update instead. On success: names any service that is not running
   and healthy (nothing when all are; there is no `docker compose ps` table) and
   the version now running, then does step 8. On a genuine failure
   (pull/up, backend health never reaching `ok`, Caddy never reporting
   `running`, or, only with `--strict-probe`, the Caddy reachability
   probe): prints, in this order, the reason, at most 20 lines of the
   backend's log that are warnings or errors (the backend logs JSON with a
   `level`, read with `jq`; a line that is not JSON is kept when it mentions an
   error or exception, and without `jq`, or with a log that has no JSON, the
   plain last 20 lines are shown instead; the access log is not) — a **refused
   migration** (e.g. `0099`'s persona-name collision guard above) surfaces
   here, since the backend never binds a port and every health poll fails
   until the window runs out — then a ready-to-paste rollback block, and as the
   last line the log file's path. The rollback block, in
   order: `docker compose down --remove-orphans` (stop everything before
   touching config, so a broken new version isn't churning mid-rollback,
   and so a rename release's now-differently-named services don't linger),
   restore the STAMPED `.bak.<timestamp>` files, `docker compose up -d
   postgres` + `pg_restore` (if a backup was taken — the pre-upgrade dump
   from step 3), then `docker compose up -d --remove-orphans`.
8. **Self-update** — replaces `collhive.sh` with the copy just downloaded,
   last, only once everything above succeeded, and removes a leftover `update.sh`.

`./collhive.sh update --assets-dir DIR` skips GitHub and the registry entirely,
taking the assets (and a `SHA256SUMS`, when the directory has one) from a local directory instead (requires an explicit
version — there's no release to resolve "latest"/`--qa` against) and
skipping `docker compose pull` too, on the assumption the referenced images
are already present locally. This is for offline installs and CI, not
something a normal upgrade needs. Because it can't reach GitHub, it also
can't resolve step 5's "no baseline yet" Caddyfile lookup — the very first
`--assets-dir` run against a deployment `collhive.sh` has never managed
before will always treat the Caddyfile as customised and stop; pass
`--accept-caddyfile` once you've confirmed the Caddyfile it's about to
install is correct (this is exactly what the CI docker-build job's own
smoke does, and what `scripts/test-collhive-sh.sh` exercises directly).

#### Manual upgrade (fallback)

`collhive.sh update` is the recommended path; the recipe it automates is still here
for when you'd rather not run a script (or are upgrading a deployment from
before this script existed):

```bash
# Replace docker-compose.yml AND Caddyfile with the ones from the newer
# release (merge Caddyfile by hand if you've customised yours — see
# "Upgrading to the next release" below for why both files matter), then:
docker compose pull
docker compose up -d --remove-orphans
```

**Migration `0099` refuses to apply if two existing personas
share a name case-insensitively (or whitespace-insensitively — `"
Finance "` collides with `"Finance"` too)** — the container exits with:

```
RuntimeError: Cannot add the personas.name uniqueness index (migration 0099): the following existing personas collide case-insensitively. Rename one of
each pair (PATCH /api/admin/personas/{id} or the admin portal) so every name is
case-insensitively distinct, then re-run `alembic upgrade head`:
  - 'Finance' (11111111-1111-1111-1111-111111111111), 'FINANCE' (22222222-2222-2222-2222-222222222222)
```

listing every colliding name/id pair. **Check before you upgrade** — run
this against the database you're about to migrate:

```sql
SELECT lower(btrim(name)) AS collides_on,
       array_agg(name ORDER BY name) AS names,
       array_agg(id ORDER BY name) AS ids
FROM personas
GROUP BY lower(btrim(name))
HAVING count(*) > 1;
```

Rename one of each pair (Admin Portal → Personas, or `PATCH
/api/admin/personas/{id}`) and re-run the upgrade; it never renames
anything for you. A refused upgrade is a no-op — the migration runs
inside a transaction, so the database is left exactly at the previous
revision (`alembic_version` unchanged, no index created) — safe to fix
the data and re-run `alembic upgrade head` as many times as needed.

**Read "Upgrading: never rotate keys" below before you touch `.env`.** Each
release ships a fresh `.env.example`; when reconciling it against yours you
are looking for newly added variables, never for values to regenerate.

**pydantic-ai 2.40.0.** The image installs from
`backend/requirements.lock` (`uv pip sync --require-hashes`), so this release
moves the running backend from `pydantic-ai==1.107.5` (what master's lock
actually resolves under the 1.x hold) straight to `pydantic-ai==2.40.0`
(and, transitively, `anthropic>=1.0.0`) the moment you pull it — no
separate action needed beyond the normal `docker compose pull && docker
compose up -d` above. The 1.x hold existed because pydantic-ai 2.x's
`RunUsage.cost: Decimal | None` broke JSONB audit persistence
(`audit_tool_calls.token_usage`) on every real, priced-model turn — silently,
since the write is fire-and-forget and `TestModel`/`FunctionModel` never
populate `cost`, so no automated test could see it either. This is fixed
with a Decimal-coercing chokepoint in `backend/agents/llm.py`
(`_usage_to_jsonable`/`_coerce_decimals`) that every usage-serialising call
site now goes through — see `ARCHITECTURE.md`'s note under §Agent Trace
Stream Event Types for the full mechanism. Because the failure mode is
invisible to the mocked-model test suite by construction, verify it once
against your own real provider after upgrading: run
`scripts/smoke-priced-model.py` (see its header for prerequisites and usage)
and confirm it prints `PASS` with a non-null `token_usage.cost` on the
`audit_tool_calls` row it finds.

### Definition sources: what the backend must reach (migration `0180`)

Admin → System → Definition sources lists the places CollHive imports workspace and service definitions from. No source is configured by default.

- **The backend process fetches a source itself**, over HTTPS, when an admin opens the catalogue or presses Refresh. It does not go through the egress proxy, which serves only sandboxes.
- **Network access.** A backend with no outbound internet can still use an internal mirror on a private address. The mirror must have a certificate the backend trusts.
- **Refused addresses:** loopback, link-local and cloud metadata addresses, and CollHive's default sandbox and egress subnets. If you changed `ENVIRONMENT_SANDBOX_NETWORK_POOL`, its range is not in that list.
- **Air-gapped installs** use Import from file instead.

### Phone and desktop notifications: what the backend must reach (migration `0224`)

The employee chat can send a notification to an employee's phone or desktop (Admin → System → Chat & Data → "Phone and desktop notifications", on by default). It uses standard Web Push: the **backend process** posts each notification, encrypted for the device, to the push service of the employee's browser. It does not go through the egress proxy, which serves sandboxes only.

- **Outbound HTTPS (443) to the browsers' push services.** The address is whatever the device's browser registered, so the list is not fixed. The common ones: `fcm.googleapis.com` (Chrome, Edge, Brave and other Chromium browsers, Android), `updates.push.services.mozilla.com` (Firefox), `*.push.apple.com` (Safari, iPhone and iPad, macOS), `*.notify.windows.com` (Windows). Allow `*.googleapis.com`, `*.push.services.mozilla.com`, `*.push.apple.com` and `*.notify.windows.com` if your firewall filters by name. Nothing inbound is needed.
- **No internet from the backend** means no notifications; chat is unaffected and the sidebar dot still works. Turn the switch off to hide the item.
- **The backend refuses to post to an address that is not public**: a subscription naming an `http://` URL, a port other than 443, an IP address in a private, loopback or link-local range (in any spelling, including `127.1` and `0x7f.0.0.1`), or a name with no dot or ending in `.local` / `.internal` is refused. The check runs again at every send, which also resolves the name and refuses it when any answer is not a public address (so a public name that points inward is refused); the request is then made to the checked address with the name kept for TLS, and a device that fails the check has its subscription deleted. A whole send is cut off after `PUSH_SEND_TIMEOUT_SECONDS` however slowly the push service answers. The addresses are tried in turn (an unreachable IPv6 one falls through to IPv4) within that time. **The push services' names must resolve to their public addresses from the backend**: split-horizon DNS that answers with a private address (a proxy or mirror inside your network) makes every send refuse and drops the device's subscription. An IPv6 address that only wraps an internal IPv4 one (`::ffff:` or NAT64 `64:ff9b::/96`) is judged as that IPv4 address. `PUSH_ALLOW_LOCAL_ENDPOINTS=true` lifts this for a local test stub; it is read only when `ENVIRONMENT` is a development one and never belongs in a real install.
- **The install's VAPID key pair** is generated on first use and stored in the database (the private half encrypted with the platform key). Both are under `PGCRYPTO_KEY` like the other platform credentials, and the credentials rekey re-encrypts them with the rest; restoring a database under a different `PGCRYPTO_KEY` leaves the registered devices unreadable (the employees turn notifications on again). Backing up the database backs up the key pair.
- **iPhone and iPad** deliver notifications only to the chat added to the Home Screen (iOS 16.4 or later), which needs HTTPS (see "Installing the apps on a phone or desktop").
- What is stored per device: the encrypted subscription, three on/off choices, a label such as "Safari on iPhone", and two times. No IP address, no fingerprint. A device is deleted when the employee turns it off or signs out on it, when the user is deactivated, and when the push service reports it gone.

### Shutdown grace period and the audit-write drain

`docker compose up -d`/`down`/a rolling restart sends the outgoing
container SIGTERM, and Docker's default `stop_grace_period` is **10
seconds** — this compose file sets no override, so that default applies.
On SIGTERM the backend's FastAPI lifespan cancels its background loop
task(s) — one or two top-level tasks depending on `PROCESS_ROLE`/
`WORKER_ROLES` (`all` mode, the shipped default, still starts
and cancels every one of the original six loops, just nested one level
differently — see ARCHITECTURE.md's "Process roles" section), waits up to
`LOOP_SHUTDOWN_TIMEOUT_SECONDS` (3s, `backend/constants.py`) for them to
actually finish unwinding (a loop's own cancellation handler that hangs —
e.g. a stuck DB call — logs one WARNING naming it and is left behind rather
than blocking shutdown further), cancels any in-flight manual/webhook
automation run (closing its row as `error` rather than leaving it
`running`), then drains every still-pending fire-and-forget audit/trace
write (`backend.telemetry.writer.drain_pending_writes`, capped at
`AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS` — 5s) before disposing the database
engine. Between the two, it removes its own `process_activity` row, capped at `PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS` — 1s. **Total
worst-case budget: 3s + 1s + 5s = 9s**, deliberately kept below Docker's 10s
grace window with ~1s of headroom for the rest of shutdown (`stop_bus()`,
engine disposal, uvicorn's own exit) — if you raise either constant, or
lower `stop_grace_period` in your own compose override, re-check that this
arithmetic still leaves headroom, or a slow write/hung loop can be
SIGKILLed mid-shutdown instead of completing.

## First boot: local accounts (bootstrap admin)

CollHive can run with SSO only, local accounts only, or both
(`tenant_config.auth_sources`) — see [ARCHITECTURE.md §Identity — Local
Accounts](ARCHITECTURE.md#identity--local-accounts) for the
full design. If you have no IdP wired up yet (or want a recovery path in
case your OIDC config ever locks everyone out), set one env var before
first boot:

```bash
# in .env, before `docker compose up -d`
BOOTSTRAP_ADMIN_EMAIL=admin@example.com
```

On first boot the backend creates that account and logs a one-time setup
link at INFO:

```bash
docker compose logs backend | grep 'BOOTSTRAP ADMIN SETUP LINK'
```

The link is `{PUBLIC_URL}/setup/{token}` — the employee web app's own
setup page, reachable with no session (PUBLIC_URL is the employee web
app's host in this topology; see the `PUBLIC_URL` warning above). The same
token also works at `https://{ADMIN_DOMAIN}/admin/setup/{token}` on the
admin portal, if you prefer to set the password there instead. Either
page sets the SAME password; **sign-in itself always happens at the
admin portal**
(`https://{ADMIN_DOMAIN}/admin/login`) for this account, since it's an
admin.

Missed the link, or need a new one? Run it any time — idempotent, safe to
re-run:

```bash
docker compose exec backend python -m backend.cli bootstrap-admin --email admin@example.com
```

Exactly one bootstrap admin account can ever exist (enforced in schema —
`users.is_bootstrap_admin`, a partial unique index). Re-running the CLI
with a *different* email does not create a second one; it re-issues a
fresh link for the existing account and says so.

**Production will not boot with no way to sign in.** If
`tenant_config.auth_sources` is `local` (the fresh-install default when no
`OIDC_ISSUER` is configured) and neither an active local admin nor
`BOOTSTRAP_ADMIN_EMAIL` exists, the backend refuses to start rather than
come up with a login form nobody can use. If `auth_sources` includes
`oidc`, the backend does NOT refuse to boot in that situation (SSO is
still a way in) — it logs a WARNING instead, since the OIDC-lockout
recovery path (signing in as the bootstrap admin) is unavailable until one
is minted.

## Building from source (development)

Use this when you are working *on* CollHive. To *run* CollHive, use the published
release above — it needs no toolchain and no source checkout.

```bash
cp .env.example .env
# Edit .env — fill in every required value. DATABASE_URL and PUBLIC_URL
# are commented out on purpose: they derive sensible defaults from
# POSTGRES_USER/PASSWORD/DB and DOMAIN, so leave them commented unless you
# need to override one. WEB_ALLOWED_ORIGIN is commented out too — left
# unset it defaults to empty (deliberately NOT derived from DOMAIN) and
# PUBLIC_URL's own fallback already covers the default topology; set it
# only if the chat origin differs from PUBLIC_URL. See the file for the
# boot-guard list and the PGCRYPTO_KEY / MESSAGE_ENCRYPTION_KEY key-custody
# warning at the top (read it before generating anything — those two keys
# are never rotated).

docker compose -f docker-compose.prod.yml up -d --build
```

**What the three images contain, and keeping the build context lean**
the `backend` image's runtime stage COPYs only
`alembic.ini` + `backend/` (see `backend/Dockerfile`); `admin` (built from
`apps/admin/Dockerfile`) and `web` (built from `apps/web/Dockerfile`)
COPY only their Next.js `standalone` output, `.next/static`, and (`admin`
only) `public/` — `docs/`, tests, and e2e specs never reach a
runtime image regardless of what the *builder* stage sees. The builder
stage of both Next Dockerfiles does `COPY . .`, though, so anything not
excluded by the root `.dockerignore` still inflates the build context sent
to the daemon and that builder layer, even though it's discarded before
the final image. Root `.dockerignore` trims that context (docs/
scripts/tests/e2e/READMEs/lint configs — none of which any build step
reads); to check its effect without a real `docker build` (for a machine
without Docker — see `scripts/docker-context.py`'s docstring),
run `python scripts/docker-context.py`, which re-implements Docker's
`.dockerignore` matching rules to print the context's file count and
total size and to verify every Dockerfile's `COPY` sources — and
everything the two Next builder stages actually trace — survive it.

On success: Postgres boots, the
backend runs `alembic upgrade head` and refuses to start if migrations fail
(see `backend/docker-entrypoint.sh`), both Next.js apps come up, and
`https://<ADMIN_DOMAIN>` / `https://<DOMAIN>` are reachable through Caddy.
Check backend health **through the proxy**, not by publishing its port:

```bash
curl https://<DOMAIN>/api/health
```

(`./Caddyfile` routes `/api/*` directly to `backend:8000` on both hostnames
— see "Exposing the backend for native clients" below — so this works
without exposing the backend's own port. Both `admin` and `web` also
carry their own Next.js `rewrites()` to the backend as a fallback/local-dev
mechanism, but in this compose topology Caddy intercepts `/api` and `/ws`
before either Next.js app ever sees them.)

`docker ps` should show `backend` with no `0.0.0.0:PORT->8000/tcp` mapping —
that's the security default working as intended, not a misconfiguration.

## Using an external Postgres

The bundled `postgres` service exists so the stack works out of the box.
Left unset, `DATABASE_URL` is derived by `docker-compose.prod.yml` from
`POSTGRES_USER`/`POSTGRES_PASSWORD`/`POSTGRES_DB` above, pointed at that
bundled service — you do not need to set it for the default topology. Set
it explicitly only to point at a managed instance instead:

```bash
# .env
DATABASE_URL=postgresql+asyncpg://user:pass@your-managed-host:5432/collhive
```

Either remove the `postgres` service block from `docker-compose.prod.yml`
or leave it running unused (the backend won't touch it once `DATABASE_URL`
points elsewhere). The target database needs `CREATE EXTENSION pgcrypto` to
succeed — migration `0001_initial_schema.py` runs `CREATE EXTENSION IF NOT
EXISTS pgcrypto` automatically, but a locked-down managed Postgres may
require your DBA to pre-create the extension or grant the privilege.

## Exposing the backend for native clients (Electron / mobile)

`./Caddyfile` routes `/api/*` and `/ws/*` to `backend:8000` on **both**
`{$DOMAIN}` and `{$ADMIN_DOMAIN}` by default — not an opt-in step; see the
"Why these are not an opt-in" comment in `./Caddyfile`'s
"Routing model: SUBDOMAINS" section for why. No extra configuration is
needed:

- **Browsers** (the employee web app, admin portal) never talk to the
  backend directly either way — they load a Next.js app from Caddy, and
  that app makes its own `/api`/`/ws` calls against its own origin, which
  Caddy now routes straight to the backend before the request ever
  reaches the Next.js server.
- **Electron / mobile clients**, which connect directly to the backend's
  "workspace URL" rather than through a frontend, can simply be pointed at
  `https://<DOMAIN>` — no extra port, no separate opt-in step, no Caddyfile
  edit required.

This was chosen over routing through each Next.js app's own `rewrites()`
because CollHive depends heavily on WebSocket (employee chat, the admin
assistant, the local MCP relay) and a Next.js standalone server proxying a
WebSocket *upgrade* in production has not been verified end to end — Caddy
proxies WS upgrades natively, so routing here removes that risk class
entirely rather than leaving it to be discovered later. The `rewrites()` in
both apps remain in the code as: (a) what local `npm run dev` still uses
(no Caddy in that flow), and (b) a fallback if one of these images is ever
run without Caddy in front of it — see "Replacing Caddy with an existing
ingress" below, and the build-time-`BACKEND_URL` constraint two sections
down.

If you have no Caddy in the request path at all (e.g. you deleted the
`caddy` service for a corporate ingress — see below), you must expose the
backend some other way for native clients: publish its own port by adding
`ports: ["8000:8000"]` to the `backend` service and terminate TLS for it
yourself, or route your own ingress's `/api` + `/ws` to `backend:8000`.
This is a real security-boundary change — the backend holds the
decrypted-credential path (OAuth tokens, LLM provider keys) — do it
deliberately, not as a default.

## Trusted reverse proxy: FORWARDED_ALLOW_IPS

The backend's local-login rate limiter (`backend/auth/rate_limit.py`) keys
its per-IP bucket on `request.client.host`. Behind ANY reverse proxy
(including the bundled Caddy), that value is the proxy's own address
unless uvicorn is told to trust `X-Forwarded-For` from it — otherwise every
browser's login attempts land in the SAME bucket, and a handful of
legitimate sign-ins (including the bootstrap admin's own OIDC-lockout
recovery login) can exhaust the whole deployment's login budget.

Set `FORWARDED_ALLOW_IPS` in `.env` to the address(es) uvicorn should trust
X-Forwarded-For from (passed straight through as `--forwarded-allow-ips`;
see `backend/docker-entrypoint.sh`). In this compose topology, the
backend's own container publishes no port (see the file header at the top
of `docker-compose.prod.yml`), so Caddy is the ONLY thing that can ever
reach it — trusting every peer that connects to the backend is equivalent
to trusting Caddy specifically:

```bash
FORWARDED_ALLOW_IPS=*
```

If you'd rather scope it to Caddy's actual container address (it isn't
fixed across restarts on the default compose bridge network, so this needs
a re-check after any change to the compose file's network config):

```bash
docker compose exec backend getent hosts caddy   # or: docker inspect <caddy-container> | grep IPAddress
FORWARDED_ALLOW_IPS=<that address>
```

Left unset, it defaults to `127.0.0.1` (uvicorn's own default) — safe with
no proxy in front, but under this compose topology every login attempt
then shares one rate-limit bucket keyed to Caddy's address. This is a
correctness/availability setting, not a security boundary on its own — the
real security boundary is still "the backend publishes no port" (unchanged
by this section).

## Installing the apps on a phone or desktop

The employee chat and Studio are installable web apps: the browser offers "Install" or "Add to Home Screen", and the app then opens in its own window. **Installing needs HTTPS**, which the shipped Caddy provides (a browser only offers it, and only registers the service worker, on `https://` or `localhost`). Each app is on its own hostname (`DOMAIN` and `ADMIN_DOMAIN`), so each installs separately.

A new release updates installed apps on their next navigation: the page registers a worker whose URL carries the release's build id, the browser replaces the old worker, and the new one deletes the old release's caches. The release images get the build id from the `RELEASE_COMMIT` build argument (`release-qa.yml` sets it). An image built from source without it (the build context has no `.git`) gets a fresh random id on every build, so each build is a new release to the installed apps. The service worker keeps no API response or page on the device; see ARCHITECTURE.md.

## Replacing Caddy with an existing ingress

Delete the `caddy` service from `docker-compose.prod.yml` and route to the
containers directly instead:

- `admin:3000` — admin portal
- `web:3001` — employee web app
- `backend:8000` — backend (add your own `/api` + `/ws` routes if you need
  native-client support; keep it off the public internet otherwise)

Add `ports:` mappings (or your ingress's own service-discovery mechanism)
to whichever of the three services your ingress needs to reach.

### Constraint for anyone assembling their own compose file (matters)

`BACKEND_URL` is baked into each Next.js app's server bundle at **image
build time**, not read at container start (see "Known risk areas" #3
below). A **published, prebuilt** `collhive-studio` / `collhive-web` image —
a later deliverable, not this phase — will therefore carry
whatever `BACKEND_URL` was set when CollHive built it, almost certainly
`http://backend:8000` (this repo's Dockerfiles' default). That means: **the
backend service must be named `backend`** in any compose file that uses our
published web images, or the Next.js `rewrites()` fallback described above
will point at a hostname that doesn't exist on your network.

With the Caddy `/api` + `/ws` routes active by default (see "Exposing the
backend for native clients" above), this is **not load-bearing** in the
compose topology this repo publishes — Caddy intercepts those paths before
they reach the Next.js server, so the baked-in `BACKEND_URL` never actually
gets used for browser traffic here. It only becomes load-bearing if you
delete Caddy (this section) or otherwise bypass it, or once published
images are offered without a from-source rebuild option. Flagging this now
so the docs for published images document (or `--build-arg`-override) it explicitly rather
than someone rediscovering it via a silently-broken `/api` call.

## Internal / no public DNS

Caddy's automatic HTTPS needs the ACME HTTP-01 challenge to reach this host
from the public internet. For a deployment with no public DNS (an internal
network, a lab environment), you have two options. (A `:80`-block variant does **not**
work: two site blocks sharing the literal address `:80` is a duplicate-address
parse error — see caddyserver.com's Caddyfile-concepts docs; Caddy refuses to
start.)

1. **Local CA (recommended if clients can be told to trust it).** Add
   `tls internal` inside each site block in `./Caddyfile` to use Caddy's own
   internal CA instead of Let's Encrypt. Site addresses stay as
   `{$DOMAIN}` / `{$ADMIN_DOMAIN}` (still two distinct hostnames, so no
   address collision). Clients need to trust Caddy's local CA cert, or
   click through the browser's self-signed-certificate warning.
2. **Plain HTTP.** Change each site address to include an **explicit
   `http://` scheme** — e.g. `http://{$DOMAIN} { ... }` and
   `http://{$ADMIN_DOMAIN} { ... }` — NOT a bare `:80`. An explicit scheme
   on a site address disables Caddy's automatic HTTPS for that site
   entirely (verified against caddyserver.com's Caddyfile-concepts docs),
   and the two addresses (`http://{$DOMAIN}`, `http://{$ADMIN_DOMAIN}`)
   are still distinct, so there's no duplicate-address error. Only do this
   on a network you trust — everything, including the session cookie and
   any Bearer tokens, travels in plaintext.

Either way:

- Both hostnames still need to *resolve* for clients even without public
  DNS — add `/etc/hosts` entries on every machine that needs to reach the
  stack (`<proxy-ip> chat.example.com admin.example.com`, using your real
  `DOMAIN`/`ADMIN_DOMAIN` values), or run an internal DNS server.
- Set `ENVIRONMENT=development` **explicitly** in `.env` — do NOT leave it
  unset/blank. See the `ENVIRONMENT` comment in `.env.example` for why: a
  blank value is not the same as "unset" here because
  `docker-compose.prod.yml` reads it as `${ENVIRONMENT:-production}`, and
  Compose's `:-` substitutes the default for an empty value too, not just a
  missing one — so a blank `.env` entry still resolves to `production`
  inside the container. That then fails two ways in this mode: the
  backend's startup guard refuses to boot on the `http://` `PUBLIC_URL`
  this mode needs (`backend/services/tenant_config.py`'s `check_public_url_safety`, called from `backend/main.py`'s lifespan, https://
  is only required when `ENVIRONMENT` is `production`/`prod`), and
  `backend/auth/session.py`'s `_is_secure()` marks the employee web app's
  session cookie `Secure` over plain HTTP, which the browser then
  silently drops.
- Set `PUBLIC_URL` explicitly to `http://` (matching whichever scheme you
  picked above for `DOMAIN`'s site block) — this is the one case where you
  must override it. Left unset, `docker-compose.prod.yml` now defaults
  `PUBLIC_URL` to `https://${DOMAIN}`, which is right for the normal
  Caddy-with-ACME topology but wrong for this plain-HTTP mode.

Caddy syntax claims above (scheme-prefix disabling automatic HTTPS,
duplicate-address parse errors, the `email` global option requiring a
non-empty argument) were checked against Caddy's own docs before writing
them, since no `caddy` binary was available to run
`caddy validate`: <https://caddyserver.com/docs/caddyfile/concepts> and
<https://caddyserver.com/docs/caddyfile/options>. Reading the docs is not a
substitute for actually running the Caddyfile. This plain-HTTP mode HAS
now been run successfully (2026-08-21); the HTTPS/ACME variants have not — see
the status note at the top of this document.

## Process roles: splitting the background loops from the web tier

The shipped `docker-compose.prod.yml` is unchanged in shape — one `backend`
service, `PROCESS_ROLE` unset — and that default (`all`) is exactly the
original behaviour: one process serves HTTP and runs every background loop
(the manifest refresher, five reapers, incl. the daily orphan-blob sweep, and the automation scheduler). **Do
this for a first install; only split if you actually need to scale.** This
section is the reference for what's shipped; for the full picture — the
three shapes end to end, diagrams, and how to move between them with no
downtime — see the [scaling guide](docs/guides/scaling.md).

For anyone assembling their own compose file (see the constraint note
above): `PROCESS_ROLE` ∈ `all` (default) · `web` · `worker`, and a `worker`
process additionally reads `WORKER_ROLES` (comma list of `housekeeping`,
`scheduler`, `orchestrator`, `chat`; default `housekeeping,scheduler`). `all` and `web` never read `WORKER_ROLES`.
Running the ASGI app (`uvicorn backend.main:app`) with `PROCESS_ROLE=worker`
is refused outright at startup (one CRITICAL line) rather than silently
serving HTTP from a role that isn't supposed to — always use
`python -m backend.worker` for a `worker`-role process.

| `PROCESS_ROLE` | Serves HTTP | Runs loops |
|---|---|---|
| `all` (default, unset) | Yes | Both groups, unconditionally |
| `web` | Yes | None |
| `worker` | No | Per `WORKER_ROLES` |

Chat turns follow the same split: `all` runs a chat runner in-process, `web` runs **no** chat turn (it stores prompts and relays frames), and a `worker` runs one when `WORKER_ROLES` names `chat`. See "Chat runners" below.

**Housekeeping is leader-locked, always** — the manifest refresher and the
five reapers are not multi-instance-safe (two instances running them would
double every sweep), so before starting them any process (`all` mode
included) takes a session-level Postgres advisory lock — held with no open
transaction, so it never pins the cluster's VACUUM horizon — and simply
waits its turn if another instance already holds it. A liveness watchdog
re-verifies the lock every few seconds while leading, so a dropped
connection (a graceful stop, a crash, a Postgres restart/failover, or an
admin `pg_terminate_backend`) hands leadership to a waiting instance
cleanly, with no window where two instances both run the loops at once.
**The automation scheduler needs no such lock** — it claims work with
`FOR UPDATE SKIP LOCKED` and the per-automation run lock, so N
`scheduler`-role instances scale out safely.

### The opt-in split

Add a `worker` service and switch `backend` to `web` mode:

```yaml
services:
  backend:
    # ... unchanged image/build/environment from the shipped file ...
    environment:
      PROCESS_ROLE: web
    # Optional: scale HTTP capacity now that this instance runs no loops.
    # Migrations STILL run from this service (PROCESS_ROLE=web, not
    # worker) even with a custom command — see "Migrations" below.
    command: ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000",
              "--workers", "4", "--proxy-headers",
              "--forwarded-allow-ips=${FORWARDED_ALLOW_IPS:-127.0.0.1}"]

  worker:
    image: collhive-backend:local   # same image as `backend` — no separate build
    restart: unless-stopped
    depends_on:
      backend:
        condition: service_started   # backend's entrypoint runs the migrations
    environment:
      DATABASE_URL: ${DATABASE_URL:?Set DATABASE_URL in .env}
      PGCRYPTO_KEY: ${PGCRYPTO_KEY:?...}
      MESSAGE_ENCRYPTION_KEY: ${MESSAGE_ENCRYPTION_KEY:?...}
      # ... every other env var the backend service needs, same values ...
      PROCESS_ROLE: worker
    command: ["python", "-m", "backend.worker"]
    deploy:
      replicas: 1   # exactly one — WORKER_ROLES defaults to both groups
    volumes:
      - backend_logs:/app/backend/logs
      # SAME BLOB_DATA_PATH mount as the backend service, SAME container
      # path — this instance runs the housekeeping
      # group (the reaper's delete-before-cascade wiring and the daily
      # orphan-blob sweep both need write access to the identical files
      # the backend service writes). `worker-scheduler` below needs it too:
      # the entrypoint checks this directory for every worker.
      - ${BLOB_DATA_PATH:-./data/blobs}:/data/blobs
```

This `worker` runs housekeeping and the scheduler only (the `WORKER_ROLES` default). **Chat turns and environment builds need their own roles in a split:** turn on the shipped `chat-runner` service (see "Chat runners" below), and add `orchestrator` to this worker's `WORKER_ROLES` (and the `sandbox` network) when you use environments or services. The [scaling guide](docs/guides/scaling.md) shows the complete shape.

`--forwarded-allow-ips=${FORWARDED_ALLOW_IPS:-127.0.0.1}` above reuses the
SAME variable `docker-compose.prod.yml` already passes to the `backend`
service and this doc's own "Trusted reverse proxy" section tells you to
set — do not hardcode `*` (or any other value) here independently of it,
or an operator who set `FORWARDED_ALLOW_IPS` for the shipped service
silently gets a different value on this custom command.

`replicas: 1` on `worker` is the safe default: with `WORKER_ROLES` unset it
runs BOTH loop groups, and the housekeeping leader lock means a second
`worker` replica would just sit waiting its whole life — harmless, but
pointless. Scale-out is a SECOND, separate service instead, once you
actually have enough automations that one scheduler instance is the
bottleneck:

```yaml
  worker-scheduler:
    image: collhive-backend:local
    restart: unless-stopped
    environment:
      # ... same DB/key env vars as worker above ...
      PROCESS_ROLE: worker
      WORKER_ROLES: scheduler
    command: ["python", "-m", "backend.worker"]
    deploy:
      replicas: 3   # scale this number with load — safe at any count
    volumes:
      - backend_logs:/app/backend/logs
      # Required: the entrypoint checks the attachment directory for every
      # worker, and refuses to start without it.
      - ${BLOB_DATA_PATH:-./data/blobs}:/data/blobs
```

Every service above (`web`-mode `backend`, `worker`, `worker-scheduler`)
needs the same `DATABASE_URL`/`PGCRYPTO_KEY`/`MESSAGE_ENCRYPTION_KEY` as the
`backend` service in the shipped file — copy its full `environment:` block
rather than hand-picking a subset. Pool sizing (`DB_POOL_SIZE`) is computed
automatically for each — see "Pool sizing" below; you do not need to set it
yourself unless you want to override the computed default.

### Migrations: exactly one command runs them

`backend/docker-entrypoint.sh` runs `alembic upgrade head` before `exec`-ing
its command, **except** when `PROCESS_ROLE=worker` — a `worker` process
never migrates; it WAITS for the schema to reach head instead (see
"Worker startup" below), since two containers racing `alembic upgrade
head` at once is its own hazard. This means:

- The `backend` service above (`PROCESS_ROLE=web`, even with the custom
  `command:` overriding its uvicorn invocation) still migrates — the
  entrypoint branches on `PROCESS_ROLE`, not on whether a command was
  given, so overriding the command does NOT skip migrations as long as
  `PROCESS_ROLE` isn't `worker`.
- `worker` and `worker-scheduler` above (`PROCESS_ROLE=worker`) never
  migrate, regardless of command.
- In the shipped, unsplit `all`-mode deployment, the one `backend` service
  both migrates and runs everything.

So exactly one thing in this topology ever runs `alembic upgrade head` —
the `backend` service, whatever its `PROCESS_ROLE`/command — and `worker`'s
own `depends_on: backend: condition: service_started` is accurate as
written: it only ever waits behind the service that actually migrates.

### The web-mode warning

A `web`-mode instance runs zero loops itself, but WATCHES for a leader: if
no housekeeping leader is visible after 60 seconds, it logs one WARNING
(`docker compose logs backend | grep 'No housekeeping leader'`) — the
signal that you forgot to start (or misconfigured) the `worker` service. No
warning ever fires in `all` mode (the shipped default), since that mode
always runs housekeeping itself. This warning fires once per process
start, not periodically — restarting the `web` replica re-arms it.

### Worker startup

`backend/worker.py` waits for the database schema to reach the Alembic
migration head before starting any loop, POLLING rather than exiting on
"not yet migrated" — bounded by `WORKER_SCHEMA_WAIT_RETRIES` /
`WORKER_SCHEMA_WAIT_POLL_SECONDS` (60 attempts × 5s = up to 5 minutes by
default, generous for a fresh install applying its full migration
history; raise `WORKER_SCHEMA_WAIT_RETRIES` further if yours is
unusually large) — the `backend` service's own entrypoint is what
actually runs `alembic upgrade head` (see "Migrations" above), and the
two containers can start in either order.

### Worker shutdown

`backend/worker.py` handles `SIGTERM`/`SIGINT` with the SAME sequence as
the web tier's own ASGI lifespan shutdown (see "Shutdown grace period"
above, one level up): cancel its loop task(s) AND cancel every in-flight
manual/webhook automation run, TOGETHER in one bounded phase
(`LOOP_SHUTDOWN_TIMEOUT_SECONDS`) → remove its `process_activity` row
(`PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS`) → drain pending audit/trace writes
(`AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS`) → dispose its DB engine. Same ~9s
worst-case budget (3s + 1s + 5s), same headroom under Docker's default 10s
`stop_grace_period` — the loop-cancel and run-cancel steps deliberately
share ONE bounded wait rather than running as two sequential ones, which
would total 11s and risk a SIGKILL mid-drain.

An in-flight run cancelled WITHIN that bounded wait is closed as `error`
(a fixed message distinguishing "interrupted by a restart" from an actual
run failure) before the wait returns. One that doesn't finish inside the
bound is logged and left running — NOT closed by this path — and falls
back to the abandoned-run reaper to close later, the same
backstop a hard `SIGKILL`/OOM (which skips this graceful path entirely)
already relied on.

### Pool sizing

Both the web tier (`all`/`web`) and a `worker` size their own DB
connection pool automatically at startup, computed directly from the
resolved `PROCESS_ROLE`/`WORKER_ROLES` — you do not need to set
`DB_POOL_SIZE` yourself unless you want to override the computed default
(which always wins when set):

- **`all` / `web`** — `DB_POOL_SIZE = RUN_CONCURRENCY_LIMIT (env var,
  default 8) + POOL_HEADROOM (2) = 10 by default`. Raising
  `RUN_CONCURRENCY_LIMIT` raises this tier's pool by the same amount, so
  re-check `max_connections` (below) when you tune it. Manual/webhook "Run now" triggers execute on
  THIS tier (never on a `worker`, which serves no HTTP), and one
  such run pins ONE pool connection for its whole duration (including the
  model call) — `RUN_CONCURRENCY_LIMIT` is also the hard cap
  `backend.automations.manual_run.start_manual_run` enforces on how many
  of those a single process runs at once (beyond it, a "Run now" gets a
  409 if that specific automation is already running, or a 429 if the
  WHOLE PROCESS is at its limit — never a raw pool-exhaustion error).
- **`worker`** — `DB_POOL_SIZE = (1 if housekeeping) + (1 if scheduler) +
  POOL_HEADROOM (2)` — 4 by default (both roles). Each loop group needs
  at most ONE concurrently-held connection: the leader lock's own
  persistent connection, and the scheduler's claim batch's own single
  held connection (the batch processes its claimed trigger steps
  SEQUENTIALLY, not concurrently).

### The live bus

Every `all`/`web` process keeps ONE dedicated Postgres connection open for `LISTEN` (and publishes with short statements on its normal pool). This is how a tab on one copy of the backend follows, stops and answers a chat turn that runs on another copy, sees the sidebar dots of turns running elsewhere, and how a turn on one copy reaches the desktop app connected to another. Nothing to turn on: it starts with the process, uses `DATABASE_URL`, and `GET /api/health` reports `checks.bus`: `ok` only while a test notification sent by the process to itself comes back through the LISTEN connection (checked after every connect and every 30 s); `down` makes the status `degraded`, and the shipped compose healthcheck follows it. Behind PgBouncer in transaction mode LISTEN "succeeds" and delivers nothing - that shows as `bus: down` here, with a log line naming `BUS_DATABASE_URL`. A `worker` opens one only when it runs the `chat` role (see "Chat runners"). A `worker` with the `scheduler` or `housekeeping` role (no `chat`) installs a **send-only** bus instead: no LISTEN connection, only a `pg_notify` statement on its normal pool, so a run it starts or reaps is announced to the owner's open chat; it adds no connection to the budget below, and `BUS_BACKEND` is validated for it too. The frame is sealed with `MESSAGE_ENCRYPTION_KEY`, which must be the web tier's value: in production the worker refuses to start on the dev default of it (or of `PGCRYPTO_KEY`), as a chat runner does.

- **Connections.** The listen connection is **outside the pool** (`DB_POOL_SIZE` / `DB_MAX_OVERFLOW` do not include it) but counts against Postgres's `max_connections` (100 by default). Budget, per `all`/`web` replica: `pool_size + max_overflow + 1` (with the defaults, 10 + 10 + 1 = 21), plus each `worker`'s pool; Postgres's total must stay under `max_connections` with room for your own tools. Two web replicas of the defaults hold up to 42.
- **PgBouncer (or any pooler in transaction mode) does not support `LISTEN`.** If `DATABASE_URL` goes through one, set `BUS_DATABASE_URL` to a **direct** Postgres URL (same `postgresql+asyncpg://user:pass@host:5432/db` form, bypassing the pooler). It is used only by the listen connection; everything else keeps using `DATABASE_URL`. Unset or empty means `DATABASE_URL`. The compose file passes `BUS_DATABASE_URL` through; leave it empty with the bundled Postgres.
- **`BUS_BACKEND`** is a closed set with one value, `postgres`; leave it unset. An unrecognised value (an explicit empty one included) refuses to boot with one clear line.
- **Large frames.** A live frame that does not fit one notification (8 KB) is stored in the `bus_payloads` table for a few minutes and removed by the housekeeping reaper (it runs wherever housekeeping does: `all`, or a `worker` with the `housekeeping` role - a `web`-only topology needs one).
- **Upgrades and restarts.** A copy that restarts reconnects on its own; a connection dropped by the network or a Postgres restart is re-established with a short backoff, and every open tab re-reads its conversation and list when it comes back. While it is down the process still serves its own sockets (frames are delivered to them directly), and a turn that needs a desktop on another copy cannot reach it.

### Chat runners

A chat turn is never run by the process that received the prompt: it is stored `queued` and a **chat runner** claims it from Postgres and runs it, streaming back to the user's tab over the live bus. **The default install is unchanged**: the `backend` service (`PROCESS_ROLE` unset = `all`) runs a runner in-process, with `CHAT_RUNNER_CONCURRENCY` (default 32) slots, claiming from the same queue as any other runner. Add runners only for more capacity, by setting in `.env`:

```bash
COMPOSE_PROFILES=chat-runners      # comma-joined with environments when both: chat-runners,environments
CHAT_RUNNER_REPLICAS=3             # how many chat-runner containers to keep (default 1)
```

and `docker compose up -d`. **Set them in `.env`, not on the command line**: `collhive.sh update` reads `COMPOSE_PROFILES` (from the environment or `.env`), passes it to every compose call, recreates the services of those profiles with the new image on each update and fails the update if one is not running afterwards. A one-off `docker compose --profile chat-runners up -d --scale chat-runner=3` is not remembered, so the next update would drop the profile's services back to old code or to one replica. The same holds for the `environments` profile (`sandbox-runner`, `egress-proxy`): put it in `COMPOSE_PROFILES` too.

- **What the `chat-runner` service is.** The same image, `PROCESS_ROLE=worker`, `WORKER_ROLES=chat`, `python -m backend.worker`: no HTTP, no migrations (it waits for the backend's). Each replica adds `CHAT_RUNNER_CONCURRENCY` slots, so total capacity is slots x runners (the in-process one counts). Remove the profile (or set the replicas to `0`) to return to the single-container shape. The per-user limit of running turns (admin-set, default 5) holds across all runners.
- **What it needs.** The **same `PGCRYPTO_KEY` and `MESSAGE_ENCRYPTION_KEY`** as the backend (compose requires both; it decrypts the users' messages and credentials, and in production it refuses to start with the dev default), the **same attachment mount** (`BLOB_DATA_PATH` -> `/data/blobs`, the identical files the backend writes), `DATABASE_URL`, `BUS_DATABASE_URL` when `DATABASE_URL` goes through PgBouncer in transaction mode (its LISTEN connection must be direct, as for the web tier), and the `sandbox` network (it reads the runners from the database; no runner variables are needed, joined by the shipped service) when environments are on. The compose service passes `CHAT_RUNNER_CONCURRENCY` and `CHAT_RUNNER_POLL_SECONDS` through.
- **Connections.** Each chat-runner replica holds **one LISTEN connection** (outside its pool, like the web tier's) plus a small pool: computed from the slot cap at one connection per 2 slots plus 2 headroom (`32` slots -> `18`; `DB_POOL_SIZE` overrides; `DB_MAX_OVERFLOW` still adds up to 10). A turn holds a pooled connection only for its short database work, never across a model, tool or sandbox wait, so slots are not connections (measured with 32 turns busy at once: see the figures in ARCHITECTURE.md "Runner workers"). The heartbeats and checkpoints share this pool, which is why it is sized with room to spare. Budget per replica: `pool_size + max_overflow + 1` = 29 with the defaults; add it to the `max_connections` budget under "The live bus".
- **No runner alive.** Prompts are **not** refused and the web tier does **not** run them: they stay queued and the tab says "Waiting for the server to start your turn"; they start when a runner returns. This is what a split deployment with `PROCESS_ROLE=web` and no `chat` worker looks like - the admin dashboard's **Chat runners** panel says "No chat runner is running - prompts are waiting", and `GET /api/health` reports `checks.chat_runner: down` (also when a queued turn that a runner COULD take - its user is under their running-turns limit - has waited past `CHAT_QUEUE_STALL_SECONDS`, default 60; a user waiting behind their own limit is not a stall). **That check is informational for the container**: the container healthcheck and `collhive.sh update`'s upgrade gate call `GET /api/health?probe=liveness`, which judges only the database and the bus, so a deployment with no runner (or a busy queue) stays healthy and can be upgraded. The full `/api/health` (and the dashboard's status pill) still goes `degraded` for it.
- **A runner dies or is stopped.** A graceful stop (`docker compose stop`, within `stop_grace_period`) hands the turns it did not finish back to the queue with their checkpoints (not counted); a crash is noticed when the turn's heartbeat is older than 75 s by any runner's poll, a page load, or a new prompt: the turn is put back from its checkpoint and **continued by another runner** (a tool call in flight at the time is not sent again; the model is told its result was lost), at most **2 times**; after that it ends failed with Continue and Retry offered. A turn that merely missed its beats (a starved process) and was put back stops at its next beat or checkpoint, stores nothing and dispatches nothing more: the run that holds the claim owns the prompt. A rolling restart of the runners therefore loses nothing.
- **Tuning.** `CHAT_RUNNER_CONCURRENCY` (slots per runner), `CHAT_RUNNER_POLL_SECONDS` (queue poll; NOTIFY gives the fast pickup, the poll guarantees one), `CHAT_QUEUE_STALL_SECONDS` (the health threshold; backend). All are validated at start: a bad value refuses to boot naming the variable.
- **Logs.** The replicas share the `backend_logs` volume like `backend` and `worker`; use `docker compose logs chat-runner` per replica.

## Execution environments: the sandbox-runner (optional)

Execution environments let a persona run tools inside per-conversation sandbox containers. They are **off by default**: an install that never enables them runs nothing new. The Docker side is one optional service, `sandbox-runner`. It is the same image with `PROCESS_ROLE=sandbox-runner`, the **only** container that mounts the Docker socket, and it has no database access (see ARCHITECTURE.md §Execution Environments).

**Enabling it (same host as CollHive):**
1. Generate a token: `openssl rand -hex 32`.
2. In `.env`, set:
   - `SANDBOX_RUNNER_TOKEN=<token>`;
   - `SANDBOX_RUNNER_URL=http://sandbox-runner:8100` (the backend's passthrough);
   - `DOCKER_GID=$(getent group docker | cut -d: -f3)`. The runner's non-root user (10001) joins this group to open `/var/run/docker.sock`. The default is `999`, which is often wrong.
3. Start with the profile: `docker compose --profile environments up -d`.
4. Check it: the `sandbox-runner` healthcheck turns healthy once Docker answers. `/healthz` reports `degraded` while Docker is unreachable.

The backend with `SANDBOX_RUNNER_URL` set, and the runner itself, refuse to boot without a real token whenever `ENVIRONMENT` is anything other than unset, `development`, `dev` or `test`; there, the dev default token is refused too.

**Networking:**
- The backend and the runner share an internal compose network, `sandbox`, with no route out. **That network is created, and the backend attached to it, on every install, profile or not**, because compose cannot make a service's network depend on a profile. It is empty and reaches nothing. Its subnet is fixed at `172.31.255.192/26` (64 addresses), so it does not take a /16 from Docker's default pool. If that range collides with a network the host must reach (a VPN, an IdP, an MCP server), set `SANDBOX_NETWORK_SUBNET` in `.env` to another private /24-or-smaller range.
- A **split-out worker** (the "Process roles" section) that will drive environment jobs must also join `sandbox` (or reach the runners' addresses). It needs no runner variables: it reads the runners, and their tokens, from the database.

**Several runners.** CollHive can use more than one runner, e.g. a remote machine for heavy work.
- Runners are managed under **Admin → System → Sandbox runners**: an address, a token and, for a private CA, its certificate. Each environment and service chooses one under "Runs on"; new ones use the default.
- `SANDBOX_RUNNER_URL` / `SANDBOX_RUNNER_TOKEN` / `SANDBOX_RUNNER_TLS_CA` on the backend now only **seed** the Default runner on the first boot after the upgrade. Change runners in the admin page afterwards. **Rotating a runner's token** means changing it on the runner host (its own `SANDBOX_RUNNER_TOKEN`) and then setting the same value under Admin → System → Sandbox runners → Replace token; changing the backend's `.env` after the seed does nothing.
- **Every runner needs its own egress proxy** on its own Docker daemon (the proxy must share the runner's daemon and rules volume), so a remote runner host runs both `sandbox-runner` and `egress-proxy`.
- Images are built on each runner, so moving an environment or service to another runner rebuilds it there.
- A record whose runner is down fails its calls, naming the runner. CollHive never moves work to another runner by itself.
- **Upgrade the runners together with CollHive.** A remote runner runs the same image; update it in the same release (`collhive.sh update` does not reach it; see the guide's [Upgrading](docs/guides/remote-runner.md#upgrading)). An older runner refuses settings it doesn't know: for example, a service with more than 64 threads per call fails to start with "The sandbox runner «name» predates threads per call; update it".

**A runner on another host:** recommended when environments run untrusted, internet-facing work, because a sandbox escape then lands on a machine with nothing valuable on it. **The step-by-step guide is [Adding a remote sandbox runner](docs/guides/remote-runner.md)**: the runner host's compose file, the TLS certificate (a private CA or a public one), the token, the firewall, a cloud-init script, adding it in CollHive, upgrades, token rotation, removal and troubleshooting. In short:
- The runner host runs both `sandbox-runner` and `egress-proxy` from CollHive's backend image, at CollHive's version. The runner serves TLS (`SANDBOX_RUNNER_TLS_CERT` / `SANDBOX_RUNNER_TLS_KEY`, both or neither) on `SANDBOX_RUNNER_BIND`, published to the CollHive hosts only.
- On CollHive, add the runner under Admin → System → Sandbox runners (its `https://…` address, the token and, for a private CA, its PEM). `SANDBOX_RUNNER_URL` / `SANDBOX_RUNNER_TLS_CA` only seed the first runner of a new install.
- Plain `http://` is accepted only for the internal names `sandbox-runner`, `localhost`, `127.0.0.1` and `::1`. Any other host must be `https://`, or the backend refuses to boot.
- If a reverse proxy or load balancer sits in front of the runner, let it pass request bodies of **at least 27 MiB** and responses of **at least 24 MiB**. A service call carries up to 16 MiB of files each way as base64 in its JSON. A proxy's smaller default (often 1 MiB) makes every service call with a file fail with 413.
- A reverse proxy or load balancer in front of a remote runner also needs a **read timeout above the longest tool timeout** (the environment tool timeouts go up to an hour; set it above that, and above a daemon's ready timeout, up to 10 minutes, for a session's first command). A proxy that cuts a quiet connection looks to the runner like a caller that went away: it stops the command (and reaps what it left) but never restarts a workspace's background processes; only the employee's Stop does.

**Sandboxes:**
- Each sandbox runs non-root, with no capabilities, `no-new-privileges`, a read-only root, no network (unless its environment has internet access, below), no container log (`LogConfig none`), and 1 CPU / 2 GiB / 256 pids each.
- **One runner, one id (`SANDBOX_RUNNER_ID`, default `default`).** A runner labels every sandbox and sandbox network it creates with its id, and only ever lists, sweeps, cleans up or removes its own. Leave it unset with one runner per Docker daemon. Give each runner its own id only when two share a daemon (a dev in-process runner next to a compose one, two test stacks). **Never change it on a running install:** sandboxes created under the old id are no longer this runner's, so they would never be swept. Things with no runner label (from before this setting existed) belong to `default`. A changed id is not silent: the runner logs a WARNING naming the other ids it sees, and any runner removes another's sandbox once that sandbox's max lifetime has passed, so an orphan lives at most that long. Images are shared by every runner on a daemon: one runner may prune an image another hasn't used for 7 days, and that runner rebuilds it on its next start. Each runner needs its own egress proxy and rules file.
- **What sandboxes and services can reach:** never an address on a Docker network of this host (that keeps CollHive's own Postgres and services unreachable). A system that runs as a container on the CollHive host is reachable only through a port it publishes on the host's address, with an explicit `host-ip:port` allowlist entry; note that such an entry reaches **any** port published on the host. If the host has a `macvlan` or `ipvlan` network, its subnet is the LAN itself and every LAN target is refused.
- The runner removes idle and expired sandboxes itself (a sweep every 60 s and at startup), and prunes `collhive-env/*` images unused for 7 days. Deleting an environment also asks the runner to remove its images straight away (best-effort; an image still in use waits for the prune).
- Only containers labelled `collhive.managed` and images under `collhive-env/` are ever touched.

**Internet access (the `egress-proxy` service).**
- An environment with "internet access" on gets it only through CollHive's own egress proxy. It is the `egress-proxy` service in the same `environments` profile and image (`container_name: collhive-egress-proxy`), so step 3 above starts it together with the runner.
- The proxy allows **public addresses on ports 80 and 443 only**. It never reaches CollHive, private ranges, cloud metadata or another sandbox. Each sandbox gets its own private network to the proxy, created and removed by the runner.
- It is hardened like the runner (read-only, no capabilities, no published ports) and joins only the `egress` network.
- **The `egress_rules` volume**: the runner writes each sandbox's egress rule to a file on this named volume, which the proxy mounts read-only. Compose creates it; there is nothing to configure. If the file is missing or damaged, the proxy refuses every connection until the runner's next sweep (within a minute) rewrites it.
- **The `egress_reports` volume**: for a workspace limited to a list of sites, the proxy counts the host names it refused and writes them (host, count, first and last time seen; nothing else) to a file on this named volume every few seconds when something changed. The proxy mounts it read-write and the runner read-only; the runner serves the file to CollHive (`GET /egress/refusals`), which polls it each minute for Studio's **Blocked sites** card. Compose creates it; there is nothing to configure, and it is not worth backing up. If it is missing or not writable the proxy keeps refusing as before and logs one warning; only the card stays empty.
- **Update the proxy with the runner.** The runner and the proxy come from the same image, so a normal update (`collhive.sh update`) does both. A rule of a site-limited workspace carries two keys (`public_only`, `report_key`) that a proxy from before this change does not know; it treats a rules file with a key it does not know as invalid and **refuses every connection of every sandbox** (fail closed, never a plain allowlist) until it is updated. Do not run an old proxy beside a new runner.
- **Limiting a workspace to some sites** needs nothing to configure: an admin sets the list on the workspace (Studio, Tools, Environments, "Internet access: Only these sites"); it applies to the workspace's next sandbox. The backend's housekeeping reads each runner's refusal report every minute (so the "Blocked sites" card trails a refusal by about a minute and a half at most); a runner or proxy that is down only delays it.
- **Address ranges:** change `ENVIRONMENT_SANDBOX_NETWORK_POOL` (default `10.213.0.0/16`, carved into /29s) or `EGRESS_NETWORK_SUBNET` (default `172.31.255.128/26`) only if they collide with a network you need. Keep `EGRESS_PROXY_BIND` identical on the proxy and the runner.
- **Same host as the runner:** the runner attaches the proxy container to each sandbox network on its own Docker daemon, so a runner on another host needs the proxy there too.
- **Without the proxy** (or in `make dev`) an internet-enabled environment's sandbox is refused with "Internet access needs the egress proxy: …", never given open access. To try it locally, run a container labelled `collhive.egress_proxy=true`, set `EGRESS_PROXY_CONTAINER`, and give both sides the rules file. Create `/run/collhive-egress` owned by the user running the backend (`sudo install -d -o $USER /run/collhive-egress`; `/run` is cleared at reboot), and mount it read-only into that container at the same path. Without it, every internet start is refused with "…its egress rule could not be written to the rules file…".
- **Docker Engine 26.0 or newer is required** for internet access (older engines leak DNS out of internal networks, CVE-2024-29018). On an older engine, internet-enabled sandboxes are refused; offline ones still run.
- **Only HTTP(S) on ports 80/443 works:** `git://`, raw DNS and ssh on port 22 have no route.
- **Upgrades:** recreating the proxy container briefly cuts running sandboxes off; the runner reattaches it within a minute.
- **Logs:** the proxy writes at most a bounded number of lines a minute (summaries past that), and its container log is capped at 3 × 10 MiB.
- **One install per Docker host** (the fixed container name).

**Image builds.** An environment's image is built on the runner's Docker daemon from its definition. A build runs the admin-chosen base image's own instructions (including `ONBUILD`) **as root under the daemon's default runtime with network access** (apt needs it), so only define environments from base images you trust. Builds are time-bounded (30 min); pulls are not size-bounded. The base image is pulled once and not re-pulled automatically: to pick up a new base, remove it from the host or change the tag. The runner prunes `collhive-env/*` images unused for 7 days (and dangling ones), and CollHive rebuilds a pruned image on next use.

**Build and test jobs need the `orchestrator` worker role.** `PROCESS_ROLE=all` (the shipped compose) always runs it. In a split topology add `orchestrator` to the worker's `WORKER_ROLES`, and put that worker on the `sandbox` network (or give it a route to each runner's address). Otherwise builds and tests stay queued.

**gVisor:** `ENVIRONMENT_RUNTIME=runsc` exists but is **not yet verified or supported**. It is. Leave it at the default `runc`.

**GPUs (not yet verified on a real GPU):** an environment can ask for a GPU, served only by a runner whose host offers GPUs (`SANDBOX_RUNNER_GPUS`, passed through by `docker-compose.prod.yml`, `none` by default) and that is marked **Dedicated to GPU sandboxes** in the admin page. A sandbox escape through the GPU driver lands on that host, so keep it for GPU sandboxes only: a separate machine, set up as in [Adding a remote sandbox runner, "A GPU runner"](docs/guides/remote-runner.md#a-gpu-runner). Intel GPUs are offered only by an explicit `intel:renderD<N>` entry, never by `all`. The runner refuses to start when a GPU it was given fails its check.

**Development:** in `make dev` (`PROCESS_ROLE=all`), `ENVIRONMENTS_ENABLED=true` serves the runner in-process on `127.0.0.1:8100` if your user can reach Docker; otherwise it logs one warning and the backend starts anyway. Your user must be in the `docker` group, and a session started before you were added doesn't have it yet: use `sg docker -c '…'` or log in again. The real-daemon conformance test skips when the shell running the tests can't reach Docker.

**Service data folders.** A service whose definition turns on `storage` keeps a persistent folder in a named Docker volume on its runner's Docker host (`collhive-svc-data-<service id>`, under the Docker data directory, usually `/var/lib/docker/volumes/`). The runner measures it every 60 s and makes it read-only for the service once it is over its size, so a service can briefly exceed the limit; leave headroom on that disk. A runner refuses to start a service with a data folder on **Docker Engine older than 25 that uses the containerd image store** (those engines drop the folder's group on every call); upgrade Docker, or use the classic image store. CollHive does **not** encrypt these volumes: if a service may store personal or sensitive data, put the Docker data directory on an encrypted disk. They are **not** part of the backup below (see there).

## Backups

A backup of this stack is **the `pg_dump` plus the `BLOB_DATA_PATH`
directory** — not the database alone. As of this
release, attachment ciphertext lives on the filesystem
(`BLOB_STORE=filesystem`, the default — see ARCHITECTURE.md's "Attachment
storage" section), under the host directory `BLOB_DATA_PATH` points at
(default `./data/blobs`, next to this compose file) and bind-mounted into
the container at the fixed path `/data/blobs`. **Attachments stored before
this release remain in the database** (`storage_backend='postgres'` rows)
and keep working unchanged — dual-read means they need no migration — so an
existing deployment upgrading into this release still has everything in
`postgres_data` until new attachments start landing on the filesystem
instead.

Everything in `postgres_data` is encrypted at rest with `PGCRYPTO_KEY`
(OAuth tokens, LLM provider credentials) and `MESSAGE_ENCRYPTION_KEY`
(conversation messages, and — per the per-user DEK — earlier attachment
bytes too); everything under `BLOB_DATA_PATH` is encrypted the same way,
under the same per-user DEK, before it ever reaches the filesystem — see
the key-custody warning at the top of `.env.example`. Neither piece alone
is a usable backup: the database without the blob directory is missing
every attachment written on this release; the blob directory without the
database is an opaque pile of ciphertext files with no `message_attachments`
rows to make sense of them.

**Service data folders are not in this backup, and CollHive does not back them up or restore them.** They live on each runner's Docker host as named volumes `collhive-svc-data-<service id>`. To keep them, include those volumes in that host's own backup (for example a file-level copy of `/var/lib/docker/volumes/collhive-svc-data-*` while the services are idle). A restored database whose services no longer match the volumes leaves them in place: CollHive removes a volume only for a service it deleted itself.

- **Take a logical dump AND copy the blob directory, together, regularly:**
  ```bash
  # Load .env into THIS shell first — Compose reads
  # .env itself, but your shell does not; without this, ${BLOB_DATA_PATH:-…}
  # below silently falls back to ./data/blobs even when you've actually set
  # BLOB_DATA_PATH to something else, and the backup below quietly archives
  # the WRONG directory (or fails loudly with "Cannot stat", if the default
  # doesn't exist at all — the better of the two outcomes, but neither is
  # a backup of what you meant to back up).
  set -a; . ./.env; set +a

  docker compose -f docker-compose.prod.yml exec postgres \
    pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -F c -f /tmp/collhive.dump
  docker compose -f docker-compose.prod.yml cp postgres:/tmp/collhive.dump ./collhive-$(date +%Y%m%d).dump
  # BLOB_DATA_PATH is a plain host directory (default ./data/blobs) — no
  # `docker compose` step needed, copy it with your own backup tooling
  # (rsync, tar, a snapshot of the underlying disk/volume, …):
  tar -czf "collhive-blobs-$(date +%Y%m%d).tar.gz" -C "$(dirname "${BLOB_DATA_PATH:-./data/blobs}")" "$(basename "${BLOB_DATA_PATH:-./data/blobs}")"
  ```
- **`docker compose -f docker-compose.prod.yml down -v` DESTROYS YOUR DATA.**
  The `-v` flag deletes named volumes, including `postgres_data` — this is
  not recoverable from inside the stack. `BLOB_DATA_PATH` is a bind mount,
  not a named volume, so `-v` does not touch it either way — but `down -v`
  still destroys the database half of your backup, so the same caution
  applies. Plain `down` (no `-v`) stops containers and keeps
  `postgres_data`; only reach for `-v` when you deliberately want a clean
  slate (e.g. tearing down a throwaway test deployment) — and delete
  `BLOB_DATA_PATH` yourself if you actually want that half gone too.
- **Back up `PGCRYPTO_KEY` and `MESSAGE_ENCRYPTION_KEY` alongside every
  dump, in a separate durable location (a secrets manager, a password
  vault) — NOT in the same place as the dump itself.** A `pg_dump` without
  those two keys is cryptographically inert: every OAuth token, LLM
  provider credential, and conversation message in it is unreadable
  ciphertext with no way to recover the plaintext — and the SAME is true of
  every file under `BLOB_DATA_PATH`, encrypted under the same
  `MESSAGE_ENCRYPTION_KEY`-derived per-user keys. The dump AND the blob
  directory are only ever as restorable as your custody of those two keys.

### Restoring a dump

A backup you have never restored is a hypothesis, not a backup. Rehearse
this on a throwaway stack before you need it for real.

**The keys must be in place *before* the app boots.** Restore is not just
`pg_restore` — the ciphertext in the dump is only meaningful to a backend
holding the same `PGCRYPTO_KEY` and `MESSAGE_ENCRYPTION_KEY` that were in
`.env` when the dump was taken.

```bash
# 1. Put the ORIGINAL keys in .env first. Same PGCRYPTO_KEY and
#    MESSAGE_ENCRYPTION_KEY the dump was created under — not new ones.

# Load .env into THIS shell (same reasoning as the
# backup step above): without this, ${BLOB_DATA_PATH:-…} below silently
# resolves to the default even if you've set it to something else.
set -a; . ./.env; set +a

# 2. Restore BLOB_DATA_PATH BEFORE starting anything — a plain directory
#    restore, no container involved. Doing this first (rather than after
#    step 4) means the backend never comes up pointed at a Postgres full
#    of attachment rows whose files aren't there yet.
rm -rf "${BLOB_DATA_PATH:-./data/blobs}"
tar -xzf collhive-blobs-YYYYMMDD.tar.gz -C "$(dirname "${BLOB_DATA_PATH:-./data/blobs}")"

# 3. Bring up ONLY Postgres, so the backend never boots against a
#    half-restored schema.
docker compose -f docker-compose.prod.yml up -d postgres

# 4. Restore into the empty database.
docker compose -f docker-compose.prod.yml cp ./collhive-YYYYMMDD.dump postgres:/tmp/restore.dump
docker compose -f docker-compose.prod.yml exec postgres \
  pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists /tmp/restore.dump

# 5. Now start the rest. The entrypoint runs `alembic upgrade head`, which
#    migrates the restored schema forward if the dump predates this image.
docker compose -f docker-compose.prod.yml up -d
```

A dump restored WITHOUT its matching blob directory still boots and looks
fine until someone opens a conversation with an attachment written after
this release — `message_attachments.object_key` points at a file that
simply isn't there, and the read fails (gracefully: a missing attachment is skipped with a WARNING rather than
taking the whole conversation down; see ARCHITECTURE.md's "Attachment
storage" section). The database has no way to detect this on its own;
only the paired restore above avoids it.

**The OPPOSITE mismatch is worse: restoring a database OLDER than the
blob directory arms the daily orphan sweep to DELETE the difference
.** If you restore only the database from an
older dump (or otherwise end up with a blob directory that is newer than
the database), every attachment file written after that dump's point in
time has no owning row the moment the restore completes. Nothing fails —
the app boots, conversations render — until `ORPHAN_BLOB_GRACE_SECONDS`
(default 24h) later, when the sweep treats every one of those now-orphaned
files exactly like a genuine orphan and permanently deletes them, logging
one WARNING with the count (not an error, since as far as the sweep can
tell, that's exactly what they are). Restore BOTH halves from the SAME
point in time to avoid this entirely; if you can't, set
`ORPHAN_BLOB_GRACE_SECONDS` to something very high (or stop the
`housekeeping`-role process) until you've reconciled the two by hand.

**Restoring under the wrong keys does not fail loudly.** This is the part
worth internalising: Postgres will restore the rows happily, the backend
will boot happily, and the damage only surfaces later as decryption errors
on individual records — or, worse, as an empty-looking chat history. There
is no startup check that compares your keys against the data. If you are
unsure which keys a dump belongs to, do not point a production stack at it;
restore to a scratch stack and verify a known conversation renders first.

**Restoring into a NEWER image is supported; into an OLDER one is not.**
Alembic migrates forward only. A dump taken on a newer release restored
under an older image will fail or corrupt — always restore onto an image at
least as new as the one the dump came from.

### Session tokens in logs (WebSocket URLs)

Older releases sent the session token in the WebSocket URL (`/ws/admin/agent?token=…`), so uvicorn's own access line wrote it to the container's output (stdout/stderr, which a log driver or shipper may keep). The token now travels in the socket's first frame, and every log line redacts a `token=` query value even from an older client (the `?token=` form is deprecated and will be removed in a later release). The shipped Caddyfile writes no access log; if you add one, drop or filter the query string. If logs written by an older release were shipped or pasted anywhere, sign everyone out by rotating `WEB_SESSION_SIGNING_KEY` (there is no admin action for it); every user then signs in again.

## Upgrading: never rotate keys

When you pull a new release, you will get a new `.env.example` alongside it.
**Do not regenerate secrets while reconciling it against your `.env`.**

The natural instinct — diff the new template, notice the placeholder values,
run `openssl rand -hex 32` to "refresh" anything secret-shaped — is the
single most destructive thing you can do to a running CollHive deployment. It
does not fail at boot. The stack comes up clean and every previously stored
OAuth token, LLM provider credential, and conversation message becomes
permanently unreadable.

| Variable | On upgrade |
|---|---|
| `PGCRYPTO_KEY` | **NEVER regenerate.** Carry the existing value across verbatim. Re-encrypting under a new key is a separate, deliberate admin operation (the `PGCRYPTO_KEY_NEW` dual-key flow), not an env swap. |
| `MESSAGE_ENCRYPTION_KEY` | **NEVER regenerate.** Carry it across verbatim. Every stored conversation message is derived from it. |
| `WEB_SESSION_SIGNING_KEY` | Safe to rotate — the only effect is that active employee web app sessions are invalidated and users sign in again. |
| `POSTGRES_PASSWORD` | Safe to rotate, but rotate it in the database at the same time or the backend cannot connect. |
| Everything else | Safe — hostnames, OIDC seeds, log levels and the rest carry no cryptographic state. |

**The keys outlive the images.** Treat `PGCRYPTO_KEY` and
`MESSAGE_ENCRYPTION_KEY` as properties of *the deployment*, not of the
release — provisioned once, before first boot, and carried unchanged through
every subsequent upgrade for the life of the installation. When you diff a
new `.env.example`, you are looking for **newly added variables**, never for
values to refresh.

## Troubleshooting

**Sign-in redirects you to a hostname you never configured** (e.g. you
browse `http://chat.yourco.local`, click sign in, and land on
`https://chat.example.com`). **`PUBLIC_URL` and `WEB_ALLOWED_ORIGIN` are seeded into the DATABASE on
first boot and are sticky** — `db/seed.py`
writes `tenant_config.public_url` / `.frontend_url` only when they are
NULL, so after the very first successful boot the database is
authoritative and **editing `.env` changes nothing**. If you booted once
with the shipped `example.com` placeholders still in place, that is what
your instance now believes it is, forever, and the login flow will keep
redirecting there.

Two ways out:

1. **Fix it in the admin portal** (non-destructive, no restart — these are
   read from the DB per request). The admin portal is unaffected by this,
   because it authenticates with bearer tokens rather than a redirect
   flow, so you can always get in. Go to **Admin → Branding** and set
   **Public URL (Backend)** and **Frontend URL** to your real origin.
2. **Start clean**: `docker compose -f docker-compose.prod.yml down -v`
   (⚠️ **destroys the database volume and everything in it** — only do
   this on an install you don't mind losing) then `up` again with correct
   values in `.env`.

Either way, **also correct `.env`**, or the two will disagree the next
time the volume is recreated.

**Backend container keeps restarting** (`restart: unless-stopped` +
`docker-entrypoint.sh`'s `exit 1` on a failed migration means a bad
migration looks like a crash loop, not a clean error): check
`docker compose -f docker-compose.prod.yml logs backend` for a
`[entrypoint] FATAL` line first — that's `alembic upgrade head` failing,
logged before the entrypoint exits non-zero, and is very likely the actual
cause rather than an application bug in `backend.main:app` itself.

**Backend crashes at boot with `ValueError: invalid literal for int() with
base 10: ''`** (seen on a first admin-bootstrap attempt).
**Symptom:** the backend container exits
immediately, `docker compose -f docker-compose.prod.yml logs backend` shows
a bare `ValueError` (or, depending on which var, a `TypeError`/other
parse failure) with no `[entrypoint] FATAL` line — this is the application
itself failing to even construct its config, not a migration failure.
**Cause:** `docker-compose.prod.yml` passes several numeric/boolean env
vars through as `${VAR:-default}`; Docker Compose substitutes `default`
when the var is unset **or the empty string** — a blank line in `.env`
(`SETUP_TOKEN_TTL_HOURS=` with nothing after the `=`, or the var simply
absent from a hand-assembled `.env`) and the var never being mentioned at
all both arrive at the container identically as `VAR=`. Reading such a var
with a bare `int(os.environ.get(NAME, default))` does NOT reproduce
Compose's own defaulting rule: `.get()` only substitutes `default` when the
key is entirely absent from the environment, so a present-but-empty value
sails through as `''` and `int('')` raises before the app ever starts —
same trap class as the "leave it blank" advice that bit the "Internal / no
public DNS" recipe (this doc's own history /). Every
backend env read now goes through one of `backend/constants.py`'s
`env_str`/`env_int`/`env_float`/`env_bool` helpers, which treat an
absent, empty, or whitespace-only value as unset uniformly — this class of
crash should not recur for any *new* env var read the same way (see that
module's own comment block), and numeric passthroughs in
`docker-compose.prod.yml` additionally carry their real default inline
(e.g. `${SETUP_TOKEN_TTL_HOURS:-24}`) as belt-and-braces. **Fix (if you hit
this on an older image, or add a new env var yourself):** either set the
var to a real value in `.env`, or delete the line entirely rather than
leaving `VAR=` with nothing after the `=` — and if you're adding a new env
var read anywhere in `backend/`, read it through `env_str`/`env_int`/
`env_float`/`env_bool`, never a bare `os.environ.get(...)` (see
`CLAUDE.md`'s Constants Convention).

**One behavior change from this fix worth knowing about outside the
shipped Docker stack:** `MESSAGE_ENCRYPTION_KEY`,
`PGCRYPTO_KEY`, and `WEB_SESSION_SIGNING_KEY` used to produce an *empty*
key/signing secret if set to `''`; they now produce the same insecure dev
default an unset var does. In **production**, this is a strict
improvement — the three boot guards in `backend/main.py` now actually
catch a blanked key the same way they catch an unset one (before, `''` was
`!= ` the dev-default sentinel and sailed past all three checks, silently
encrypting/signing with an empty key). Outside production (a dev or
bare-metal install), a value that was previously `''` now resolves to the
dev default instead — if you deliberately ran with a blank key there,
your next restart decrypts differently (stored conversation messages /
credentials) or invalidates every live session. The shipped
`docker-compose.prod.yml` cannot hit this (all three are `${VAR:?...}`
required vars, not `${VAR:-}`), so this only affects a hand-rolled `.env`
or bare-metal setup that blanked one of these three on purpose.

## Known risk areas for the first real build

These are the places a first `docker compose build` is most likely to need
a fix — see the comments in each file for the full reasoning:

1. **`google-re2` / `asyncpg` / `cryptography` / `psycopg2-binary`.**
   Verified (via `pip download --only-binary=:all:` against the exact
   cp313/manylinux/x86_64+aarch64 target) that all four have prebuilt wheels
   — no C/C++ toolchain needed, and `backend/Dockerfile` does not install
   one. The base image MUST stay glibc (`python:3.13-slim`, not Alpine) —
   see the Dockerfile's base-image comment for why switching to Alpine
   would break this.
2. **Next.js standalone output across the monorepo.** Verified without
   Docker: a real `next build` with `output: "standalone"` was run for both
   apps, the resulting `.next/standalone` + `.next/static` (+ `public/` for
   `apps/admin`) were copied into a clean directory exactly as the Dockerfiles
   do, and the copied server was started and hit over real HTTP (a page
   request and one of its emitted static-asset requests) — 200 on both, no
   `Cannot find module` errors. Workspace packages (`@collhive/chat-ui`,
   `@collhive/api-client`, etc.) turned out to be bundled directly into the
   compiled server chunks by Turbopack rather than traced into a separate
   `node_modules/@collhive/` — see the Dockerfile comments for the verified
   tree.
3. **`BACKEND_URL` is needed BOTH at build time AND at run time — they are
   two different consumers, and setting only one is a silent, total
   breakage.** This bit us on the first real `docker compose up`
   (2026-08-21): the admin portal worked, the employee web app rendered
   *"Can't reach the server"* on every page. The run-time consumer is
   `apps/web/src/lib/branding.ts`, which executes **server-side** (the
   `/login` page is an async server component) and reads
   `process.env.BACKEND_URL` on every request. With only the build arg set
   it was `undefined` in the container, fell back to its
   `http://localhost:8000` default — the employee web app's own
   container, where nothing listens — and every render failed. **Caddy
   cannot fix this**: the fetch never leaves the container, so no proxy
   configuration is involved.
   `docker-compose.prod.yml` therefore sets `BACKEND_URL` in **both** the
   `build.args` *and* the `environment` block of each web service. If you
   assemble your own compose, do the same.

   **Do NOT confuse this with `NEXT_PUBLIC_BACKEND_URL`** — a *different*
   variable, for the *browser*, which must stay **unset**.
   `apps/web/src/adapter.ts` reads it for `backendOrigin()` /
   `getWorkspaceUrl()` and falls back to `window.location.origin`, which is
   exactly right here: the browser is on your `DOMAIN`, and Caddy routes
   `/api` + `/ws` on that same origin to the backend, so the deployment is
   same-origin by construction. Critically, anything prefixed
   `NEXT_PUBLIC_` is **inlined into the browser bundle at build time**, not
   read at run time — so setting it in a *published* image would bake the
   build machine's hostname into every customer's JavaScript, and every
   customer on a different domain would get a chat app calling a server
   that does not exist for them, unfixable without a rebuild. The empty
   value is load-bearing, not an oversight. Leave it alone.

   The build-time half of `BACKEND_URL`, for completeness: both Next apps'
   `rewrites()` run during `next build`; standalone output serializes
   the *resolved* config into `server.js`. Changing where the backend lives
   after the image is built means rebuilding the image with a new
   `--build-arg BACKEND_URL=...`, not just changing the container's
   environment at `docker run`/`docker compose up` time. Both Dockerfiles
   default this to `http://backend:8000`, matching the compose service
   name, so the default published stack needs no override. In THIS
   compose's default topology this isn't even on the critical path for
   browser traffic any more — `./Caddyfile` routes `/api` + `/ws` directly
   to `backend:8000` ahead of the Next.js apps (see "Exposing the backend
   for native clients" above); the baked-in rewrite only matters for local
   `npm run dev` or if Caddy is bypassed. It's still a real constraint for
   anyone assembling their own compose around a published image, though —
   see "Constraint for anyone assembling their own compose file" above.
4. **`npm ci` at the monorepo root inside the builder stage.** Workspaces
   are `apps/*`, `packages/*`, `cli` (the last one a Python package wrapped
   in a stub `package.json` with no real npm dependencies) — both frontend
   Dockerfiles copy every workspace's `package.json` before `npm ci` so the
   workspace tree resolves; unverified that this is sufficient in an actual
   clean-cache Docker build.
5. **Alembic entrypoint ordering.** `backend/docker-entrypoint.sh` runs
   `alembic upgrade head` before `exec`-ing `uvicorn`, with `set -euo
   pipefail` plus an explicit non-zero exit on failure. Unverified against a
   real failing migration inside a container (only reasoned from
   `alembic.ini` + `backend/db/migrations/env.py`).

## Out of scope for this phase

- Registry push + CalVer image tagging (issue ** **).
- Customer-facing secrets / key-custody documentation beyond the warning in
  `.env.example` (issue ** **).
- A version-manifest / update-check mechanism, and a multi-version upgrade
  test matrix (not yet filed as of this writing).
