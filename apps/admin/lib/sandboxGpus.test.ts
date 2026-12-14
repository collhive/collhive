import { describe, expect, it } from "vitest";
import {
  DEDICATED_WARNING,
  gpuCountText,
  gpuKindOf,
  gpuLine,
  gpuOptionText,
  gpuReason,
  gpuText,
  gpuUseText,
  needsGpu,
  needsGpuText,
} from "@/lib/sandboxGpus";

const L4 = { id: "nvidia:0", vendor: "nvidia", model: "NVIDIA L4", memory_mib: 24576 } as const;
const MI210 = {
  id: "amd:renderD129",
  vendor: "amd",
  model: "Instinct MI210",
  memory_mib: 65536,
} as const;
const ARC = {
  id: "intel:renderD128",
  vendor: "intel",
  model: "Intel GPU 0x56a0",
  memory_mib: null,
} as const;
const busy = { environment_id: "e1", environment_name: "Render env" };

describe("the wording of a runner's GPUs", () => {
  it("names the vendor once and shows the memory in GiB", () => {
    expect(gpuText(L4)).toBe("NVIDIA L4 · 24 GiB");
    expect(gpuText(MI210)).toBe("AMD Instinct MI210 · 64 GiB");
    expect(gpuText({ vendor: "nvidia", model: "Tesla T4", memory_mib: 16384 })).toBe(
      "NVIDIA Tesla T4 · 16 GiB"
    );
  });

  it("names an Intel GPU and says memory not reported when it reports none", () => {
    expect(gpuText(ARC)).toBe("Intel GPU 0x56a0 · memory not reported");
    expect(gpuText({ vendor: "intel", model: "Onboard IGD", memory_mib: null })).toBe(
      "Intel Onboard IGD · memory not reported"
    );
    expect(gpuLine({ ...ARC, in_use_by: busy })).toBe(
      "Intel GPU 0x56a0 · memory not reported · in use by «Render env»"
    );
  });

  it("says who holds a GPU, or that it is free", () => {
    expect(gpuUseText({ in_use_by: null })).toBe("free");
    expect(gpuUseText({ in_use_by: busy })).toBe("in use by «Render env»");
    expect(gpuUseText({ in_use_by: { environment_id: "e1", environment_name: null } })).toBe(
      "in use"
    );
    expect(gpuLine({ ...L4, in_use_by: busy })).toBe("NVIDIA L4 · 24 GiB · in use by «Render env»");
    expect(gpuLine({ ...L4, in_use_by: null })).toBe("NVIDIA L4 · 24 GiB · free");
  });

  it("counts a runner's GPUs and the free ones, none for a runner that reports none", () => {
    expect(gpuCountText([])).toBeNull();
    expect(gpuCountText([{ ...L4, in_use_by: null }])).toBe("1 GPU, 1 free");
    expect(
      gpuCountText([
        { ...L4, in_use_by: busy },
        { ...MI210, in_use_by: null },
      ])
    ).toBe("2 GPUs, 1 free");
    expect(gpuCountText([{ ...L4, in_use_by: busy }])).toBe("1 GPU, 0 free");
  });

  it("carries the dedicated-runner warning", () => {
    expect(DEDICATED_WARNING).toBe(
      "Runs GPU sandboxes: a sandbox escape through the GPU driver lands on this host. Keep nothing else on it."
    );
  });
});

describe("why a runner cannot serve a GPU", () => {
  const dedicated = { dedicated: true, gpus: [L4] };

  it("serves nothing but none, whatever it reports, unless it is dedicated", () => {
    expect(gpuReason({ dedicated: false, gpus: [L4, MI210] }, "any")).toBe("not dedicated");
    expect(gpuReason({ dedicated: false, gpus: [L4] }, "nvidia")).toBe("not dedicated");
    expect(gpuReason({ dedicated: undefined, gpus: undefined }, "nvidia")).toBe("not dedicated");
    expect(gpuReason({ dedicated: false, gpus: [] }, "none")).toBeNull();
    expect(gpuReason({ dedicated: false, gpus: [] }, null)).toBeNull();
  });

  it("needs a matching GPU on a dedicated runner", () => {
    expect(gpuReason(dedicated, "nvidia")).toBeNull();
    expect(gpuReason(dedicated, "any")).toBeNull();
    expect(gpuReason(dedicated, "amd")).toBe("no GPU");
    expect(gpuReason({ dedicated: true, gpus: [] }, "any")).toBe("no GPU");
    expect(gpuReason({ dedicated: true }, "any")).toBe("no GPU");
    expect(gpuReason({ dedicated: true, gpus: [MI210] }, "amd")).toBeNull();
  });

  it("takes an Intel GPU for intel and for any, and nothing else for it", () => {
    expect(gpuReason({ dedicated: true, gpus: [ARC] }, "intel")).toBeNull();
    expect(gpuReason({ dedicated: true, gpus: [ARC] }, "any")).toBeNull();
    expect(gpuReason({ dedicated: true, gpus: [ARC] }, "nvidia")).toBe("no GPU");
    expect(gpuReason({ dedicated: true, gpus: [L4, MI210] }, "intel")).toBe("no GPU");
    expect(gpuReason({ dedicated: false, gpus: [ARC] }, "intel")).toBe("not dedicated");
  });
});

describe("the GPU select's options", () => {
  const box = (over: Record<string, unknown>) => ({
    display_name: "Render box",
    dedicated: true,
    gpus: [L4],
    ...over,
  });

  it("names the reason and disables what the runner cannot serve", () => {
    expect(gpuOptionText("none", box({ dedicated: false }))).toEqual({
      text: "None",
      disabled: false,
    });
    expect(gpuOptionText("nvidia", box({}))).toEqual({ text: "NVIDIA", disabled: false });
    expect(gpuOptionText("amd", box({}))).toEqual({
      text: "AMD (Render box reports none)",
      disabled: true,
    });
    expect(gpuOptionText("intel", box({}))).toEqual({
      text: "Intel (Render box reports none)",
      disabled: true,
    });
    expect(gpuOptionText("intel", box({ gpus: [ARC] }))).toEqual({
      text: "Intel",
      disabled: false,
    });
    expect(gpuOptionText("any", box({ dedicated: false }))).toEqual({
      text: "Any (Render box is not dedicated)",
      disabled: true,
    });
  });

  it("offers everything when the runner is not known (the create form)", () => {
    for (const kind of ["any", "nvidia", "amd", "intel"] as const) {
      expect(gpuOptionText(kind, null).disabled).toBe(false);
      expect(gpuOptionText(kind, undefined).disabled).toBe(false);
    }
  });
});

describe("what a definition asks for", () => {
  it("words each kind and nothing for none", () => {
    expect(needsGpuText({ gpu: "nvidia" })).toBe("Asks for a GPU (NVIDIA)");
    expect(needsGpuText({ gpu: "amd" })).toBe("Asks for a GPU (AMD)");
    expect(needsGpuText({ gpu: "intel" })).toBe("Asks for a GPU (Intel)");
    expect(needsGpuText({ gpu: "any" })).toBe("Asks for a GPU");
    expect(needsGpuText({ gpu: "none" })).toBeNull();
    expect(needsGpuText({})).toBeNull();
    expect(needsGpu({ gpu: "nvidia" })).toBe("nvidia");
    expect(needsGpu({ gpu: "none" })).toBeNull();
    expect(needsGpu({})).toBeNull();
  });

  it("reads anything it does not know as none", () => {
    expect(gpuKindOf("matrox")).toBe("none");
    expect(gpuKindOf("intel")).toBe("intel");
    expect(gpuKindOf(undefined)).toBe("none");
    expect(gpuKindOf("amd")).toBe("amd");
  });
});
