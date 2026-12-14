import type { ReactNode } from "react";
import AutomationComposerPathsBar, { type ComposerPath } from "./AutomationComposerPathsBar";
import AutomationComposerToolbar, {
  type ComposerStatus,
  type ComposerView,
} from "./AutomationComposerToolbar";

interface Props {
  title: string;
  status: ComposerStatus;
  /** Threaded straight to the toolbar's `titleExtra` slot — see that prop. */
  titleExtra?: ReactNode;
  /** Threaded straight to the toolbar's rename pencil. */
  onRename?: (name: string) => Promise<void>;
  paths: ComposerPath[];
  countLabel: string;
  onBack?: () => void;
  backLabel?: string;
  /** Threaded straight to the toolbar's Save button. */
  dirty?: boolean;
  saving?: boolean;
  onSave?: () => void;
  saveBlockedReason?: string | null;
  /** Threaded straight to the toolbar's Validate button. */
  onValidate?: () => void;
  validating?: boolean;
  /** Threaded straight to the toolbar's Board/Canvas toggle + zoom cluster. */
  view?: ComposerView;
  onViewChange?: (view: ComposerView) => void;
  zoomPercent?: number;
  onZoomIn?: () => void;
  onZoomOut?: () => void;
  children: ReactNode;
}

/**
 * The durable shell frame common to every composer screen: toolbar → paths bar → content row. Built once here so
 * every later phase (Board, Canvas, block editor sheets) composes inside it
 * rather than re-deriving the chrome.
 *
 * The handoff draws this at a fixed 1290px design width / 620px content-row
 * height. Reproduced here as a responsive flex frame (fills the available
 * space) rather than pinned to those pixel dimensions — the tokens, spacing
 * ratios, and colors are pixel-faithful; the outer sizing is adapted to a
 * real, resizable app window.
 */
export default function AutomationComposerShell({
  title,
  status,
  titleExtra,
  onRename,
  paths,
  countLabel,
  onBack,
  backLabel,
  dirty,
  saving,
  onSave,
  saveBlockedReason,
  onValidate,
  validating,
  view,
  onViewChange,
  zoomPercent,
  onZoomIn,
  onZoomOut,
  children,
}: Props) {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        width: "100%",
        overflow: "hidden",
        background: "var(--color-composer-surface)",
      }}
    >
      <AutomationComposerToolbar
        title={title}
        status={status}
        titleExtra={titleExtra}
        onRename={onRename}
        onBack={onBack}
        backLabel={backLabel}
        dirty={dirty}
        saving={saving}
        onSave={onSave}
        saveBlockedReason={saveBlockedReason}
        onValidate={onValidate}
        validating={validating}
        view={view}
        onViewChange={onViewChange}
        zoomPercent={zoomPercent}
        onZoomIn={onZoomIn}
        onZoomOut={onZoomOut}
      />
      <AutomationComposerPathsBar paths={paths} countLabel={countLabel} />
      <div
        style={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          overflowY: "auto",
          padding: 20,
          gap: 15,
        }}
      >
        {children}
      </div>
    </div>
  );
}
