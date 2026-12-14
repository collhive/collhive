/**
 * Showing a turn's usage: the model names, tokens and the
 * estimated cost, as the server sent them (`UsageOut`). The server decides WHO may
 * see what (three boxes: Model, Tokens, Cost); this only formats. The currency is always `$`. Shared by the chat clients and the admin
 * portal so a figure reads the same everywhere.
 */
import type { UsageOut } from "@collhive/types";

/** A cost in dollars: three decimals under $1 ("$0.012"), two from $1 ("$12.35").
 * A real cost too small for three decimals reads "< $0.001", never "$0.000". */
export function formatCostUsd(value: string | number): string {
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(n)) return "$0.000";
  if (n >= 1) return `$${n.toFixed(2)}`;
  const three = n.toFixed(3);
  if (three === "1.000") return "$1.00";
  if (n > 0 && three === "0.000") return "< $0.001";
  return `$${three}`;
}

/** A token count: exact under 1000, then "2.4k" / "38k" / "1.0M" / "10M".
 * Rounds first and picks the unit after, so 999,500 reads "1.0M", never "1000k". */
export function formatTokenCount(n: number): string {
  if (n < 1000) return String(n);
  const k = Math.round(n / 100) / 10;
  if (k < 10) return `${k}k`;
  const wholeK = Math.round(n / 1000);
  if (wholeK < 1000) return `${wholeK}k`;
  const m = Math.round(n / 100_000) / 10;
  return m < 10 ? `${m.toFixed(1)}M` : `${Math.round(n / 1_000_000)}M`;
}

/** The distinct model names the answer's calls used, in call order (routing, the persona's
 * run, a backup, the guard ...), as the server sent them: empty unless the viewer has the
 * Model box (a backend from sends none either). */
export function usageModels(usage: UsageOut): string[] {
  return usage.models ?? [];
}

/** The token and cost figures of a usage, each only when the server sent it: "38k tokens ·
 * ≈ $0.002". `cost` is a dollar string; `costPartial` is present (true or false) exactly when
 * the viewer has the Cost box, which is how an absent cost differs from an unknown one (an
 * unknown cost reads "≈ ?"). Shared by the answer's line and the conversation's Usage panel. */
export function usageFigures(f: {
  tokens?: number | null;
  tokensPartial?: boolean | null;
  cost?: string | null;
  costPartial?: boolean | null;
}): string {
  const parts: string[] = [];
  if (f.tokens != null) {
    parts.push(`${formatTokenCount(f.tokens)}${f.tokensPartial ? "+" : ""} tokens`);
  }
  if (f.cost != null || f.costPartial != null) {
    const partial = f.costPartial && f.cost != null ? " (partial)" : "";
    parts.push(f.cost == null ? "≈ ?" : `≈ ${formatCostUsd(f.cost)}${partial}`);
  }
  return parts.join(" · ");
}

/** The small line under an answer: "opus 4 + deepseek 4.1 flash · 38k tokens ·
 * ≈ $0.002", in the order Model, Tokens, Cost. Each part is there only when the server sent it
 * (a part whose box is off is absent). Empty string when there is nothing to show. */
export function usageLine(usage: UsageOut): string {
  const models = usageModels(usage);
  const figures = usageFigures({
    tokens: usage.total_tokens,
    tokensPartial: usage.tokens_partial,
    cost: usage.cost_usd,
    costPartial: usage.cost_partial,
  });
  return [models.join(" + "), figures].filter(Boolean).join(" · ");
}

/** The input / output token split of the line ("38k in / 637 out"): the native tooltip on
 * web and desktop, part of the accessibility label on mobile. Undefined without the Tokens
 * box - the split describes tokens only. */
export function usageSplit(usage: UsageOut): string | undefined {
  if (usage.input_tokens == null || usage.output_tokens == null) return undefined;
  return `${formatTokenCount(usage.input_tokens)} in / ${formatTokenCount(usage.output_tokens)} out`;
}
