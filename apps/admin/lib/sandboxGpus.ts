import type {
  DefinitionNeeds,
  EnvironmentGpu,
  SandboxRunnerGpu,
  SandboxRunnerRef,
} from "@collhive/types";
import { mibText } from "@/lib/sandboxSizes";

/**
 * Pure helpers behind GPU sandboxes on a runner, an environment and a definition.
 * The server is authoritative: a GPU runs only on a runner dedicated to GPU sandboxes that
 * reports a matching GPU, and every refusal names its reason. These word the runner's GPUs, the
 * reasons an option cannot be chosen, and what a definition asks for.
 */

/** The warning shown beside the Dedicated checkbox, and again when it is saved. */
export const DEDICATED_WARNING =
  "Runs GPU sandboxes: a sandbox escape through the GPU driver lands on this host. Keep nothing else on it.";

/** The GPU select's options, in order (None is the default). */
export const GPU_KINDS: readonly EnvironmentGpu[] = ["none", "any", "nvidia", "amd", "intel"];

const KIND_LABEL: Record<EnvironmentGpu, string> = {
  none: "None",
  any: "Any",
  nvidia: "NVIDIA",
  amd: "AMD",
  intel: "Intel",
};

export function gpuKindLabel(kind: EnvironmentGpu): string {
  return KIND_LABEL[kind];
}

/** The refusal codes the server answers a GPU the runner cannot give with (they carry
 * `field: "gpu"`). */
export const GPU_REFUSAL_CODES: readonly string[] = ["runner_not_dedicated", "runner_has_no_gpu"];

/** The reading of a GPU kind stored on a record or typed on a form, else "none". */
export function gpuKindOf(value: unknown): EnvironmentGpu {
  return GPU_KINDS.includes(value as EnvironmentGpu) ? (value as EnvironmentGpu) : "none";
}

/** "NVIDIA L4 · 24 GiB": vendor, model and memory as the runner reported them. A GPU that
 * reports no memory (an Intel one: its driver exposes none) reads "memory not reported". */
export function gpuText(gpu: Pick<SandboxRunnerGpu, "vendor" | "model" | "memory_mib">): string {
  const vendor = KIND_LABEL[gpu.vendor];
  const model = gpu.model.trim();
  const name = model.toUpperCase().startsWith(vendor.toUpperCase())
    ? model
    : `${vendor} ${model}`.trim();
  return `${name} · ${gpu.memory_mib ? mibText(gpu.memory_mib) : "memory not reported"}`;
}

/** "in use by «Render env»", "in use" when the holder's name is not known, or "free". */
export function gpuUseText(gpu: Pick<SandboxRunnerGpu, "in_use_by">): string {
  if (!gpu.in_use_by) return "free";
  return gpu.in_use_by.environment_name
    ? `in use by «${gpu.in_use_by.environment_name}»`
    : "in use";
}

/** "NVIDIA L4 · 24 GiB · in use by «Render env»" as the runner's panel lists each GPU. */
export function gpuLine(gpu: SandboxRunnerGpu): string {
  return `${gpuText(gpu)} · ${gpuUseText(gpu)}`;
}

/** "2 GPUs, 1 free" for a runner's list row; null when it reports none. */
export function gpuCountText(gpus: readonly SandboxRunnerGpu[]): string | null {
  if (gpus.length === 0) return null;
  const free = gpus.filter((g) => !g.in_use_by).length;
  return `${gpus.length} ${gpus.length === 1 ? "GPU" : "GPUs"}, ${free} free`;
}

/** What a runner offers for GPU sandboxes: the flag and the GPUs its last check reported. */
export type RunnerGpus = Pick<SandboxRunnerRef, "display_name" | "dedicated" | "gpus">;

/** Whether a runner's reported GPUs include one a record asking for `gpu` could take. */
export function hasMatchingGpu(runner: Pick<RunnerGpus, "gpus">, gpu: EnvironmentGpu): boolean {
  return (runner.gpus ?? []).some((g) => gpu === "any" || g.vendor === gpu);
}

/** Why a record asking for `gpu` cannot run on this runner, as the Runs on options say it:
 * "not dedicated" first (a shared host never gets a GPU sandbox, whatever it reports), then
 * "no GPU". Null when it can, and always for "none". */
export function gpuReason(
  runner: Pick<RunnerGpus, "dedicated" | "gpus">,
  gpu: EnvironmentGpu | null | undefined
): "not dedicated" | "no GPU" | null {
  if (!gpu || gpu === "none") return null;
  if (!runner.dedicated) return "not dedicated";
  return hasMatchingGpu(runner, gpu) ? null : "no GPU";
}

/** The GPU select's option text: "NVIDIA", or with its reason when the environment's runner
 * cannot serve it - "NVIDIA (Render box reports none)", "Any (Render box is not dedicated)".
 * Null `runner` (not known yet, the create form) shows every option as it is. */
export function gpuOptionText(
  kind: EnvironmentGpu,
  runner: RunnerGpus | null | undefined
): { text: string; disabled: boolean } {
  const label = gpuKindLabel(kind);
  if (kind === "none" || !runner) return { text: label, disabled: false };
  const reason = gpuReason(runner, kind);
  if (reason === null) return { text: label, disabled: false };
  const why =
    reason === "not dedicated"
      ? `${runner.display_name} is not dedicated`
      : `${runner.display_name} reports none`;
  return { text: `${label} (${why})`, disabled: true };
}

/** "Asks for a GPU (NVIDIA)", "Asks for a GPU", or null when the definition asks for none. */
export function needsGpuText(needs: Pick<DefinitionNeeds, "gpu">): string | null {
  const gpu = gpuKindOf(needs.gpu);
  if (gpu === "none") return null;
  return gpu === "any" ? "Asks for a GPU" : `Asks for a GPU (${gpuKindLabel(gpu)})`;
}

/** The GPU a definition asks for, to judge runners by; null when none. */
export function needsGpu(needs: Pick<DefinitionNeeds, "gpu">): EnvironmentGpu | null {
  const gpu = gpuKindOf(needs.gpu);
  return gpu === "none" ? null : gpu;
}
