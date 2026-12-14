interface Props {
  /**
   * Overrides the default 422-issue copy (the draft-
   * validation flags) —
   * e.g. the
   * draft-validation "not connected to a trigger" flag, which fires
   * client-side before any save attempt and is a distinct condition from a
   * failed save's field-addressable issues.
   */
  label?: string;
}

/**
 * The subtle per-card validation-issue marker ("422
 * pinning" — "a subtle error marker on the offending card via step_id").
 * Deliberately quiet — a small dot beside the card title, not a banner like
 * `AutomationBoardBlockedMarker` (that one names a specific, load-bearing
 * fact — a blocked write skill; this one just says "look at this card's
 * config panel for details," which the panel itself renders field-by-field
 * once selected).
 */
export default function AutomationBoardIssueMarker({
  label = "This step has a validation issue",
}: Props) {
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      style={{
        width: 6,
        height: 6,
        borderRadius: 0,
        background: "var(--color-composer-danger)",
        flexShrink: 0,
      }}
    />
  );
}
