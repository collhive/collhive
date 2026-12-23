import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import RequestContextBlock from "./RequestContextBlock";

const PAYLOAD = {
  agent_purpose: "tool_loop",
  actor: "subagent",
  model_name: "claude-x-1",
  model_display_name: "Claude X",
  role: "primary",
  call_index: 1,
  final_answer: true,
  system_prompt: "You are the finance persona.",
  tools: [
    {
      name: "lookup",
      description: "Look a city up.",
      parameters_json_schema: { type: "object", properties: { city: { type: "string" } } },
    },
  ],
  output_tools: [],
  history: [{ kind: "user", content: "earlier question" }],
  message: "what is in Oslo?",
  after_message: [
    { kind: "tool_call", tool_name: "lookup", args: { city: "Oslo" } },
    { kind: "tool_return", tool_name: "lookup", content: "found" },
  ],
  sizes: { characters: 100, estimated_tokens: 25, context_window: null, room_tokens: null },
};

describe("RequestContextBlock", () => {
  beforeEach(() => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } });
  });

  it("is collapsed by default, with its tools and their schemas collapsed too", () => {
    render(<RequestContextBlock payload={PAYLOAD} />);
    const block = screen.getByTestId("request-context");
    expect(block).not.toHaveAttribute("open");
    expect(screen.getByTestId("request-tools")).not.toHaveAttribute("open");
    expect(screen.getByTestId("request-tool-schema")).not.toHaveAttribute("open");
    expect(block).toHaveTextContent("Context sent · Persona run · Claude X · call 1");
  });

  it("shows the sections, labelling tool calls and results apart from the employee's text", () => {
    render(<RequestContextBlock payload={PAYLOAD} isFinalAnswer />);
    const block = screen.getByTestId("request-context");
    for (const heading of [
      "Model",
      "System prompt",
      "Tools (1)",
      "History",
      "This message",
      "Sizes",
    ]) {
      expect(within(block).getByText(heading)).toBeInTheDocument();
    }
    expect(block).toHaveTextContent("You are the finance persona.");
    expect(block).toHaveTextContent("Look a city up.");
    expect(screen.getByTestId("request-tool-schema")).toHaveTextContent('"city"');
    expect(screen.getByTestId("request-entry-tool_call")).toHaveTextContent("Model called lookup");
    expect(screen.getByTestId("request-entry-tool_return")).toHaveTextContent("Result of lookup");
    expect(screen.getByTestId("request-final-answer")).toBeInTheDocument();
    expect(block).toHaveTextContent("wrote the answer");
  });

  it("does not mark a call that did not write the answer", () => {
    render(<RequestContextBlock payload={PAYLOAD} />);
    expect(screen.queryByTestId("request-final-answer")).not.toBeInTheDocument();
  });

  it("shows a missing system prompt as such", () => {
    render(
      <RequestContextBlock
        payload={{ ...PAYLOAD, system_prompt: null, system_prompt_missing: "none" }}
      />
    );
    expect(screen.getByTestId("request-system-prompt-missing")).toHaveTextContent(
      "No system prompt was sent."
    );
  });

  it("copies the readable text, not the raw JSON", async () => {
    render(<RequestContextBlock payload={PAYLOAD} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy context" }));
    const copied = vi.mocked(navigator.clipboard.writeText).mock.calls[0][0];
    expect(copied).toContain("## System prompt\nYou are the finance persona.");
    expect(copied).toContain("- lookup: Look a city up.");
    expect(copied).toContain("[Model called lookup]");
    expect(copied).not.toContain('"agent_purpose"');
  });

  it("renders nothing for a value that is not a payload", () => {
    const { container } = render(<RequestContextBlock payload={null} />);
    expect(container).toBeEmptyDOMElement();
  });
});
