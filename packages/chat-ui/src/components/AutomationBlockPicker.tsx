import type { AutomationBlockOut, AutomationPersonalSkillOption } from "@collhive/types";
import { X } from "lucide-react";
import { Fragment, useState } from "react";
import {
  BOARD_COLUMNS,
  type BoardColumnId,
  isPickerBlockWriteBlocked,
  isPickerBlockWriteNeedsApproval,
  personalSkillAsBlock,
} from "../automationBoardLogic";
import AutomationBlockPickerRow from "./AutomationBlockPickerRow";

/** The picker's group for the owner's personal skills on this automation's persona. */
export const YOUR_SKILLS_GROUP_LABEL = "YOUR SKILLS · DO";

interface Props {
  /**
   * The column whose "+" opened the picker: the picker offers only
   * that column's blocks, and its heading names the type.
   */
  column: BoardColumnId;
  /** Every pickable block, grouped by its own stage column (WHEN/CHECK/DO/SEND). */
  blocksByColumn: Record<BoardColumnId, AutomationBlockOut[]>;
  onPick: (block: AutomationBlockOut) => void;
  onClose: () => void;
  /**
   * True while a save is in flight —
   * freezes EVERY row (not just the write-blocked ones), so a pick can't
   * slip in after `save()` has already captured its request body from the
   * draft. Defaults to false so an existing caller/test that doesn't care
   * about the save lifecycle doesn't have to thread it through.
   */
  frozen?: boolean;
  /**
   * The owner's personal skills on the automation's persona — a
   * "Your skills" group (🔒 only you) after the actions. Picking one adds a
   * personal-skill step (the generic block + the skill id).
   */
  personalSkills?: AutomationPersonalSkillOption[];
  onPickPersonalSkill?: (skill: AutomationPersonalSkillOption) => void;
}

/**
 * The picker's four stage-group headings (matching the design):
 * the dual "<GROUP> · <COLUMN>" labels, not the Board
 * column's own plain label — same `BOARD_COLUMNS` order/treatment, just a
 * different string per column for this one surface.
 */
const PICKER_GROUP_LABEL: Record<BoardColumnId, string> = {
  when: "TRIGGERS · WHEN",
  check: "LOGIC · CHECK",
  do: "ACTIONS · DO",
  send: "DELIVERY · SEND",
};

/**
 * What each column's blocks are called in the picker's heading and empty state
 * - the noun on the column's own "+" button.
 */
const PICKER_TYPE_NOUN: Record<BoardColumnId, string> = {
  when: "trigger",
  check: "check",
  do: "step",
  send: "delivery",
};

/**
 * The simplified block picker (scope-cut: picking INSERTS a draft step
 * directly, no editor sheet opens). Docked on the right of
 * the composer's content row, same 392px-panel shape the handoff's `2a-2e`
 * sheets all share.
 *
 * Scoped to the armed column: each "+" offers only its own
 * type's blocks, and the heading names the type. Every block kind maps to
 * exactly one column (`deriveBoardColumn`), so every kind is reachable from
 * its own "+". Which column the new step actually lands in is still derived
 * from the PICKED block's own `kind`.
 */
export default function AutomationBlockPicker({
  column,
  blocksByColumn,
  onPick,
  onClose,
  frozen = false,
  personalSkills = [],
  onPickPersonalSkill,
}: Props) {
  const [search, setSearch] = useState("");

  const noun = PICKER_TYPE_NOUN[column];
  const scopedPersonalSkills = column === "do" ? personalSkills : [];
  const totalCount = (blocksByColumn[column]?.length ?? 0) + scopedPersonalSkills.length;

  const query = search.trim().toLowerCase();
  function matches(block: AutomationBlockOut): boolean {
    if (!query) return true;
    return (
      block.display_name.toLowerCase().includes(query) ||
      (block.description ?? "").toLowerCase().includes(query)
    );
  }

  const yourSkills = scopedPersonalSkills.filter((o) => matches(personalSkillAsBlock(o)));

  return (
    <div
      data-automation-block-picker="true"
      style={{
        width: 392,
        maxWidth: "100%",
        flexShrink: 0,
        display: "flex",
        flexDirection: "column",
        border: "1px solid var(--color-composer-hairline)",
        borderRadius: 0,
        background: "var(--color-composer-surface)",
        overflow: "hidden",
      }}
    >
      <div
        style={{
          height: 44,
          flexShrink: 0,
          padding: "0 14px",
          background: "var(--color-composer-chrome)",
          borderBottom: "1px solid var(--color-composer-hairline)",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
        }}
      >
        <span
          style={{
            fontFamily: "var(--font-composer-mono)",
            fontSize: 9,
            fontWeight: 500,
            letterSpacing: "0.15em",
            color: "var(--color-composer-text-dim)",
          }}
        >
          ADD A {noun.toUpperCase()}
        </span>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close block picker"
          style={{
            background: "none",
            border: "none",
            padding: 0,
            // 13px, text-faint —
            // was 14px/text-dim-2; the mock's eyebrow heading ("ADD A <TYPE>", #938a7e)
            // is a separate, not-yet-defined token and intentionally skipped.
            fontSize: 13,
            color: "var(--color-composer-text-faint)",
            cursor: "pointer",
            lineHeight: 1,
          }}
        >
          <X size={14} aria-hidden="true" />
        </button>
      </div>

      <div
        style={{
          flex: 1,
          overflowY: "auto",
          padding: 14,
          display: "flex",
          flexDirection: "column",
          gap: 15,
        }}
      >
        <input
          type="text"
          aria-label="Search blocks"
          placeholder={`Search ${totalCount} block${totalCount === 1 ? "" : "s"}…`}
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          style={{
            padding: "9px 11px",
            border: "1px solid var(--color-composer-border)",
            borderRadius: 0,
            background: "var(--color-composer-field)",
            fontFamily: "var(--font-composer-sans)",
            fontSize: 12.5,
            color: "var(--color-composer-text)",
          }}
        />

        {BOARD_COLUMNS.filter(({ id }) => id === column).map(({ id }) => {
          const blocks = (blocksByColumn[id] ?? []).filter(matches);
          const groupLabelStyle = {
            fontFamily: "var(--font-composer-mono)",
            fontSize: 9,
            fontWeight: 600,
            letterSpacing: "0.14em",
            color: "var(--color-composer-text-faint)",
          } as const;
          return (
            <Fragment key={id}>
              {blocks.length === 0 && yourSkills.length === 0 && (
                <span
                  style={{
                    fontFamily: "var(--font-composer-sans)",
                    fontSize: 12,
                    color: "var(--color-composer-text-dim)",
                  }}
                >
                  {query ? `No ${noun} blocks match.` : `No ${noun} blocks available.`}
                </span>
              )}
              {blocks.length > 0 && (
                <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                  <span style={groupLabelStyle}>{PICKER_GROUP_LABEL[id]}</span>
                  {blocks.map((block) => (
                    <AutomationBlockPickerRow
                      key={block.id}
                      block={block}
                      writeBlocked={isPickerBlockWriteBlocked(block)}
                      writeNeedsApproval={isPickerBlockWriteNeedsApproval(block)}
                      frozen={frozen}
                      onPick={() => onPick(block)}
                    />
                  ))}
                </div>
              )}
              {id === "do" && yourSkills.length > 0 && (
                <div
                  data-testid="picker-your-skills"
                  style={{ display: "flex", flexDirection: "column", gap: 6 }}
                >
                  <span style={groupLabelStyle}>{YOUR_SKILLS_GROUP_LABEL}</span>
                  {yourSkills.map((option) => (
                    <AutomationBlockPickerRow
                      key={option.skill_id}
                      block={personalSkillAsBlock(option)}
                      writeBlocked={false}
                      frozen={frozen}
                      personal
                      onPick={() => onPickPersonalSkill?.(option)}
                    />
                  ))}
                </div>
              )}
            </Fragment>
          );
        })}

        <span
          style={{
            fontFamily: "var(--font-composer-mono)",
            fontSize: 10,
            lineHeight: 1.5,
            color: "var(--color-composer-text-ghost)",
          }}
        >
          Picking a block adds it to the graph, wired in — its settings can be configured in a later
          step.
        </span>
      </div>
    </div>
  );
}
