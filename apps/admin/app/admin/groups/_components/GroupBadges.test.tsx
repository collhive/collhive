import type { AdminGroupListItem } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { GroupBadges } from "./GroupBadges";

function group(usage: AdminGroupListItem["usage"]): AdminGroupListItem {
  return {
    id: "g",
    name: "G",
    member_count: 0,
    persona_count: 0,
    profile_precedence: 1,
    debug_enabled: false,
    usage,
    members_are_admins: false,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
  };
}

describe("GroupBadges - Show usage", () => {
  it.each([
    [{ model: false, tokens: true, cost: false }, "Show usage: tokens"],
    [{ model: false, tokens: false, cost: true }, "Show usage: cost"],
    [{ model: true, tokens: false, cost: true }, "Show usage: model and cost"],
    [{ model: true, tokens: true, cost: true }, "Show usage: model, tokens and cost"],
  ])("lists the boxes that are on", (usage, label) => {
    render(<GroupBadges group={group(usage)} />);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it("shows no usage pill when no box is on", () => {
    render(<GroupBadges group={group({ model: false, tokens: false, cost: false })} />);
    expect(screen.getByText("No settings")).toBeInTheDocument();
  });
});

describe("GroupBadges - answer detail level", () => {
  it.each([
    ["plain", "Detail: Plain"],
    ["balanced", "Detail: Balanced"],
    ["technical", "Detail: Technical"],
  ] as const)("shows the %s level as a pill", (level, label) => {
    render(
      <GroupBadges
        group={{ ...group({ model: false, tokens: false, cost: false }), detail_level: level }}
      />
    );
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.queryByText("No settings")).not.toBeInTheDocument();
  });

  it("shows no pill when the level is not set", () => {
    render(<GroupBadges group={group({ model: false, tokens: false, cost: false })} />);
    expect(screen.queryByText(/^Detail:/)).not.toBeInTheDocument();
  });
});
