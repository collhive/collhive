import { ArrowLeft, Pencil } from "lucide-react";
import { useState } from "react";
import { CANVAS_ZOOM_MAX, CANVAS_ZOOM_MIN } from "../automationCanvasLayout";
import AutomationNameEditor from "./AutomationNameEditor";

export type ComposerStatus = "active" | "editing" | "published" | "draft";
export type ComposerView = "board" | "canvas";

interface Props {
  /** Automation display name shown as the screen title. */
  title: string;
  status: ComposerStatus;
  /**
   * Extra chrome rendered right after the status pill, before the flex
   * spacer — e.g. the admin blueprint composer's attached-persona chip.
   * Omitted by every caller that
   * doesn't need one (undefined renders nothing, so this is additive and
   * does not affect the employee composer's existing chrome).
   */
  titleExtra?: React.ReactNode;
  /**
   * Rename the automation: shows a pencil beside the title that swaps
   * it for the inline name editor. Rejects when the server refuses. Omit to hide
   * (the admin blueprint composer renames from its library instead).
   */
  onRename?: (name: string) => Promise<void>;
  /**
   * Back affordance (not in the design handoff, which draws the shell as a
   * single fixed screen with no history stack — added here because the shell nests
   * one level one level under the Automations index/list view and needs a
   * way back up). Omit to hide.
   */
  onBack?: () => void;
  backLabel?: string;
  /**
   * Save is live: enabled only while the draft is dirty.
   * Disabled while a save is in flight (`saving`) OR while a validate is
   * (`validating`) — without the latter, Save
   * stayed clickable mid-validate and a race could land a stale Validate
   * result over a just-completed Save (`useAutomationDraft.validate`'s own
   * staleness guard is the second, independent half of that fix).
   */
  dirty?: boolean;
  saving?: boolean;
  onSave?: () => void;
  /** Why Save is blocked right now regardless of `dirty` (e.g. an invalid schedule); shown as the button's title. */
  saveBlockedReason?: string | null;
  /**
   * Validate is live: runs the current draft through the
   * read-only validate endpoint without saving. Unlike Save, it needs no
   * `dirty` gate (a clean/unedited draft is still meaningful to validate).
   * Disabled while a save is in flight (`saving`) or while a validate
   * itself is (`validating`) — and, defensively, when no handler is wired
   * at all (mirrors Save/onSave's own implicit gate via `disabled`).
   */
  onValidate?: () => void;
  validating?: boolean;
  /**
   * Board/Canvas view toggle (live now; it was inert
   * before the Canvas existed). Defaults to "board"/a no-op so an existing caller/test
   * that doesn't care about Canvas doesn't have to thread it through.
   */
  view?: ComposerView;
  onViewChange?: (view: ComposerView) => void;
  /**
   * The zoom cluster — "Canvas view only" per the
   * handoff. Rendered only when `view === "canvas"` AND
   * a `zoomPercent` is actually supplied (so an existing caller/test that
   * only passes `view="canvas"` without wiring zoom doesn't get a dead
   * cluster with no percentage to show).
   */
  zoomPercent?: number;
  onZoomIn?: () => void;
  onZoomOut?: () => void;
}

const STATUS_COPY: Record<
  ComposerStatus,
  { label: string; dotColor: string; textColor: string; border: string; background: string }
> = {
  active: {
    label: "ACTIVE",
    dotColor: "var(--color-composer-ok)",
    textColor: "var(--color-composer-ok)",
    border: "var(--color-composer-ok-border)",
    background: "var(--color-composer-ok-wash-10)",
  },
  editing: {
    label: "EDITING",
    dotColor: "var(--color-composer-accent)",
    textColor: "var(--color-composer-accent-text)",
    border: "var(--color-composer-accent-border)",
    background: "var(--color-composer-accent-wash-10)",
  },
  // The admin blueprint composer's own vocabulary
  // (Decision: "Blueprint status pill = published"). A blueprint has no
  // enabled/status of its own to drive "active"/"editing" — reuses the
  // exact same tone tokens (ok=green for the "live" state, accent=gold for
  // the "not yet" state) so the two composers read as one visual system.
  published: {
    label: "PUBLISHED",
    dotColor: "var(--color-composer-ok)",
    textColor: "var(--color-composer-ok)",
    border: "var(--color-composer-ok-border)",
    background: "var(--color-composer-ok-wash-10)",
  },
  draft: {
    label: "DRAFT",
    dotColor: "var(--color-composer-accent)",
    textColor: "var(--color-composer-accent-text)",
    border: "var(--color-composer-accent-border)",
    background: "var(--color-composer-accent-wash-10)",
  },
};

const segmentBaseStyle: React.CSSProperties = {
  padding: "5px 12px",
  borderRadius: 0,
  border: "none",
  background: "none",
  fontFamily: "var(--font-composer-mono)",
};

/**
 * The durable toolbar common to every composer screen. Board/Canvas toggle is LIVE. Save is LIVE: enabled only while the draft
 * is dirty, disabled while a save OR a validate is in flight. Validate is
 * LIVE: runs the draft through the read-only validate
 * endpoint, disabled while a save OR a validate is in flight. The freeze is
 * deliberately SYMMETRIC (Save's own `validating` gate
 * was once missing, letting a Save land while a stale Validate was still in
 * flight): neither button can run while the other's request is outstanding.
 */
export default function AutomationComposerToolbar({
  title,
  status,
  titleExtra,
  onRename,
  onBack,
  backLabel,
  dirty = false,
  saving = false,
  onSave,
  saveBlockedReason = null,
  onValidate,
  validating = false,
  view = "board",
  onViewChange = () => {},
  zoomPercent,
  onZoomIn,
  onZoomOut,
}: Props) {
  const statusCopy = STATUS_COPY[status];
  const [renaming, setRenaming] = useState(false);

  return (
    <div
      data-testid="automation-composer-toolbar"
      style={{
        // Two groups: the left one (back, title, status) shrinks first and truncates the
        // title (the persona label gives way before the name does); the right cluster stays whole and only drops to its own row when even the
        // shrunken left group cannot sit beside it, so Validate and Save stay reachable.
        minHeight: 48,
        flexShrink: 0,
        background: "var(--color-composer-chrome)",
        borderBottom: "1px solid var(--color-composer-hairline)",
        padding: "6px 16px",
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: "6px 12px",
        fontFamily: "var(--font-composer-sans)",
      }}
    >
      <div
        style={{
          flex: "1 1 8rem",
          minWidth: 0,
          display: "flex",
          alignItems: "center",
          gap: 12,
        }}
      >
        {onBack && (
          <button
            type="button"
            onClick={onBack}
            style={{
              background: "none",
              border: "none",
              padding: 0,
              fontFamily: "var(--font-composer-mono)",
              fontSize: 11,
              color: "var(--color-composer-text-dim-2)",
              cursor: "pointer",
              flexShrink: 2,
              minWidth: 0,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            <ArrowLeft
              size={12}
              aria-hidden="true"
              style={{ verticalAlign: "-2px", marginRight: 4 }}
            />
            {backLabel ?? "Automations"}
          </button>
        )}

        {renaming && onRename ? (
          <div style={{ width: 280, flexShrink: 1, minWidth: 0 }}>
            <AutomationNameEditor
              initialName={title}
              onSave={async (name) => {
                await onRename(name);
                setRenaming(false);
              }}
              onCancel={() => setRenaming(false)}
            />
          </div>
        ) : (
          <>
            <span
              style={{
                fontSize: 14,
                lineHeight: 1,
                fontWeight: 500,
                color: "var(--color-composer-text)",
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
                minWidth: 0,
              }}
            >
              {title}
            </span>
            {onRename && (
              <button
                type="button"
                aria-label="Rename automation"
                onClick={() => setRenaming(true)}
                style={{
                  background: "none",
                  border: "none",
                  padding: 2,
                  cursor: "pointer",
                  display: "flex",
                  color: "var(--color-composer-text-dim-2)",
                  flexShrink: 0,
                }}
              >
                <Pencil size={12} strokeWidth={1.8} aria-hidden="true" />
              </button>
            )}
          </>
        )}

        <span
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 5,
            padding: "3px 8px",
            borderRadius: 0,
            border: `1px solid ${statusCopy.border}`,
            background: statusCopy.background,
            flexShrink: 0,
          }}
        >
          <span
            style={{
              width: 5,
              height: 5,
              borderRadius: 0,
              background: statusCopy.dotColor,
            }}
          />
          <span
            style={{
              fontFamily: "var(--font-composer-mono)",
              fontSize: 9.5,
              letterSpacing: "0.1em",
              color: statusCopy.textColor,
            }}
          >
            {statusCopy.label}
          </span>
        </span>

        {titleExtra && (
          <div
            style={{
              minWidth: 0,
              flexShrink: 6,
              overflow: "hidden",
              whiteSpace: "nowrap",
              textOverflow: "ellipsis",
            }}
          >
            {titleExtra}
          </div>
        )}
      </div>

      <div
        style={{
          marginLeft: "auto",
          maxWidth: "100%",
          display: "flex",
          flexWrap: "wrap",
          justifyContent: "flex-end",
          alignItems: "center",
          gap: "6px 12px",
        }}
      >
        {/* View toggle — Board/Canvas (live). Tagged so the
          Board/Canvas click-away deselect effects can exclude it — the flip must
          PRESERVE selection, and both effects treat
          any un-excluded mousedown (this button included) as "outside the
          graph, deselect". */}
        <div
          data-automation-composer-view-toggle="true"
          style={{
            padding: 2,
            border: "1px solid var(--color-composer-border)",
            borderRadius: 0,
            background: "var(--color-composer-field)",
            display: "flex",
          }}
        >
          <button
            type="button"
            aria-pressed={view === "board"}
            onClick={() => onViewChange("board")}
            style={{
              ...segmentBaseStyle,
              background: view === "board" ? "var(--color-composer-segment-on)" : "none",
              fontSize: 11,
              fontWeight: view === "board" ? 600 : 500,
              color:
                view === "board"
                  ? "var(--color-composer-text)"
                  : "var(--color-composer-text-dim-2)",
              cursor: "pointer",
            }}
          >
            Board
          </button>
          <button
            type="button"
            aria-pressed={view === "canvas"}
            onClick={() => onViewChange("canvas")}
            style={{
              ...segmentBaseStyle,
              background: view === "canvas" ? "var(--color-composer-segment-on)" : "none",
              fontSize: 11,
              fontWeight: view === "canvas" ? 600 : 500,
              color:
                view === "canvas"
                  ? "var(--color-composer-text)"
                  : "var(--color-composer-text-dim-2)",
              cursor: "pointer",
            }}
          >
            Canvas
          </button>
        </div>

        {/* Zoom cluster — "Canvas view only".
          Session component state, clamped `CANVAS_ZOOM_MIN`-
          `CANVAS_ZOOM_MAX`; the − / + buttons disable at the clamp bounds
          rather than relying on the caller's own clamping. */}
        {view === "canvas" && zoomPercent !== undefined && (
          <div
            data-automation-canvas-zoom-cluster="true"
            style={{
              border: "1px solid var(--color-composer-border)",
              borderRadius: 0,
              display: "flex",
              alignItems: "stretch",
            }}
          >
            {/* Mock typography: the − / + cells
              are `500 12px sans` in `text-dim`; the readout is `400 10px
              mono` in `text-faint` — noticeably dimmer than the earlier
              inherited `11px mono text-secondary` on all three cells. */}
            <button
              type="button"
              aria-label="Zoom out"
              onClick={onZoomOut}
              disabled={zoomPercent <= CANVAS_ZOOM_MIN}
              style={{
                padding: "5px 9px",
                border: "none",
                borderRight: "1px solid var(--color-composer-border)",
                background: "none",
                fontFamily: "var(--font-composer-sans)",
                fontSize: 12,
                fontWeight: 500,
                color: "var(--color-composer-text-dim)",
                cursor: zoomPercent <= CANVAS_ZOOM_MIN ? "not-allowed" : "pointer",
                opacity: zoomPercent <= CANVAS_ZOOM_MIN ? 0.4 : 1,
              }}
            >
              −
            </button>
            <span
              style={{
                padding: "5px 9px",
                minWidth: 34,
                textAlign: "center",
                fontFamily: "var(--font-composer-mono)",
                fontSize: 10,
                fontWeight: 400,
                color: "var(--color-composer-text-faint)",
              }}
            >
              {zoomPercent}%
            </span>
            <button
              type="button"
              aria-label="Zoom in"
              onClick={onZoomIn}
              disabled={zoomPercent >= CANVAS_ZOOM_MAX}
              style={{
                padding: "5px 9px",
                border: "none",
                borderLeft: "1px solid var(--color-composer-border)",
                background: "none",
                fontFamily: "var(--font-composer-sans)",
                fontSize: 12,
                fontWeight: 500,
                color: "var(--color-composer-text-dim)",
                cursor: zoomPercent >= CANVAS_ZOOM_MAX ? "not-allowed" : "pointer",
                opacity: zoomPercent >= CANVAS_ZOOM_MAX ? 0.4 : 1,
              }}
            >
              +
            </button>
          </div>
        )}

        <button
          type="button"
          data-automation-composer-validate="true"
          disabled={!onValidate || saving || validating}
          onClick={onValidate}
          title={validating ? "Validating…" : undefined}
          style={{
            padding: "6px 11px",
            border: "1px solid var(--color-composer-border)",
            borderRadius: 0,
            background: "none",
            fontFamily: "var(--font-composer-sans)",
            fontSize: 11,
            fontWeight: 500,
            color: "var(--color-composer-text-secondary)",
            opacity: !onValidate || saving || validating ? 0.5 : 1,
            cursor: !onValidate || saving || validating ? "not-allowed" : "pointer",
          }}
        >
          {validating ? "Validating…" : "Validate"}
        </button>

        <button
          type="button"
          data-automation-composer-save="true"
          disabled={!dirty || saving || validating || !!saveBlockedReason}
          onClick={onSave}
          title={
            validating
              ? "Validating…"
              : saveBlockedReason
                ? saveBlockedReason
                : dirty
                  ? undefined
                  : "Nothing to save yet — edit this automation first"
          }
          style={{
            padding: "6px 13px",
            border: "none",
            borderRadius: 0,
            background: "var(--color-composer-accent)",
            fontFamily: "var(--font-composer-sans)",
            fontSize: 11,
            fontWeight: 600,
            color: "var(--color-composer-accent-ink)",
            opacity: !dirty || saving || validating || saveBlockedReason ? 0.5 : 1,
            cursor: !dirty || saving || validating || saveBlockedReason ? "not-allowed" : "pointer",
          }}
        >
          {saving ? "Saving…" : "Save"}
        </button>
      </div>
    </div>
  );
}
