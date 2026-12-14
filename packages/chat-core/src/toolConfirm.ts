import type { ToolConfirmPayload } from "@collhive/types";
import { moreArgumentsText, toolCallArgsOneLine } from "./toolCallArgs";

/**
 * The card a tool that asks before running puts in the thread. One
 * copy for web, desktop and mobile. The turn is PAUSED; Approve runs
 * the call, Decline tells the model it was not run, and no answer within 24 hours
 * counts as Decline. Every string on the card the server sends (tool, server,
 * argument names and values) is PLAIN TEXT: a client renders it as text, never as
 * markup or links.
 */
export const TOOL_CONFIRM_HEADING = "Approve this action?";
export const TOOL_CONFIRM_SUBTEXT = "Nothing has run yet. The assistant wants to run this tool.";
export const TOOL_CONFIRM_HINT = "No answer within 24 hours counts as Decline.";
export const TOOL_CONFIRM_APPROVE_LABEL = "Approve";
/** The broader choice, shown only when the server offers it. */
export const TOOL_CONFIRM_DONT_ASK_AGAIN_LABEL = "Approve and don't ask again";
export const TOOL_CONFIRM_DONT_ASK_AGAIN_HINT =
  "You can undo this in Settings → Tools I'm not asked about.";
export const TOOL_CONFIRM_DECLINE_LABEL = "Decline";
export const TOOL_CONFIRM_SENDING_LABEL = "Sending…";
/** Said (politely, to a screen reader) when the card appears. */
export const TOOL_CONFIRM_ANNOUNCEMENT = "The assistant is asking you to approve an action.";

/** "{n} more argument(s) not shown" for the arguments the card leaves out. */
export function toolConfirmMoreText(n: number): string {
  return moreArgumentsText(n);
}

/** An argument value as the card shows it: a shortened one ends with "…". */
export function toolConfirmValue(value: string, truncated: boolean): string {
  return truncated ? `${value}…` : value;
}

/**
 * The Detailed view line for a `tool_confirm` trace row: the outcome, then the redacted `arguments` the card showed, as `key=value` pairs.
 */
export function describeToolConfirm(
  payload: Partial<ToolConfirmPayload> | null | undefined
): string {
  const args = toolCallArgsOneLine(payload?.arguments);
  const outcome = describeToolConfirmOutcome(payload);
  return args ? `${outcome} · ${args}` : outcome;
}

function describeToolConfirmOutcome(
  payload: Partial<ToolConfirmPayload> | null | undefined
): string {
  const tool = payload?.tool ?? "a tool";
  switch (payload?.outcome) {
    case "approved":
      return `Tool approved: ${tool}`;
    case "approved_dont_ask_again":
      return `Tool approved, won't ask again: ${tool}`;
    case "declined":
      return `Tool declined: ${tool}`;
    case "expired":
      return `Tool request expired: ${tool}`;
    case "stopped":
      return `Tool request stopped: ${tool}`;
    case "not_preapproved":
      return `Tool not approved for this automation step: ${tool}`;
    default:
      return `Tool asked before running: ${tool}`;
  }
}
