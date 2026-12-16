import type { ServiceDaemonDefinition } from "@collhive/types";
import { describe, expect, it } from "vitest";
import {
  daemonChanges,
  daemonStateLabel,
  daemonStateVariant,
  failedNotice,
  hasDaemonChanges,
  lastLines,
  limitsText,
  readyText,
} from "./serviceDaemons";

const WEB: ServiceDaemonDefinition = {
  name: "web",
  command: ["run"],
  ready: { port: 8888, timeout_seconds: 30 },
  restart: "on_failure",
  memory_mib: 256,
  max_processes: 64,
};

describe("states", () => {
  it("labels every state and colours the good, in-progress and bad ones", () => {
    expect(daemonStateLabel("exhausted")).toBe("Out of restarts");
    expect(daemonStateLabel("not_running")).toBe("Not running");
    expect(daemonStateVariant("ready")).toBe("success");
    expect(daemonStateVariant("exhausted")).toBe("error");
    expect(daemonStateVariant("restarting")).toBe("warn");
    expect(daemonStateVariant("starting")).toBe("accent-outline");
    expect(daemonStateVariant("unknown")).toBe("muted");
  });
});

describe("what a daemon declares", () => {
  it("describes the ready check and the limits", () => {
    expect(readyText(WEB.ready)).toBe("port 8888, up to 30 s");
    expect(readyText({ command: ["check", "-x"], timeout_seconds: 10 })).toBe(
      "command check -x, up to 10 s"
    );
    expect(readyText({ port: 80 })).toBe("port 80");
    expect(readyText(undefined)).toBe("none (ready once started)");
    expect(limitsText(WEB)).toBe("256 MiB memory, 64 processes, restarted on failure");
    expect(limitsText({ ...WEB, restart: "never" })).toContain("never restarted");
  });

  it("says when the give-up ends", () => {
    const now = Date.parse("2026-12-16T10:00:00Z");
    expect(failedNotice("2026-12-16T10:25:00Z", now)).toContain(
      "Calls run without it. It is retried in 25 minutes, or sooner"
    );
    expect(failedNotice("2026-12-16T10:00:10Z", now)).toContain("It is retried shortly, or sooner");
    expect(failedNotice(null, now)).toContain("It is retried shortly");
    expect(failedNotice(null, now)).not.toMatch(/until|any moment/);
  });
});

describe("daemonChanges", () => {
  it("finds added, removed and changed daemons by name", () => {
    const changes = daemonChanges(
      [
        { ...WEB, memory_mib: 512 },
        { ...WEB, name: "new" },
      ],
      [WEB, { ...WEB, name: "old" }]
    );
    expect(changes).toEqual({ added: ["new"], removed: ["old"], changed: ["web"] });
    expect(hasDaemonChanges(changes)).toBe(true);
    expect(hasDaemonChanges(daemonChanges([WEB], [WEB]))).toBe(false);
    expect(daemonChanges(null, undefined)).toEqual({ added: [], removed: [], changed: [] });
  });
});

describe("lastLines", () => {
  it("keeps the end of a long log", () => {
    const log = Array.from({ length: 300 }, (_, i) => `line ${i}`).join("\n");
    const cut = lastLines(log, 200).split("\n");
    expect(cut).toHaveLength(200);
    expect(cut.at(-1)).toBe("line 299");
    expect(lastLines("short")).toBe("short");
  });
});
