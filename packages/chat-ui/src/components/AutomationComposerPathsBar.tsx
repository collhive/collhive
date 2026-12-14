import { resolvePathTone } from "../automationBoardLogic";

export interface ComposerPath {
  id: string;
  label: string;
  /**
   * Raw stored color (`AutomationPathOut.color`) — a DATA
   * value, not a design token; resolved to the handoff's exact tokens for
   * the two known palette colors via `resolvePathTone`, with a plain
   * data-driven fallback for anything else. Empty before a graph
   * exists.
   */
  color: string;
}

/**
 * The durable paths bar common to every composer screen. Always rendered — even with zero paths — so the shell
 * frame doesn't jump when paths start populating it.
 */
export default function AutomationComposerPathsBar({
  paths,
  countLabel,
}: {
  paths: ComposerPath[];
  countLabel: string;
}) {
  return (
    <div
      style={{
        padding: "9px 16px",
        background: "var(--color-composer-surface)",
        borderBottom: "1px solid var(--color-composer-hairline)",
        display: "flex",
        alignItems: "center",
        gap: 14,
        flexShrink: 0,
        fontFamily: "var(--font-composer-mono)",
      }}
    >
      <span
        style={{
          fontSize: 9,
          fontWeight: 500,
          letterSpacing: "0.14em",
          color: "var(--color-composer-text-faint)",
        }}
      >
        PATHS
      </span>

      {paths.map((path) => {
        const tone = resolvePathTone(path.color);
        return (
          <span
            key={path.id}
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: 6,
              padding: "3px 8px",
              borderRadius: 0,
              border: `1px solid ${tone.border}`,
              background: tone.pillBackground,
              color: tone.text,
            }}
          >
            <span
              style={{
                width: 7,
                height: 7,
                borderRadius: 0,
                background: tone.swatch,
              }}
            />
            <span style={{ fontSize: 10.5 }}>{path.label}</span>
          </span>
        );
      })}

      <div style={{ flex: 1 }} />

      <span style={{ fontSize: 10, color: "var(--color-composer-text-ghost)" }}>{countLabel}</span>
    </div>
  );
}
