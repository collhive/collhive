/**
 * "Tools I'm not asked about": the real panel over a real client
 * with only `fetch` faked (list / revoke one / revoke all).
 */
import { createClient } from "@collhive/api-client";
import type { ToolAskGrantOut } from "@collhive/types";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import ToolAskGrantsPanel from "./ToolAskGrantsPanel";

const grant = (id: string, tool: string, active = true): ToolAskGrantOut => ({
  id,
  mcp_server_id: `srv-${id}`,
  server_name: "Files",
  mcp_tool: tool,
  created_at: "2026-11-23T10:00:00Z",
  active,
});

function setup(
  initial: ToolAskGrantOut[],
  opts: { failDelete?: boolean; failList?: boolean } = {}
) {
  let grants = [...initial];
  const calls: string[] = [];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    calls.push(`${method} ${new URL(url).pathname}`);
    if (method === "GET" && opts.failList) return new Response("{}", { status: 500 });
    if (method === "DELETE" && opts.failDelete) {
      grants = []; // already revoked elsewhere: the next list is empty
      return new Response(JSON.stringify({ detail: "Not found" }), {
        status: 404,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (method === "DELETE") {
      const id = new URL(url).pathname.split("/").pop();
      grants = id === "tool-ask-grants" ? [] : grants.filter((g) => g.id !== id);
      return new Response(null, { status: 204 });
    }
    return new Response(JSON.stringify(grants), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  });
  const client = createClient({
    baseUrl: "http://localhost:8000",
    getToken: () => "tok",
    transport: { fetch: fetchMock as unknown as typeof fetch },
  });
  render(<ToolAskGrantsPanel client={client} onClose={vi.fn()} />);
  return { calls };
}

describe("ToolAskGrantsPanel", () => {
  it("shows the empty state", async () => {
    setup([]);
    expect(await screen.findByTestId("tool-ask-grants-empty")).toHaveTextContent(
      "You haven't chosen"
    );
    expect(screen.queryByRole("button", { name: "Revoke all" })).toBeNull();
  });

  it("lists each tool with its server and revokes one", async () => {
    const { calls } = setup([grant("g1", "write_file"), grant("g2", "delete_file")]);
    const rows = await screen.findAllByTestId("tool-ask-grant");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("write_file");
    expect(rows[0]).toHaveTextContent("on Files");
    await userEvent.click(screen.getByRole("button", { name: "Revoke write_file on Files" }));
    await waitFor(() => expect(screen.getAllByTestId("tool-ask-grant")).toHaveLength(1));
    expect(calls).toContain("DELETE /api/me/tool-ask-grants/g1");
    expect(screen.queryByText("write_file")).toBeNull();
  });

  it("Revoke all asks first, then clears the list", async () => {
    const { calls } = setup([grant("g1", "write_file"), grant("g2", "delete_file")]);
    await screen.findAllByTestId("tool-ask-grant");
    await userEvent.click(screen.getByRole("button", { name: "Revoke all" }));
    expect(calls.filter((c) => c.startsWith("DELETE"))).toHaveLength(0);
    expect(screen.getByText(/You'll be asked about these tools again/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(calls.filter((c) => c.startsWith("DELETE"))).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", { name: "Revoke all" }));
    const dialog = screen.getByRole("dialog");
    await userEvent.click(within(dialog).getAllByRole("button", { name: "Revoke all" })[0]);
    expect(await screen.findByTestId("tool-ask-grants-empty")).toBeInTheDocument();
    expect(calls).toContain("DELETE /api/me/tool-ask-grants");
  });

  it("shows an inactive grant muted, with the note", async () => {
    setup([grant("g1", "write_file", false), grant("g2", "read_file", true)]);
    const rows = await screen.findAllByTestId("tool-ask-grant");
    expect(rows[0]).toHaveAttribute("data-active", "false");
    expect(rows[0]).toHaveTextContent("Your workspace currently asks for this tool anyway.");
    expect(rows[1]).toHaveAttribute("data-active", "true");
    expect(rows[1]).not.toHaveTextContent("currently asks");
  });

  it("a failed Revoke shows the error and re-reads the list", async () => {
    const { calls } = setup([grant("g1", "write_file")], { failDelete: true });
    await screen.findAllByTestId("tool-ask-grant");
    await userEvent.click(screen.getByRole("button", { name: "Revoke write_file on Files" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Not found");
    await waitFor(() => expect(screen.getByTestId("tool-ask-grants-empty")).toBeInTheDocument());
    expect(calls.filter((c) => c === "GET /api/me/tool-ask-grants")).toHaveLength(2);
  });

  it("a failed first load says so", async () => {
    setup([], { failList: true });
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your tools.");
  });
});
