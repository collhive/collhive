/**
 * The block picker is scoped to the column whose "+" opened it.
 *
 * Pure rendering over fixture blocks, nothing mocked. The reachability test is
 * run over the real block kinds (the backend's `AutomationBlockKind`, as
 * exported in `packages/types/schema/openapi.json`) and the real
 * `BOARD_COLUMNS` buttons: a kind no "+" button can reach could never be added.
 */

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import type { AutomationBlockOut, AutomationPersonalSkillOption } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import {
  BOARD_COLUMNS,
  type BoardColumnId,
  deriveBoardColumn,
  groupBlocksByColumn,
} from "../automationBoardLogic";
import AutomationBlockPicker from "./AutomationBlockPicker";

function block(kind: string, name: string): AutomationBlockOut {
  return {
    id: `block-${name}`,
    kind,
    subtype: "x",
    display_name: name,
    description: null,
    parameter_schema: {},
    max_autonomy: null,
  } as AutomationBlockOut;
}

const BLOCKS = [
  block("trigger", "Scheduled"),
  block("condition", "Is it overdue"),
  block("for_each", "Each invoice"),
  block("action", "Summarise"),
  block("delivery", "Chat delivery"),
];

function renderPicker(column: BoardColumnId, blocks = BLOCKS) {
  return render(
    <AutomationBlockPicker
      column={column}
      blocksByColumn={groupBlocksByColumn(blocks)}
      onPick={() => {}}
      onClose={() => {}}
    />
  );
}

const EXPECTED: Record<BoardColumnId, { heading: string; names: string[] }> = {
  when: { heading: "ADD A TRIGGER", names: ["Scheduled"] },
  check: { heading: "ADD A CHECK", names: ["Is it overdue", "Each invoice"] },
  do: { heading: "ADD A STEP", names: ["Summarise"] },
  send: { heading: "ADD A DELIVERY", names: ["Chat delivery"] },
};

describe("AutomationBlockPicker scoped to a column", () => {
  for (const column of Object.keys(EXPECTED) as BoardColumnId[]) {
    it(`the ${column} picker names its type and offers only that type's blocks`, () => {
      renderPicker(column);
      const { heading, names } = EXPECTED[column];
      expect(screen.getByText(heading)).toBeTruthy();
      expect(screen.queryByText("ADD A BLOCK")).toBeNull();
      for (const name of BLOCKS.map((b) => b.display_name)) {
        if (names.includes(name)) expect(screen.getByText(name)).toBeTruthy();
        else expect(screen.queryByText(name)).toBeNull();
      }
    });
  }

  it("says so when the type has no blocks", () => {
    renderPicker("when", [block("action", "Summarise")]);
    expect(screen.getByText("ADD A TRIGGER")).toBeTruthy();
    expect(screen.getByText("No trigger blocks available.")).toBeTruthy();
    expect(screen.queryByText("Summarise")).toBeNull();
  });

  it("a search that matches nothing in the type says so", async () => {
    renderPicker("check");
    await userEvent.setup().type(screen.getByLabelText("Search blocks"), "zzz-no-such-block");
    expect(screen.getByText("No check blocks match.")).toBeTruthy();
  });

  it("personal skills are not offered, counted or searched outside the DO picker", () => {
    const skill = {
      skill_id: "skill-1",
      display_name: "My own skill",
      description: null,
      block_id: "block-personal",
      parameter_schema: {},
    } as unknown as AutomationPersonalSkillOption;
    const { unmount } = render(
      <AutomationBlockPicker
        column="when"
        blocksByColumn={groupBlocksByColumn([block("action", "Summarise")])}
        personalSkills={[skill]}
        onPick={() => {}}
        onClose={() => {}}
      />
    );
    expect(screen.queryByText("My own skill")).toBeNull();
    expect(screen.queryByTestId("picker-your-skills")).toBeNull();
    expect(screen.getByText("No trigger blocks available.")).toBeTruthy();
    expect(screen.getByPlaceholderText("Search 0 blocks…")).toBeTruthy();
    unmount();

    render(
      <AutomationBlockPicker
        column="do"
        blocksByColumn={groupBlocksByColumn([block("action", "Summarise")])}
        personalSkills={[skill]}
        onPick={() => {}}
        onClose={() => {}}
      />
    );
    expect(screen.getByText("My own skill")).toBeTruthy();
    expect(screen.getByPlaceholderText("Search 2 blocks…")).toBeTruthy();
  });

  it("search counts and matches only within the scoped type", () => {
    renderPicker("check");
    expect(screen.getByPlaceholderText("Search 2 blocks…")).toBeTruthy();
  });
});

describe("every block type stays reachable", () => {
  const schema = JSON.parse(
    readFileSync(resolve(__dirname, "../../../types/schema/openapi.json"), "utf8")
  );
  const kinds: string[] = schema.components.schemas.AutomationBlockKind.enum;

  it("reads a non-empty catalogue of block kinds", () => {
    expect(kinds.length).toBeGreaterThanOrEqual(5);
  });

  it("each kind in the catalogue appears in the picker opened by at least one + button", () => {
    for (const kind of kinds) {
      const reachableFrom = BOARD_COLUMNS.filter(({ id }) => {
        const { unmount } = renderPicker(id, [block(kind, `only-${kind}`)]);
        const shown = screen.queryByText(`only-${kind}`) !== null;
        unmount();
        return shown;
      });
      expect(reachableFrom.length, `kind ${kind} has no + button`).toBeGreaterThanOrEqual(1);
      expect(deriveBoardColumn(kind)).not.toBeNull();
    }
  });
});

describe("a block whose skill writes", () => {
  const writing = (approval: "needs_approval" | null) =>
    ({
      ...block("action", "Update Ledger"),
      blocked_write_tools: [
        { server: "ledger", tool: "update", via: "skill", persona_name: null, approval },
      ],
    }) as AutomationBlockOut;

  it("with writes allowed it is selectable and says 'writes, needs approval'", async () => {
    const picked: string[] = [];
    render(
      <AutomationBlockPicker
        column="do"
        blocksByColumn={groupBlocksByColumn([writing("needs_approval")])}
        onPick={(b) => picked.push(b.display_name)}
        onClose={() => {}}
      />
    );
    const row = screen.getByRole("button", { name: /Update Ledger/ });
    expect(row).not.toBeDisabled();
    expect(screen.getByTestId("picker-row-writes-needs-approval").textContent).toBe(
      "writes, needs approval"
    );
    await userEvent.setup().click(row);
    expect(picked).toEqual(["Update Ledger"]);
  });

  it("with writes switched off it stays disabled, with accurate copy", () => {
    renderPicker("do", [writing(null)]);
    expect(screen.getByRole("button", { name: /Update Ledger/ })).toBeDisabled();
    expect(screen.getByText("writes, automations can't write in this workspace")).toBeTruthy();
    expect(screen.queryByText(/unavailable in automations/)).toBeNull();
  });
});
