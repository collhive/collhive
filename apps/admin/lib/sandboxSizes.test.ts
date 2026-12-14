import { describe, expect, it } from "vitest";
import {
  cpusText,
  environmentSizeBodyOf,
  environmentSizeDraftOf,
  environmentSizeErrors,
  gibInput,
  hostText,
  hostWarning,
  memoryRuleBroken,
  mibOfGib,
  mibText,
  needsAsk,
  needsSizeText,
  runnerSizeDraftOf,
  runnerSizeErrors,
  runnerSizeLines,
  runnerSizePatchOf,
  runnerSizeText,
  tooSmallReason,
} from "./sandboxSizes";

const RUNNER = {
  default_cpus: 1,
  default_memory_mib: 2048,
  default_work_mib: 1024,
  max_cpus: 4,
  max_memory_mib: 8192,
  max_work_mib: 2048,
};

describe("wording", () => {
  it("words CPUs and MiB as the server does", () => {
    expect(cpusText(1)).toBe("1 CPU");
    expect(cpusText(4)).toBe("4 CPUs");
    expect(mibText(2048)).toBe("2 GiB");
    expect(mibText(1536)).toBe("1.5 GiB");
    expect(mibText(1000)).toBe("1000 MiB");
    expect(mibText(512)).toBe("512 MiB");
  });

  it("words a runner's size for the list", () => {
    expect(runnerSizeText(RUNNER)).toBe("1 CPU · 2 GiB (max 4 CPUs · 8 GiB)");
  });

  it("words the host once it is known, and not before", () => {
    expect(hostText({ host_cpus: 16, host_memory_mib: 65536 })).toBe("Host: 16 CPUs · 64 GiB");
    expect(hostText({ host_cpus: null, host_memory_mib: null })).toBeNull();
    expect(hostText({})).toBeNull();
  });

  it("warns only when a maximum is more than the host has", () => {
    const host = { host_cpus: 4, host_memory_mib: 8192 };
    expect(hostWarning(host, { cpus: 4, memoryMib: 8192 })).toBeNull();
    expect(hostWarning(host, { cpus: 8, memoryMib: 1024 })).toBe(
      "Docker refuses a sandbox with more CPUs than the host has."
    );
    expect(hostWarning(host, { cpus: 1, memoryMib: 16384 })).toMatch(/memory maximum/);
    expect(hostWarning({}, { cpus: 99, memoryMib: 99999 })).toBeNull();
  });
});

describe("GiB and MiB", () => {
  it("reads any positive GiB as whole MiB, and shows an off-step MiB exactly", () => {
    expect(mibOfGib("2.93")).toBe(3000);
    expect(mibOfGib(gibInput(3000))).toBe(3000);
    expect(gibInput(3000)).toBe("2.9296875");
  });

  it("reads GiB in steps of 0.5 as MiB", () => {
    expect(mibOfGib("2")).toBe(2048);
    expect(mibOfGib("1.5")).toBe(1536);
    expect(mibOfGib("0.5")).toBe(512);
    expect(gibInput(1536)).toBe("1.5");
    expect(gibInput(2048)).toBe("2");
  });

  it.each(["", "abc", "-1", "0", "1e3", "2,5"])("refuses %j", (text) => {
    expect(mibOfGib(text)).toBeNull();
  });
});

describe("a runner's sizes as a form", () => {
  it("sends only what changed, in MiB", () => {
    const base = runnerSizeDraftOf({ ...RUNNER, max_work_mib: 1024 });
    expect(runnerSizePatchOf(base, base)).toEqual({});
    expect(runnerSizePatchOf({ ...base, max_cpus: "8", max_work_mib: "4" }, base)).toEqual({
      max_cpus: 8,
      max_work_mib: 4096,
    });
  });

  it("starts a new runner at today's size", () => {
    expect(runnerSizeDraftOf(null)).toEqual({
      default_cpus: "1",
      default_memory_mib: "2",
      default_work_mib: "1",
      max_cpus: "1",
      max_memory_mib: "2",
      max_work_mib: "1",
    });
  });
});

describe("a record's size against a runner", () => {
  it("names the first dimension that does not fit", () => {
    expect(tooSmallReason(RUNNER, { cpus: 8 })).toBe("too small: max 4 CPUs");
    expect(tooSmallReason(RUNNER, { memory_mib: 16384 })).toBe("too small: max 8 GiB");
    expect(tooSmallReason(RUNNER, { work_mib: 4096 })).toBe("too small: max 2 GiB of work space");
  });

  it("also applies the 768 MiB rule to the work space against the memory it would get", () => {
    expect(memoryRuleBroken(2048, 1024)).toBe(false);
    expect(memoryRuleBroken(1024, 512)).toBe(true);
    const r = { ...RUNNER, default_memory_mib: 2048, default_work_mib: 1024 };
    expect(tooSmallReason(r, { cpus: null, memory_mib: 1024, work_mib: null })).toMatch(/768 MiB/);
    expect(tooSmallReason(r, { memory_mib: null, work_mib: 2048 })).toMatch(/768 MiB/);
    expect(tooSmallReason(r, { cpus: 2 })).toBeNull(); // a service asks for no work space
  });

  it("words the list's two compact lines", () => {
    expect(runnerSizeLines(RUNNER)).toEqual(["1 CPU · 2 GiB", "max 4 · 8 GiB"]);
  });

  it("fits at the edge, and when it asks for nothing", () => {
    expect(tooSmallReason(RUNNER, { cpus: 4, memory_mib: 8192, work_mib: 2048 })).toBeNull();
    expect(tooSmallReason(RUNNER, { cpus: null, memory_mib: null })).toBeNull();
    expect(tooSmallReason(RUNNER, null)).toBeNull();
    expect(tooSmallReason(RUNNER, undefined)).toBeNull();
  });
});

describe("an environment's size as a form", () => {
  it("is empty when the environment asks for nothing", () => {
    expect(environmentSizeDraftOf({ cpus: null, memory_mib: null, work_mib: null })).toEqual({
      cpus: "",
      memoryGib: "",
      workGib: "",
    });
  });

  it("holds memory and work space in GiB", () => {
    expect(environmentSizeDraftOf({ cpus: 4, memory_mib: 6144, work_mib: 1536 })).toEqual({
      cpus: "4",
      memoryGib: "6",
      workGib: "1.5",
    });
  });

  it("sends nothing when nothing changed", () => {
    const stored = environmentSizeDraftOf({ cpus: 4, memory_mib: 6144, work_mib: null });
    expect(environmentSizeBodyOf(stored, stored)).toEqual({});
  });

  it("sends a number when set, null when cleared, and only the fields that changed", () => {
    const stored = environmentSizeDraftOf({ cpus: 4, memory_mib: 6144, work_mib: null });
    expect(environmentSizeBodyOf({ ...stored, cpus: "", workGib: "2" }, stored)).toEqual({
      cpus: null,
      work_mib: 2048,
    });
  });

  it("judges only the fields that changed, so a stored off-step value never blocks", () => {
    const stored = environmentSizeDraftOf({ cpus: null, memory_mib: 3000, work_mib: null });
    expect(environmentSizeErrors(stored, stored)).toEqual({});
    expect(
      runnerSizeErrors(
        runnerSizeDraftOf({ ...RUNNER, max_memory_mib: 3000 }),
        runnerSizeDraftOf({ ...RUNNER, max_memory_mib: 3000 })
      )
    ).toEqual({});
    const base = runnerSizeDraftOf(RUNNER);
    expect(Object.keys(runnerSizeErrors({ ...base, max_cpus: "x" }, base))).toEqual(["max_cpus"]);
  });

  it("flags what cannot be read and accepts an empty field", () => {
    expect(environmentSizeErrors({ cpus: "", memoryGib: "", workGib: "" })).toEqual({});
    const errors = environmentSizeErrors({ cpus: "1.5", memoryGib: "abc", workGib: "x" });
    expect(Object.keys(errors).sort()).toEqual(["cpus", "memory_mib", "work_mib"]);
  });
});

describe("a definition's size", () => {
  it("is null when the definition states none", () => {
    expect(needsSizeText("workspace", {})).toBeNull();
    expect(needsAsk("workspace", {})).toBeNull();
  });

  it("words what a workspace asks for", () => {
    expect(needsSizeText("workspace", { cpus: 4, memory_mib: 8192, work_mib: 4096 })).toBe(
      "Asks for 4 CPUs · 8 GiB · 4 GiB work space"
    );
  });

  it("counts a service's always-stated memory only above the default", () => {
    expect(needsSizeText("service", { cpus: null, memory_mib: 2048 })).toBeNull();
    expect(needsSizeText("service", { cpus: null, memory_mib: 4096 })).toBe("Asks for 4 GiB");
    expect(needsSizeText("service", { cpus: 2, memory_mib: 2048 })).toBe("Asks for 2 CPUs");
    expect(needsAsk("service", { cpus: 2, memory_mib: 2048 })).toEqual({
      cpus: 2,
      memory_mib: 2048,
      work_mib: undefined,
    });
  });
});
