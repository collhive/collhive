import { describe, expect, it } from "vitest";
import {
  daemonBodyOf,
  daemonDraftOf,
  daemonFormPathOf,
  ENVIRONMENT_MAX_DAEMONS,
  newDaemon,
  validateDaemons,
} from "./environmentDaemons";

const ok = (over = {}) => newDaemon({ name: "browser", command: "chromium\n--headless", ...over });

describe("daemon drafts", () => {
  it("round-trips a stored daemon through the draft and back", () => {
    const stored = {
      name: "browser",
      command: ["chromium", "--headless"],
      ready: { port: 9222, timeout_seconds: 30 },
      restart: "never" as const,
      memory_mib: 512,
      max_processes: 100,
      env: { HOME: "/tmp/h", MODE: "a=b" },
    };
    expect(daemonBodyOf(daemonDraftOf(stored))).toEqual(stored);
  });

  it("sends no ready check and no env when none are set", () => {
    const body = daemonBodyOf(ok());
    expect(body.ready).toBeNull();
    expect(body.env).toBeNull();
    expect(body.command).toEqual(["chromium", "--headless"]);
  });

  it("reads a ready command, one argument per line", () => {
    const body = daemonBodyOf(ok({ readyKind: "command", readyCommand: "sh\n-c\ntrue" }));
    expect(body.ready).toEqual({ command: ["sh", "-c", "true"], timeout_seconds: 60 });
  });
});

describe("validateDaemons", () => {
  it("accepts a plain daemon", () => {
    expect(validateDaemons([ok()])).toEqual({});
  });

  it("checks the name, the command, the ready check, the limits and the env", () => {
    const errors = validateDaemons([
      ok({
        name: "Bad Name",
        command: "",
        readyKind: "port",
        readyPort: "70000",
        memory: "1",
        processes: "0",
        env: "1BAD=x",
      }),
    ]);
    expect(Object.keys(errors).sort()).toEqual([
      "daemons[0].command",
      "daemons[0].env",
      "daemons[0].max_processes",
      "daemons[0].memory_mib",
      "daemons[0].name",
      "daemons[0].ready",
    ]);
  });

  it("refuses a repeated name on the later row, and more than the maximum", () => {
    const errors = validateDaemons([ok(), ok()]);
    expect(errors["daemons[1].name"]).toBe("Another daemon uses this name.");
    const many = Array.from({ length: ENVIRONMENT_MAX_DAEMONS + 1 }, (_v, i) =>
      ok({ name: `d${i}` })
    );
    expect(validateDaemons(many).daemons).toBe(`At most ${ENVIRONMENT_MAX_DAEMONS} daemons.`);
  });
});

describe("daemonFormPathOf", () => {
  it("lands a refusal on the field that shows it", () => {
    const rows = [ok(), ok({ name: "other" })];
    expect(daemonFormPathOf("daemons[1].ready.port", rows)).toBe("daemons[1].ready");
    expect(daemonFormPathOf("daemons[0].command[2]", rows)).toBe("daemons[0].command");
    expect(daemonFormPathOf("daemons[0].memory_mib", rows)).toBe("daemons[0].memory_mib");
    expect(daemonFormPathOf("daemons[5].name", rows)).toBeNull();
    expect(daemonFormPathOf("daemons.memory_mib", rows)).toBe("daemons");
  });
});
