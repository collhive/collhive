# Scaling CollHive

By default CollHive runs as **one process**: it answers HTTP requests, runs every chat turn and runs every background loop itself. That is enough for almost every install. This guide is for the point where it isn't: when you want more HTTP capacity, more chat turns at once, the background work on its own container, or sandboxes on another machine.

If you are looking for the day-to-day production reference (backups, upgrades, the reverse proxy, troubleshooting), that's [DEPLOYMENT.md](../../DEPLOYMENT.md). If you are looking for the as-built design behind the words below, that's [ARCHITECTURE.md](../../ARCHITECTURE.md#process-roles). This guide only walks an operator through using it.

## What runs where

CollHive's backend is one Docker image. A process started from it does some of this work:

- **The web tier**: the FastAPI app, answering every HTTP and WebSocket request (`uvicorn backend.main:app`). It is also where a manual "Run now" click or an inbound automation webhook executes; see "Manual and webhook runs" below. It stores each chat prompt and relays the answer to the browser, but it does not run the turn itself.
- **Chat runners**: they claim queued chat turns from Postgres and run them, streaming the answer back to the user's tab over the live bus. See "Chat runners" below.
- **Four groups of background work:**
  - **Housekeeping** (seven loops, always run together, by one process at a time):
    - the manifest refresher (refreshes each *enabled* `native_mcp` server's capabilities once a day; a server of any other kind, or a disabled one, is never touched by this loop);
    - five *reapers*, loops that delete rows (or files) once they've expired: the OAuth-consent reaper; the native-auth-codes reaper, whose five-minute pass also removes the bus's large-frame rows, the Studio Assistant's expired file bytes, and the presence and activity rows of chat runners and processes that stopped long ago; the conversation-retention reaper; the automation-run reaper (closes runs abandoned by a crashed process, and purges the saved state of failed runs after 7 days); and the orphan-blob sweep (deletes a file under `BLOB_DATA_PATH` that no `message_attachments` row references, once it's older than its grace period);
    - the sandbox-runner health check: every 60 seconds it checks each sandbox runner and stores the result the admin page and `/api/health` show.

    None of these are safe to run twice at once; see "Housekeeping leader election" below.
  - **Scheduler** (one loop): the automation scheduler, which claims automations that are due to run and executes them. This one *is* safe to run on as many instances as you like; see "The scheduler is claim-based" below.
  - **Orchestrator** (one loop): the execution environments' image builds and Test runs, a service version's tool extraction, and the periodic reconciliation of sandboxes and images with what the runners report. It claims its jobs with `FOR UPDATE SKIP LOCKED`, like the scheduler. An install that never uses environments or services has nothing for it to do.
  - **Chat** (the chat runner above, as a worker role).

Two more processes come from the same image but are not part of CollHive's backend: the **sandbox runner** (`PROCESS_ROLE=sandbox-runner`), the only container with the Docker socket, and its **egress proxy** (`PROCESS_ROLE=egress-proxy`). They have no database. See "Sandbox runners" below.

The backend's own work is split by the `PROCESS_ROLE` environment variable:

| `PROCESS_ROLE` | Serves HTTP | Runs chat turns | Runs background loops |
|---|---|---|---|
| `all` (default, unset) | Yes | Yes, an in-process chat runner | All four groups, always |
| `web` | Yes | No | None |
| `worker` | No | Only when `WORKER_ROLES` names `chat` | Whichever groups `WORKER_ROLES` names |

`all` is what you get if you set nothing. `web` and `worker` are an opt-in split: run some containers with `PROCESS_ROLE=web` (HTTP only, scale them as you like) and the rest of the work in `PROCESS_ROLE=worker` containers alongside them. Running `uvicorn backend.main:app` directly with `PROCESS_ROLE=worker` is refused outright at startup, with one clear error: a `worker`-role process must be started as `python -m backend.worker`, never as the ASGI app.

A `worker` container additionally reads `WORKER_ROLES`, a comma-separated list of `housekeeping`, `scheduler`, `orchestrator` and `chat`. **The default is `housekeeping,scheduler` only**: `orchestrator` and `chat` must be named. `all` and `web` never *use* `WORKER_ROLES`, but its value is still checked for typos in every mode: an unrecognized entry refuses the process from starting even under `all` or `web`, where it would otherwise have no effect at all.

**When you split, every kind of work must run somewhere.** A `web` process runs none of it. With no housekeeping, nothing reaps and no runner is checked; with no scheduler, no automation runs on time; with no orchestrator, environment builds and tests stay queued; with no chat runner, every prompt waits. See "Rules to never break" below.

### Housekeeping leader election

Two processes running the housekeeping group at once would double every sweep (two manifest refreshes, two reaper passes, and so on), so exactly one process runs it at a time. Every process that might run housekeeping (`all` mode, or a `worker` whose `WORKER_ROLES` includes `housekeeping`) tries to take a database lock (a PostgreSQL *advisory lock*: a lock your application code asks for by a fixed number, rather than one tied to a table row) before starting the inner loops; whichever one gets it becomes the *leader*. While leading, it re-verifies every `HOUSEKEEPING_LEADER_POLL_SECONDS` (5 seconds) that it still actually holds that exact lock, by asking Postgres directly rather than just checking that its connection still answers queries. The moment that check fails (the connection was terminated by an administrator or by Postgres itself, e.g. an idle-connection timeout, or the process crashed or stopped gracefully), it stops its loops and goes back to trying to acquire the lock again, so a waiting candidate can take over. Any overlap is bounded at one poll interval rather than open-ended, and a graceful stop has none at all, since it stops its loops before releasing the lock. If an *acquisition attempt itself* fails outright (the database is briefly unreachable, say), the candidate doesn't give up; it retries with a backoff that starts at 1 second and doubles up to a 30-second cap, logging each failed attempt, until it succeeds.

```mermaid
sequenceDiagram
    participant A as Instance A (leader)
    participant PG as Postgres
    participant B as Instance B (waiting)

    A->>PG: pg_try_advisory_lock(key)
    PG-->>A: acquired
    A->>PG: commit (releases the transaction, keeps the lock)
    A->>A: start the housekeeping loops
    B->>PG: pg_try_advisory_lock(key)
    PG-->>B: not acquired — B waits, polling every 5s
    loop every 5s while leading
        A->>PG: is this backend still holding the lock? (query pg_locks)
        PG-->>A: yes
    end
    Note over A,PG: A's connection is terminated (a crash, a graceful stop,<br/>or Postgres/an admin closing it)
    A->>PG: is this backend still holding the lock? (query pg_locks)
    PG-->>A: no (or the query fails outright)
    A->>A: stop the loops, release/close, go back to trying to acquire
    B->>PG: pg_try_advisory_lock(key) (next poll)
    PG-->>B: acquired
    B->>PG: commit
    B->>B: start the housekeeping loops — now leader
```

### The scheduler is claim-based

The scheduler loop does not need the leader lock, because it was already built to run on more than one instance: it claims due automations with a query that skips rows another instance already grabbed (`SELECT ... FOR UPDATE SKIP LOCKED`, a database claims-are-exclusive pattern that needs no coordination between instances), and it takes a second lock, scoped to the one *automation instance* it's about to run (an "instance" is one enabled copy of an automation; the same shared automation can have several, one per user who turned it on), before actually running it, so a scheduled tick can never race a manual "Run now" click on that same instance. Run as many `scheduler`-role instances as you want.

### Manual and webhook runs execute on the web tier

A manual "Run now" click and an inbound automation webhook both execute **on the web-tier process that received the HTTP request** (`all` or `web` mode, never a `worker`, which serves no HTTP at all, so it never receives one). This matters for two of the settings below (`RUN_CONCURRENCY_LIMIT`, pool sizing): they size and cap *this* kind of run specifically. A run claimed by the scheduler loop, by contrast, executes on whichever `scheduler`-role process claimed it. This guide never uses "in flight" for that one, to keep the two apart; see "Two kinds of run, two places they execute" below.

### Chat runners

A chat turn is never run by the process that received the prompt. It is stored as queued, and a chat runner claims it and runs it. `all` mode has one runner in-process, with `CHAT_RUNNER_CONCURRENCY` (default 32) slots. For more capacity, add runner containers: the shipped compose file has a `chat-runner` service in the `chat-runners` profile, a `worker` with `WORKER_ROLES=chat`. Turn it on in `.env`, so `collhive.sh update` keeps it on every upgrade:

```bash
COMPOSE_PROFILES=chat-runners      # chat-runners,environments when both
CHAT_RUNNER_REPLICAS=3
```

then `docker compose up -d`. Each runner adds its slots to the same queue; the per-user limit of running turns (admin-set, default 5) holds across all of them. A runner that stops gracefully hands its unfinished turns back to the queue; one that crashes has its turns continued from their checkpoint by a chat runner (another one, or this one after it restarts). With **no** runner alive, prompts are not refused: they wait, and `/api/health` and the admin dashboard say so.

A chat runner needs the same keys, the same attachment mount and the same database as the backend, so it runs on the CollHive host. The full reference, including what it needs and how many connections it holds, is [DEPLOYMENT.md, "Chat runners"](../../DEPLOYMENT.md#chat-runners).

### Sandbox runners

Execution environments and services run in sandboxes, containers that a **sandbox runner** starts on its own Docker daemon. The runner is a separate service with no database; CollHive calls it over HTTP(S) with a token. Every CollHive process may call a runner: the web tier (admin pages, "Run now"), the chat runners (tool calls), the scheduler (automation steps), the orchestrator (builds, tests, reconciliation) and housekeeping (the health check).

- **Where runners are configured.**  runners are listed under **Admin → System → Sandbox runners**, with their address, token and certificate authority. The backend's `SANDBOX_RUNNER_URL`, `SANDBOX_RUNNER_TOKEN` and `SANDBOX_RUNNER_TLS_CA` only seed the first one, once. **A worker or a chat runner needs no runner variables:** it reads the runners from the database. What it needs is a network route to each runner: on the CollHive host, the `sandbox` compose network (the shipped `backend` and `chat-runner` services join it; a `worker` you add yourself must too); for a remote runner, outbound HTTPS to its address.
- **Several runners.** Each environment and service chooses its runner under **Runs on**. A runner on another machine gives isolation (a sandbox escape lands on a host with nothing valuable on it) and capacity. It never takes over another runner's work by itself. **To add one, follow [Adding a remote sandbox runner](remote-runner.md).**
- **Sizes.** Each runner has a default and a maximum sandbox size (CPUs, memory, `/work`), set under Admin → System → Sandbox runners; an environment or service can ask for its own size within the runner's maximum.

Sandbox runners are the one part of a CollHive install that may live on another host; everything else in this guide stays on one (see the note under shape (b)).

## Three shapes

### (a) One process: the shipped default

Nothing to configure. `PROCESS_ROLE` is unset (defaults to `all`), so the one `backend` service serves HTTP, runs every chat turn and runs every loop. This is what `docker-compose.prod.yml` ships and what you get on a first install. With environments on, the `sandbox-runner` and `egress-proxy` services run next to it (`COMPOSE_PROFILES=environments`).

```mermaid
graph LR
    subgraph "backend (PROCESS_ROLE=all)"
        HTTP[HTTP + WS]
        CHAT[Chat runner]
        HK[Housekeeping<br/>7 loops]
        SCH[Scheduler]
        ORC[Orchestrator]
    end
    HTTP --- PG[(Postgres)]
    CHAT --- PG
    HK --- PG
    SCH --- PG
    ORC --- PG
```

### (b) Web + one worker + chat runners

Split the web tier from the rest: switch `backend` to `web` mode, add one `worker` service that runs housekeeping, the scheduler and the orchestrator, and turn on the shipped `chat-runner` service for chat (the "Chat runners" section above: `COMPOSE_PROFILES=chat-runners`).

Every shape on this page still assumes **one host** for these services: `BLOB_DATA_PATH` is a plain bind-mounted directory, not shared storage, so `backend`, `worker` and `chat-runner` containers split across separate machines would each see a different, incomplete set of attachment files; a deferred S3-compatible backend (not yet built) is the intended answer for a genuinely multi-host deployment. Sandbox runners are the exception (see above).

```yaml
services:
  backend:
    # ... unchanged image/environment from the shipped file ...
    environment:
      PROCESS_ROLE: web
    # Optional: scale HTTP capacity now that this instance runs no loops.
    # Migrations STILL run from this service (PROCESS_ROLE=web, not
    # worker) even with a custom command — see "Migrations" below.
    command: ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000",
              "--workers", "4", "--proxy-headers",
              "--forwarded-allow-ips=${FORWARDED_ALLOW_IPS:-127.0.0.1}"]

  worker:
    image: collhive-backend:local   # the SAME image line as `backend` (a release: ghcr.io/collhive/collhive-backend:<version>)
    restart: unless-stopped
    depends_on:
      backend:
        condition: service_started   # backend's entrypoint runs the migrations
    environment:
      DATABASE_URL: ${DATABASE_URL:-postgresql+asyncpg://${POSTGRES_USER:-collhive}:${POSTGRES_PASSWORD}@postgres:5432/${POSTGRES_DB:-collhive}}
      PGCRYPTO_KEY: ${PGCRYPTO_KEY:?Set PGCRYPTO_KEY in .env}
      MESSAGE_ENCRYPTION_KEY: ${MESSAGE_ENCRYPTION_KEY:?Set MESSAGE_ENCRYPTION_KEY in .env}
      # ... every other env var the backend service needs, same values ...
      PROCESS_ROLE: worker
      # orchestrator only matters with environments or services; harmless without.
      WORKER_ROLES: housekeeping,scheduler,orchestrator
    command: ["python", "-m", "backend.worker"]
    deploy:
      replicas: 1   # exactly one — see below
    # `sandbox`: to reach the sandbox runner on this host (orchestrator, housekeeping).
    networks:
      - default
      - sandbox
    volumes:
      - backend_logs:/app/backend/logs
      # The SAME attachment mount as backend: the reapers and the orphan-blob
      # sweep delete the files the backend writes.
      - ${BLOB_DATA_PATH:-./data/blobs}:/data/blobs
```

`replicas: 1` on `worker` is deliberate: the leader lock means a second replica's housekeeping would just sit waiting forever (harmless, but pointless). Note that the `backend` service's `--workers 4` flag starts **4 separate OS processes inside that one container**; see "RUN_CONCURRENCY_LIMIT" and "Pool sizing" below for why that number matters on its own, not just as "one web replica".

```mermaid
graph LR
    subgraph "backend (PROCESS_ROLE=web)"
        HTTP[HTTP + WS]
    end
    subgraph "worker (PROCESS_ROLE=worker)"
        HK[Housekeeping<br/>7 loops]
        SCH[Scheduler]
        ORC[Orchestrator]
    end
    subgraph "chat-runner x N (WORKER_ROLES=chat)"
        CHAT[Chat runner]
    end
    HTTP --- PG[(Postgres)]
    HK --- PG
    SCH --- PG
    ORC --- PG
    CHAT --- PG
```

### (c) Scale-out: web × N, one housekeeping worker, scheduler × N, chat runners × N

Once one scheduler instance is genuinely the bottleneck, add a second, dedicated service for it: `worker-scheduler`, running only the `scheduler` role, scaled to as many replicas as you need. Leave the `worker` service from shape (b) exactly as it is; it keeps running housekeeping and the orchestrator (and, harmlessly, its own scheduler loop alongside the new service; the scheduler is safe at any instance count). Chat capacity scales separately, with `CHAT_RUNNER_REPLICAS`.

```yaml
  worker-scheduler:
    image: collhive-backend:local   # the same image line as `backend`
    restart: unless-stopped
    environment:
      # ... same DB/key env vars as worker above ...
      PROCESS_ROLE: worker
      WORKER_ROLES: scheduler
    command: ["python", "-m", "backend.worker"]
    networks:
      - default
      - sandbox   # an automation step may use an environment
    deploy:
      replicas: 3   # scale this number with load — safe at any count
    volumes:
      - backend_logs:/app/backend/logs
      # Required: the entrypoint checks the attachment directory for every
      # worker, and refuses to start without it.
      - ${BLOB_DATA_PATH:-./data/blobs}:/data/blobs
```

Every service (the `web`-mode `backend`, `worker`, `worker-scheduler`) needs the same `DATABASE_URL`, `PGCRYPTO_KEY` and `MESSAGE_ENCRYPTION_KEY` (and every other env var the shipped `backend` service needs): copy its whole `environment:` block rather than picking a subset. The shipped `chat-runner` service already has what it needs. You do not need to set `DB_POOL_SIZE` yourself for any of them; see "Pool sizing" below.

```mermaid
graph LR
    subgraph "backend x N (PROCESS_ROLE=web)"
        HTTP[HTTP + WS]
    end
    subgraph "worker (replicas: 1)"
        HK[Housekeeping<br/>7 loops]
        SCH0[Scheduler]
        ORC[Orchestrator]
    end
    subgraph "worker-scheduler x N (WORKER_ROLES=scheduler)"
        SCH1[Scheduler]
        SCHN[Scheduler ...]
    end
    subgraph "chat-runner x N (WORKER_ROLES=chat)"
        CHAT1[Chat runner]
        CHATN[Chat runner ...]
    end
    HTTP --- PG[(Postgres)]
    HK --- PG
    SCH0 --- PG
    ORC --- PG
    SCH1 --- PG
    SCHN --- PG
    CHAT1 --- PG
    CHATN --- PG
```

### A scheduler tick

Every scheduler instance polls on its own interval (`AUTOMATION_SCHEDULER_INTERVAL_SECONDS`, default 60 seconds). Each tick opens one held database connection for the whole batch, and claims up to 10 due *trigger steps* with `SELECT ... FOR UPDATE SKIP LOCKED`, so two scheduler instances never claim the same one, and an automation instance with two due triggers uses two of the ten and produces two runs. For each claimed trigger step, still on that same connection, it then takes its owning automation instance's own run lock before running it, and releases the lock afterward whether the run succeeded or not:

```mermaid
sequenceDiagram
    participant S as Scheduler instance
    participant DB as Postgres (one held connection)
    participant R as Automation runner

    S->>DB: open connection, claim due trigger steps<br/>(FOR UPDATE SKIP LOCKED, batch of 10)
    DB-->>S: this instance's batch (no overlap with other schedulers)
    loop each claimed trigger step
        S->>DB: try_acquire_run_lock(owning instance id)
        alt lock already held (a manual "Run now" is in progress)
            DB-->>S: not acquired
            S->>DB: push next_run_at forward one poll interval
        else lock acquired
            DB-->>S: acquired
            S->>R: run_automation(...)
            R->>DB: read/write on the SAME held connection<br/>(commits mid-run, connection never changes)
            R-->>S: run finished (or failed)
            S->>DB: release_run_lock(instance id)
        end
    end
    S->>DB: close the held connection
```

The run lock has to be released on the exact connection that acquired it (a database advisory lock is tied to the connection holding it, not to any one transaction inside it), which is why the whole batch runs on one held connection instead of the usual pattern of borrowing a connection per query. This is the same lock a manual "Run now" click or webhook takes before running that instance on the web tier: one lock per automation instance, shared by both entry points, so the two can never race each other.

## Every setting

| Setting | Default | What it does |
|---|---|---|
| `PROCESS_ROLE` | `all` (unset) | Which of the three modes this process runs; see "What runs where" above. |
| `WORKER_ROLES` | `housekeeping,scheduler` | Which work a `worker` process runs: any of `housekeeping`, `scheduler`, `orchestrator`, `chat`. Only *used* when `PROCESS_ROLE=worker`, but *validated* in every mode: an unrecognized entry refuses the process from starting even under `all`/`web`, where it would otherwise do nothing. Setting it to just `scheduler` (with a separate worker left at the default) is how you scale the scheduler out on its own. |
| `AUTOMATION_SCHEDULER_INTERVAL_SECONDS` | 60 seconds | How often each scheduler instance polls for due automations. |
| `CHAT_RUNNER_CONCURRENCY` | 32 | How many chat turns one chat runner runs at once (its slots). |
| `CHAT_RUNNER_POLL_SECONDS` | 3 seconds | How often a chat runner looks at the queue without a wake-up. |
| `CHAT_QUEUE_STALL_SECONDS` | 60 seconds | `/api/health`'s `chat_runner` check is down when a turn a runner could take has waited longer than this. |
| `COMPOSE_PROFILES`, `CHAT_RUNNER_REPLICAS` | unset, 1 | Compose-level, in `.env`: turn on the `chat-runners` (and `environments`) profile, and how many `chat-runner` containers to keep. `collhive.sh update` reads both. |
| `BUS_DATABASE_URL` | unset (`DATABASE_URL`) | A direct Postgres URL for the live bus's LISTEN connection, needed only when `DATABASE_URL` goes through PgBouncer in transaction mode. See [DEPLOYMENT.md, "The live bus"](../../DEPLOYMENT.md#the-live-bus). |
| `WORKER_SCHEMA_WAIT_RETRIES` | 60 | How many times a `worker` retries waiting for the schema to reach the migration head before giving up; see "Migrations" below. |
| `WORKER_SCHEMA_WAIT_POLL_SECONDS` | 5 seconds | How long a `worker` sleeps between those retries. 60 × 5s = 5 minutes by default. |
| — leader-lock key (`HOUSEKEEPING_LEADER_LOCK_KEY`) | fixed, not configurable | The number every housekeeping-capable process locks on to elect a leader. It never changes and there is nothing to set. |
| — leader poll interval (`HOUSEKEEPING_LEADER_POLL_SECONDS`) | 5 seconds, not configurable | Both how often a non-leader instance checks whether the lock has come free, AND how often the leader re-verifies it still holds that exact lock. |
| — web-mode warning delay (`WEB_MODE_HOUSEKEEPING_WARN_SECONDS`) | 60 seconds, not configurable | In `web` mode only: how long to wait, with no housekeeping leader visible, before logging one warning. See "The web-mode warning" below. |
| — sandbox-runner check interval (`SANDBOX_RUNNER_CHECK_SECONDS`) | 60 seconds, not configurable | How often housekeeping checks each sandbox runner. |
| — loop shutdown timeout (`LOOP_SHUTDOWN_TIMEOUT_SECONDS`) | 3 seconds, not configurable | On shutdown, how long to wait for the cancelled background loops, every in-flight manual/webhook run and the running chat turns to actually finish, in one combined wait; see "What happens on shutdown" below. |
| — activity-row removal timeout (`PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS`) | 1 second, not configurable | On shutdown, how long to wait for the process to remove its `process_activity` row. |
| — audit-write drain timeout (`AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS`) | 5 seconds, not configurable | On shutdown, how long to wait for any still-pending audit/trace log writes to finish before disposing the database connection. |
| `RUN_CONCURRENCY_LIMIT` | 8 | How many manual/webhook runs any *one* web-tier process may have in flight at once. Must be >= 1: an invalid value (0, negative, or non-numeric) fails at startup with a clear error naming the variable, rather than silently starting with a broken cap. See "RUN_CONCURRENCY_LIMIT and 429s" below. |
| `DB_POOL_SIZE` | computed; see "Pool sizing" below | How many database connections this process keeps open normally. An explicit value here always wins over the computed default. |
| `DB_MAX_OVERFLOW` | 10 | How many *extra* connections this process may open briefly under load, on top of `DB_POOL_SIZE`. The same for every role; an explicit value always wins. |

Every "not configurable" row above is deliberate: these are implementation constants, not operator knobs, and changing them requires editing `backend/constants.py` and shipping a new image, not an env var. The sandbox runner's own settings are in [DEPLOYMENT.md](../../DEPLOYMENT.md#execution-environments-the-sandbox-runner-optional) and [Adding a remote sandbox runner](remote-runner.md).

## How to operate

### Migrations: exactly one thing ever runs them

The container entrypoint (`backend/docker-entrypoint.sh`) runs `alembic upgrade head` before starting whatever command it was given, for `all` and `web`. A `worker` process never migrates; instead it waits for the schema to reach head first, polling rather than failing on the first check, for up to `WORKER_SCHEMA_WAIT_RETRIES` × `WORKER_SCHEMA_WAIT_POLL_SECONDS` (60 × 5s = 5 minutes by default), after which it logs one CRITICAL line and exits. Raise `WORKER_SCHEMA_WAIT_RETRIES` if your migration history is unusually large (a fresh install applying its full history can take a while, and a worker that gave up too early would just crash-loop under `restart: unless-stopped` while `backend` was still legitimately migrating). The `sandbox-runner` and `egress-proxy` roles have no database and skip migrations too. This is checked by role, not by whether you passed a custom command: the shape-(b)/(c) `backend` service above still migrates even though it overrides its own command to add `--workers 4`, because it's still `PROCESS_ROLE=web`, not `worker`. So across any of the three shapes, exactly one thing ever runs `alembic upgrade head` (the `backend` service, whatever its command) and every `worker`, `worker-scheduler` and `chat-runner` service waits behind it rather than racing it.

### Moving from (a) to (b) to (c) without downtime

**(a) → (b):**

1. Start the new `worker` service (`WORKER_ROLES: housekeeping,scheduler,orchestrator`) and the `chat-runner` service (`COMPOSE_PROFILES=chat-runners`, then `docker compose up -d`) while the existing `all`-mode `backend` keeps running exactly as it is. For a short while both may try to hold the housekeeping leader lock; that's fine: whichever one already has it keeps it, the other just waits. Chat turns are claimed by whichever runner is free, the backend's in-process one included. HTTP is untouched throughout, since the old `backend` hasn't changed yet.
2. Once both are up, switch `backend`'s environment to `PROCESS_ROLE=web` and redeploy it. If `backend` happened to be the housekeeping leader, stopping it stops its loops and releases the lock explicitly; `worker`'s own waiting poll takes it within one poll interval (5 seconds). Turns the old backend was running are handed back to the queue, and a chat runner continues them from their checkpoint. The scheduler and the orchestrator never have a gap, because neither is leader-locked.

**(b) → (c):**

1. Add the `worker-scheduler` service (`WORKER_ROLES=scheduler`, replicas N) alongside the existing `worker`. The moment it starts, it claims work alongside `worker`'s own scheduler loop: no coordination needed, no double-runs, no gap.
2. Raise `CHAT_RUNNER_REPLICAS` for more chat turns at once, then `docker compose up -d`.
3. Add HTTP capacity on `backend` (still in `web` mode) with `--workers N` in its command, or by running more replicas behind your own load balancer.

At no point in either move do you ever stop housekeeping, the scheduler or chat outright: the leader lock (with its liveness check and automatic step-down) guarantees exactly one housekeeping runner at all times, and the scheduler and chat runners tolerate any number of instances throughout.

### Checking which instance holds housekeeping

The leader logs exactly one line when it takes the lock:

```
Housekeeping leader lock acquired — this instance now runs the housekeeping loop group (manifest refresher + reapers).
```

`docker compose logs | grep 'Housekeeping leader lock acquired'` tells you which container logged it last. To ask the database directly instead, connect INSIDE the `postgres` container, the same way [DEPLOYMENT.md](../../DEPLOYMENT.md) backs up and restores it. `$DATABASE_URL`'s `postgresql+asyncpg://` scheme is not one `psql` understands, so `psql "$DATABASE_URL"` fails outright ("database ... does not exist"). The exact lock key below is fixed at `238570002384`, and the arithmetic reverses how Postgres splits one 64-bit lock key into the two 32-bit columns it stores in `pg_locks`:

```console
$ docker compose -f docker-compose.prod.yml exec postgres \
    psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "
  SELECT pid
  FROM pg_locks
  WHERE locktype = 'advisory'
    AND (classid::bigint << 32) | (objid::bigint & 4294967295) = 238570002384;
"
```

Join that `pid` against `pg_stat_activity` if you want the client address or connection start time too.

### RUN_CONCURRENCY_LIMIT and 429s

`RUN_CONCURRENCY_LIMIT` (an env var, default 8) bounds how many manual/webhook runs **any one web-tier process** may have in flight at the same time. It is reserved atomically before the run takes its pool connection (so a burst of truly concurrent triggers can never all observe the same stale count and all get admitted), which is the whole point of the cap. Beyond the limit, the request gets a `429` with the body `This process already has N manual/webhook run(s) in flight (RUN_CONCURRENCY_LIMIT=8) — retry shortly.` instead of a raw connection-pool error. This is separate from, and checked before, the ordinary `409` you get when that *specific* automation instance is already running elsewhere (the run lock from the scheduler-tick diagram above): the `429` is a capacity limit on the whole process, the `409` is a conflict on one instance.

The limit is **per process**, not per container: `backend`'s `--workers 4` flag (shape (b)/(c) above) starts 4 independent OS processes in that one container, each with its own count of runs in flight and its own limit of 8. So the fleet-wide number of manual/webhook runs that can be in flight at once is `RUN_CONCURRENCY_LIMIT × (the number of web-tier processes across every web-mode container)`: for shape (c) with, say, 3 `backend` containers each running `--workers 4`, that's `8 × 12 = 96`.

Raising `RUN_CONCURRENCY_LIMIT` also raises every web-tier process's pool by the same amount, because `DB_POOL_SIZE` on that tier is `RUN_CONCURRENCY_LIMIT + POOL_HEADROOM` (see "Pool sizing" below). Re-do the `max_connections` arithmetic below whenever you change the limit.

Setting `RUN_CONCURRENCY_LIMIT` to 0, a negative number, or anything non-numeric makes the process refuse to start: `backend/constants.py` validates it the moment any process imports that module, before it binds a port or starts a single loop, and raises an error naming `RUN_CONCURRENCY_LIMIT` (a value under 1 would otherwise mean every "Run now"/webhook trigger permanently gets a 429, with nothing telling you why).

### Pool sizing

Every process computes its own database connection pool size (`DB_POOL_SIZE`) automatically at startup, from its resolved `PROCESS_ROLE`/`WORKER_ROLES` (`backend/db/session.py::_resolve_pool_size`). You never need to set it yourself unless you want to override the computed value, which always wins when set:

- **`all` / `web`**: `DB_POOL_SIZE = RUN_CONCURRENCY_LIMIT (8) + POOL_HEADROOM (2) = 10`. Manual/webhook runs execute on this tier, and each one holds one pool connection for its whole duration (including the time spent waiting on the AI model), so the pool is sized to let every concurrent run have one, plus headroom for ordinary request handling. `all` mode's own loops and in-process chat runner share this pool.
- **`worker`**: `POOL_HEADROOM (2)`, plus 1 for `housekeeping` (the leader lock's held connection), 1 for `scheduler` (the claim batch's held connection; it works through its batch one automation at a time), 3 for `orchestrator`, and, for `chat`, one connection per 2 slots of `CHAT_RUNNER_CONCURRENCY` (16 with the default 32). So: 4 for the default `housekeeping,scheduler`, 7 for shape (b)'s `worker`, 3 for `worker-scheduler`, 18 for a `chat-runner`. A chat turn holds a pooled connection only for its short database work, never while it waits on a model, a tool or a sandbox, which is why slots are not connections.

`DB_MAX_OVERFLOW` (default 10, the same for every role) is the extra headroom on top of the pool, for a brief burst above `DB_POOL_SIZE`. **The live bus adds one more connection per process that has it**, outside the pool: every `all`/`web` process, and every `chat` worker.

**Fitting the whole fleet under Postgres's `max_connections`.** Add up `DB_POOL_SIZE + DB_MAX_OVERFLOW` (+ 1 for the bus where it applies) for every process in your deployment (remember that a `--workers N` flag multiplies one container into N processes) and keep the total comfortably under Postgres's own `max_connections` setting (100 by default on a stock Postgres, unless you've changed it), with room left for `psql`, migrations, and anything else that connects directly. Worked example for shape (c) with 3 `backend` containers at `--workers 4` (12 web-tier processes), 1 `worker` (`housekeeping,scheduler,orchestrator`), 3 `worker-scheduler` replicas and 2 `chat-runner` replicas:

```
12 web-tier processes  × (10 + 10 + 1) = 252
1  worker              × ( 7 + 10)     =  17
3  scheduler workers   × ( 3 + 10)     =  39
2  chat runners        × (18 + 10 + 1) =  58
                                         -----
                                          366
```

That's well over a default `max_connections` of 100. At this scale you need to either raise `max_connections` on your Postgres instance, or reduce `DB_MAX_OVERFLOW` (the overflow is burst headroom, not steady-state; most deployments never actually touch it), before adding this many processes. The sandbox runner and the egress proxy hold no database connection.

### The web-mode warning

A `web`-mode instance runs no loops itself, but it watches. If no housekeeping leader is visible after 60 seconds, it logs exactly one warning:

```
No housekeeping leader detected after 60s in `web` mode — no instance appears to be running the manifest refresher or the reapers (OAuth-consent, native-auth-codes, conversation-retention, automation-run). Start a `worker` process (PROCESS_ROLE=worker, WORKER_ROLES including housekeeping) or an `all`-mode instance. See DEPLOYMENT.md.
```

It checks once per process start, not on a repeating timer: restart the `web` process and it checks again from zero. This warning never fires in `all` mode, because that mode always runs housekeeping itself. If you see it: you switched `backend` to `web` mode without ever starting a `worker` (or you started one with `WORKER_ROLES` that excludes `housekeeping`). Fix it by starting a `worker` process with `housekeeping` in its `WORKER_ROLES` (the default already includes it).

There is no such warning for a missing chat runner: `/api/health` reports `checks.chat_runner: down` and the admin dashboard's **Chat runners** panel says prompts are waiting.

### What happens on shutdown

Every mode that runs loops, chat turns or HTTP shuts down the same way, on `SIGTERM` (a plain `docker stop`/`Ctrl-C`) or `SIGINT`. It does five things, in order:

1. Cancel every running loop task, request cancellation of every in-flight manual/webhook run, and stop the chat runner (it stops claiming and gives running turns a short drain): together, not one after the other.
2. Wait, once, up to `LOOP_SHUTDOWN_TIMEOUT_SECONDS` (3 seconds), for all of that to actually finish. Anything still stuck longer than that is logged as one warning and left behind; shutdown keeps going rather than waiting on it forever. A chat turn still running is handed back to the queue, and a chat runner (another one, or this one after it restarts) continues it from its checkpoint.
3. Remove the process's own `process_activity` row, capped at `PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS` (1 second).
4. Drain any audit/trace log write that was still in flight, capped at `AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS` (5 seconds).
5. Close the live bus and the database connection pool.

**The in-flight-run rule:** a manual/webhook run, or a scheduled run the scheduler's own loop task was in the middle of, that gets cancelled *within* step 2's bounded wait is closed as `error` on the spot, with a message that says the process was shut down mid-run, not that the run itself failed, rather than being left looking like it's still running. One that doesn't finish unwinding inside that 3-second window is left pending instead (the warning counts them; only the stuck *loops* are named); the automation-run reaper (a housekeeping loop) is the backstop that later closes it, the same backstop that handles a process killed outright (`SIGKILL`, an out-of-memory kill), which skips this whole graceful sequence.

**The arithmetic, once:** steps 2 to 4 total `3 + 1 + 5 = 9 seconds`, worst case, before step 5 and the process's own exit. Docker's default `stop_grace_period` (how long it waits after `SIGTERM` before forcibly killing the container) is **10 seconds**, and the shipped compose file sets no override for `backend`, so that default applies; 9 seconds worst case leaves about 1 second of headroom. The shipped `chat-runner` service sets `stop_grace_period: 15s`, so a stopping runner has time to hand its turns back. **Keep `stop_grace_period` at 10 seconds or more** if you override it in your own compose file, and if you ever raise one of the timeout constants above, re-check that this arithmetic still leaves headroom; otherwise a slow write or a stuck loop gets killed mid-shutdown instead of finishing cleanly.

### Two kinds of run, two places they execute

Worth being precise about, since two settings above (`RUN_CONCURRENCY_LIMIT`, and the "web tier" half of pool sizing) apply to only one of them:

- A **manual "Run now" click or a webhook** always executes on the web-tier process that received the HTTP request (`all` or `web` mode). This guide calls these "runs in flight" throughout: they're tracked as tasks in that one process's memory, which is exactly what `RUN_CONCURRENCY_LIMIT` counts and caps.
- A **scheduled run** (one the scheduler loop claimed on its own tick) executes on whichever `scheduler`-role process (`all`, or a `worker`/`worker-scheduler`) claimed it. It is never counted against `RUN_CONCURRENCY_LIMIT` and never called "in flight" in this guide, to keep the two apart; its own concurrency is bounded structurally instead (one held connection per scheduler instance, processing its claimed batch one automation at a time).

### Rules to never break

1. **Never run `web` without also running housekeeping somewhere.** A `web`-mode process runs no loops at all. If nothing else is running as `all` or as a `worker` with `housekeeping` in its roles, nothing refreshes MCP manifests, nothing reaps expired data, nothing closes abandoned runs and no sandbox runner is checked: silently, forever, until you see the one warning at 60 seconds (or don't, if you weren't watching the logs). Always pair a `web`-mode `backend` with a `worker` (or keep at least one `all`-mode instance around).
2. **Never run `web` without a chat runner somewhere.** With no `all`-mode instance and no `chat` worker, every prompt waits forever. The same goes for `scheduler` (automations never run on time) and, if you use environments or services, `orchestrator` (builds and tests stay queued).
3. **Never run more than one `scheduler`-role instance on an old backend image**. A build without the fix can strand the per-instance run lock on the wrong database connection, and every later scheduled tick for that automation instance can be refused until that connection is recycled. Every current release includes the fix.

## Related reading

- [Adding a remote sandbox runner](remote-runner.md): running environments and services on another machine.
- [DEPLOYMENT.md](../../DEPLOYMENT.md#process-roles-splitting-the-background-loops-from-the-web-tier): the production reference this guide expands on, including [the live bus](../../DEPLOYMENT.md#the-live-bus) and [chat runners](../../DEPLOYMENT.md#chat-runners).
- [ARCHITECTURE.md](../../ARCHITECTURE.md#process-roles): the as-built design behind every setting above.
- [Running CollHive in development](development.md): `make dev` always runs in `all` mode; the process-role split is a production/self-hosting concern only.
