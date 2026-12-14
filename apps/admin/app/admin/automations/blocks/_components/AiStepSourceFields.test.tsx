/**
 * Sociable tests for AiStepSourceFields — the Source toggle + library-skill
 * picker + free-prompt/context-envelope body (as in
 * the original design). No external seams to mock
 * here — `skills` is passed in directly by the caller (BlockForm fetches
 * the catalog; this component is pure).
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { AiStepSourceFields } from "./AiStepSourceFields";

const SKILLS = [
  {
    id: "skill-brief",
    name: "prep_account_brief",
    display_name: "Prep account brief",
    description: null,
    expects: "a date range",
    models: [],
    subagent_model_updated_at: null,
    instructions: "",
    tools: [
      { id: "t1", mcp_server_id: "s1", mcp_tool: "accounts.list", mutating: false },
      { id: "t2", mcp_server_id: "s1", mcp_tool: "invoices.status", mutating: false },
    ],
    created_at: "2026-07-01T00:00:00Z",
    // biome-ignore lint/suspicious/noExplicitAny: test stub, not the real generated type
  } as any,
  {
    id: "skill-invoice",
    name: "chase_invoice",
    display_name: "Chase an invoice",
    description: null,
    expects: "an invoice ref or a file",
    models: [],
    subagent_model_updated_at: null,
    instructions: "",
    tools: [
      { id: "t3", mcp_server_id: "s1", mcp_tool: "invoices.status", mutating: false },
      { id: "t4", mcp_server_id: "s2", mcp_tool: "mail.send", mutating: true },
    ],
    created_at: "2026-07-01T00:00:00Z",
    // biome-ignore lint/suspicious/noExplicitAny: test stub, not the real generated type
  } as any,
];

function renderFields(overrides: Partial<Parameters<typeof AiStepSourceFields>[0]> = {}) {
  const props = {
    source: "library_skill" as const,
    onSourceChange: vi.fn(),
    sourceSkillId: "",
    onSourceSkillIdChange: vi.fn(),
    promptTemplate: "",
    onPromptTemplateChange: vi.fn(),
    skills: SKILLS,
    ...overrides,
  };
  render(<AiStepSourceFields {...props} />);
  return props;
}

describe("AiStepSourceFields — toggle", () => {
  it("calls onSourceChange('free_prompt') when Free prompt is clicked", async () => {
    const props = renderFields();
    await userEvent.click(screen.getByText("Free prompt"));
    expect(props.onSourceChange).toHaveBeenCalledWith("free_prompt");
  });

  it("calls onSourceChange('library_skill') when Library skill is clicked", async () => {
    const props = renderFields({ source: "free_prompt" });
    await userEvent.click(screen.getByText("Library skill"));
    expect(props.onSourceChange).toHaveBeenCalledWith("library_skill");
  });
});

describe("AiStepSourceFields — library skill picker", () => {
  it("lists every skill with its tool tags and expects hint", () => {
    renderFields();
    expect(screen.getByText("Prep account brief")).toBeTruthy();
    expect(screen.getByText(/accounts\.list · invoices\.status/)).toBeTruthy();
    expect(screen.getByText(/expects · a date range/)).toBeTruthy();
    expect(screen.getByText("Chase an invoice")).toBeTruthy();
    expect(screen.getByText(/expects · an invoice ref or a file/)).toBeTruthy();
  });

  it("says 'no tools' for a tool-less skill", () => {
    renderFields({
      skills: [
        {
          ...SKILLS[0],
          id: "skill-talk",
          display_name: "Weekly note",
          expects: null,
          tools: [],
        },
      ],
    });
    expect(screen.getByText("Weekly note")).toBeTruthy();
    expect(screen.getByText(/^no tools — expects/)).toBeTruthy();
  });

  it("filters by skill display name", async () => {
    renderFields();
    await userEvent.type(screen.getByPlaceholderText(/Search by skill or tool/i), "Chase");
    expect(screen.queryByText("Prep account brief")).toBeNull();
    expect(screen.getByText("Chase an invoice")).toBeTruthy();
  });

  it("filters by a declared tool name, not just the skill's display name", async () => {
    renderFields();
    await userEvent.type(screen.getByPlaceholderText(/Search by skill or tool/i), "mail.send");
    expect(screen.queryByText("Prep account brief")).toBeNull();
    expect(screen.getByText("Chase an invoice")).toBeTruthy();
  });

  it("shows a no-match message when the query matches nothing", async () => {
    renderFields();
    await userEvent.type(screen.getByPlaceholderText(/Search by skill or tool/i), "nonexistent");
    expect(screen.getByText(/No skill matches/i)).toBeTruthy();
  });

  it("calls onSourceSkillIdChange when a skill row is clicked", async () => {
    const props = renderFields();
    await userEvent.click(screen.getByText("Prep account brief"));
    expect(props.onSourceSkillIdChange).toHaveBeenCalledWith("skill-brief");
  });

  it("marks the currently-selected skill with a checkmark", () => {
    renderFields({ sourceSkillId: "skill-brief" });
    const row = document.querySelector(
      '[data-agent-id="source-skill-option-skill-brief"]'
    ) as HTMLElement;
    expect(row.querySelector("svg")).toBeTruthy();
    const otherRow = document.querySelector(
      '[data-agent-id="source-skill-option-skill-invoice"]'
    ) as HTMLElement;
    expect(otherRow.querySelector("svg")).toBeNull();
  });
});

describe("AiStepSourceFields — free prompt", () => {
  it("renders the prompt textarea bound to promptTemplate", () => {
    renderFields({ source: "free_prompt", promptTemplate: "Summarise the accounts." });
    expect(screen.getByLabelText(/^Prompt$/i)).toHaveValue("Summarise the accounts.");
  });

  it("calls onPromptTemplateChange when the prompt is edited", async () => {
    const props = renderFields({ source: "free_prompt" });
    await userEvent.type(screen.getByLabelText(/^Prompt$/i), "x");
    expect(props.onPromptTemplateChange).toHaveBeenCalled();
  });

  it("renders the context-envelope explainer and no tools", () => {
    renderFields({ source: "free_prompt" });
    expect(screen.getByText("context envelope")).toBeTruthy();
    expect(screen.getByText(/no tools/i)).toBeTruthy();
  });

  it("does not render the skill picker in free-prompt mode", () => {
    renderFields({ source: "free_prompt" });
    expect(screen.queryByPlaceholderText(/Search by skill or tool/i)).toBeNull();
  });
});
