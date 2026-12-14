/**
 * The Admin Assistant's answer is drawn as Markdown by the
 * real AdminMessageBubble over chat-ui's MessageBubble; the admin's own message,
 * the confirm card, the chips and the error text stay plain.
 */
import { act, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { AdminTurn } from "../_lib/adminTurn";
import { AdminMessageBubble } from "./AdminMessageBubble";

function turn(overrides: Partial<AdminTurn> = {}): AdminTurn {
  return {
    id: "t1",
    userText: "show me **the blocks**",
    responseText: "",
    status: "done",
    traceEvents: [],
    ...overrides,
  };
}

const REPORT = [
  "## Blocks",
  "",
  "| name | state |",
  "|---|---|",
  "| a | on |",
  "",
  "- first",
  "- second",
  "",
  "```sh",
  "make dev",
  "```",
  "",
  "See [the docs](https://example.com/docs).",
].join("\n");

function answer() {
  return screen.getByTestId("assistant-bubble");
}

describe("AdminMessageBubble — Markdown answers", () => {
  it("draws a heading, a table, a list, a code block and a guarded link", () => {
    render(<AdminMessageBubble turn={turn({ responseText: REPORT })} detailedView={false} />);
    const el = answer();
    expect(el.querySelector("h3")?.textContent).toBe("Blocks");
    expect(el.querySelectorAll("table th")).toHaveLength(2);
    expect(el.querySelectorAll("ul > li")).toHaveLength(2);
    expect(el.querySelector("pre")?.textContent).toContain("make dev");
    const a = el.querySelector("a");
    expect(a?.getAttribute("href")).toBe("https://example.com/docs");
    expect(a?.getAttribute("target")).toBe("_blank");
    expect(a?.getAttribute("rel")).toContain("noopener");
    expect(el.textContent).not.toContain("|---|");
  });

  it("renders a javascript: link and an image as text, never as a link or image", () => {
    render(
      <AdminMessageBubble
        turn={turn({
          responseText: "[bad](javascript:alert(1)) and ![pic](https://example.com/x.png)",
        })}
        detailedView={false}
      />
    );
    const el = answer();
    expect(el.querySelector("a")).toBeNull();
    expect(el.querySelector("img")).toBeNull();
    expect(el.textContent).toContain("bad");
  });

  it("keeps raw HTML as text", () => {
    render(
      <AdminMessageBubble
        turn={turn({ responseText: "<script>alert(1)</script> hi" })}
        detailedView={false}
      />
    );
    expect(answer().querySelector("script")).toBeNull();
    expect(answer().textContent).toContain("<script>");
  });

  it("formats the answer when the component is handed a pending turn whose text grows", async () => {
    const { rerender } = render(
      <AdminMessageBubble
        turn={turn({ status: "pending", responseText: "## Bl" })}
        detailedView={false}
      />
    );
    await act(async () => {
      rerender(
        <AdminMessageBubble
          turn={turn({ status: "pending", responseText: REPORT })}
          detailedView={false}
        />
      );
    });
    await waitFor(() => {
      expect(answer().querySelectorAll("th")).toHaveLength(2);
    });
  });

  it("keeps the admin's own message plain", () => {
    render(<AdminMessageBubble turn={turn({ responseText: "ok" })} detailedView={false} />);
    expect(screen.getByText("show me **the blocks**")).toBeTruthy();
    expect(document.querySelector("strong")).toBeNull();
  });

  it("keeps the confirm card and the error text plain", () => {
    render(
      <AdminMessageBubble
        turn={turn({
          status: "error",
          errorDetail: "**boom** [x](https://example.com)",
          pendingConfirm: {
            requestId: "r1",
            tool: "create_block",
            arguments: { description: "# not a heading **nor bold**" },
          },
        })}
        detailedView={false}
      />
    );
    expect(screen.getByText("**boom** [x](https://example.com)")).toBeTruthy();
    expect(screen.getByText("# not a heading **nor bold**")).toBeTruthy();
    expect(document.querySelector("h1, h2, h3, strong, a")).toBeNull();
  });
});
