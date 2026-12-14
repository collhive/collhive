import { type ChatPillVariant, chatPillStyle } from "../chatControlStyles";

/** An automation's status as a `.pill`: ACTIVE green,
 * DISABLED muted, ERROR red, a paused-for-reconsent one the attention colour. */
export default function AutomationStatusBadge({ status }: { status: string }) {
  const label = status.toUpperCase().replace(/_/g, " ");
  let variant: ChatPillVariant = "success";
  if (status === "disabled") variant = "muted";
  else if (status === "error") variant = "error";
  else if (status === "paused_reconsent") variant = "warn";

  return <span style={chatPillStyle(variant)}>{label}</span>;
}
