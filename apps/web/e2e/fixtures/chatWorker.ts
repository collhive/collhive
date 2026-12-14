import { type ChildProcess, spawn } from "node:child_process";
import { once } from "node:events";
import fs from "node:fs";
import path from "node:path";

/**
 * A separate chat runner worker process:
 * `python -m backend.worker` with `PROCESS_ROLE=worker WORKER_ROLES=chat`, on the
 * same database as the backend under test. A spec starts it, stops it
 * (SIGTERM: the graceful path - the worker hands its unfinished turns back and
 * removes its presence row) and starts it again, to show what a prompt does
 * with and without a runner.
 *
 * The backend under test must itself be in the `web` role (so it runs no
 * turns): `E2E_BACKEND_PROCESS_ROLE=web make e2e-up`. The spec skips itself on an
 * environment whose backend already runs a chat runner.
 */
export interface ChatWorker {
  readonly running: boolean;
  start(): Promise<void>;
  /** SIGTERM, then wait for the process to exit. */
  stop(): Promise<void>;
  /** The worker's log so far (for a failure message). */
  log(): string;
}

const REPO_ROOT = path.resolve(__dirname, "../../../..");

export function chatWorker(opts: { database: string; logFile?: string }): ChatWorker {
  let child: ChildProcess | undefined;
  let output = "";
  const python = process.env.E2E_PYTHON ?? path.join(REPO_ROOT, ".venv", "bin", "python3");

  return {
    get running() {
      return child !== undefined && child.exitCode === null && child.signalCode === null;
    },
    log: () => output,
    async start() {
      if (this.running) return;
      output = "";
      child = spawn(python, ["-m", "backend.worker"], {
        cwd: REPO_ROOT,
        env: {
          ...process.env,
          DATABASE_URL: `postgresql+asyncpg:///${opts.database}`,
          PROCESS_ROLE: "worker",
          WORKER_ROLES: "chat",
          ENVIRONMENT: "dev",
          PGCRYPTO_KEY: "dev-pgcrypto-key-change-in-prod",
          // A short poll: the turn that waited for a runner starts quickly once one is back.
          CHAT_RUNNER_POLL_SECONDS: "0.5",
          // (MESSAGE_ENCRYPTION_KEY is left unset like the backend's: the dev default applies.)
        },
        stdio: ["ignore", "pipe", "pipe"],
      });
      const sink = (chunk: Buffer) => {
        output += chunk.toString();
        if (opts.logFile) fs.appendFileSync(opts.logFile, chunk);
      };
      child.stdout?.on("data", sink);
      child.stderr?.on("data", sink);
    },
    async stop() {
      const proc = child;
      if (!proc || proc.exitCode !== null || proc.signalCode !== null) return;
      const exited = once(proc, "exit");
      proc.kill("SIGTERM");
      const timer = setTimeout(() => proc.kill("SIGKILL"), 20000);
      try {
        await exited;
      } finally {
        clearTimeout(timer);
      }
    },
  };
}
