/**
 * Sociable tests for ToolAskControl: the per-tool "Ask before
 * running" select shared by every server kind's tool list.
 *
 * Cluster: ToolAskControl → useClient (real) → fetch (seam). Seams mocked:
 * fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. The select offers Default / Ask / Don't ask and shows the stored mode.
 *   2. The status line: Default follows the workspace ("Default: asks" /
 *      "Default: doesn't ask"), Ask says "Always asks", Don't ask "Never asks".
 *   3. A change PUTs the tool's ask route, shows the new mode at once and
 *      disables the select while saving.
 *   4. A refusal reverts the select and shows the server's text inline.
 */
import type { ToolOut } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { ToolAskControl } from "./ToolAskControl";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/tools/mcp-servers",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function tool(over: Partial<ToolOut> = {}): ToolOut {
  return {
    name: "send_email",
    ask_mode: "default",
    asks: true,
    asks_reason: "workspace",
    destructive: false,
    mutating: true,
    used_by: [],
    attached_by: [],
    ...over,
  } as ToolOut;
}

function renderControl(t: ToolOut) {
  return render(
    <AuthProvider>
      <ToolAskControl serverId="srv-1" tool={t} />
    </AuthProvider>
  );
}

describe("ToolAskControl", () => {
  beforeEach(() => {
    fetchStub.mockReset();
    localStorage.setItem("collhive_admin_token", "t");
  });

  it("offers the three modes and shows the stored one", () => {
    renderControl(tool({ ask_mode: "ask", asks: true, asks_reason: "tool" }));
    const select = screen.getByLabelText("Ask before running") as HTMLSelectElement;
    expect(select.value).toBe("ask");
    expect(screen.getByRole("option", { name: "Default" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Ask" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Don't ask" })).toBeInTheDocument();
  });

  it.each([
    [{ ask_mode: "default", asks: true }, "Default: asks"],
    [{ ask_mode: "default", asks: false }, "Default: doesn't ask"],
    [{ ask_mode: "ask", asks: true, asks_reason: "tool" }, "Always asks"],
    [{ ask_mode: "dont_ask", asks: false, asks_reason: "tool" }, "Never asks"],
  ] as const)("status line for %j", (over, text) => {
    renderControl(tool(over as Partial<ToolOut>));
    expect(screen.getByText(text)).toBeInTheDocument();
  });

  it("PUTs the mode, shows it at once and is disabled while saving", async () => {
    let resolve!: (r: Response) => void;
    fetchStub.mockReturnValue(new Promise<Response>((r) => (resolve = r)));
    renderControl(tool());
    await userEvent.selectOptions(screen.getByLabelText("Ask before running"), "dont_ask");
    const select = screen.getByLabelText("Ask before running") as HTMLSelectElement;
    expect(select.value).toBe("dont_ask");
    expect(select).toBeDisabled();
    const [url, init] = fetchStub.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(
      "http://localhost:8000/api/admin/tools/mcp-servers/srv-1/tools/send_email/ask"
    );
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({ mode: "dont_ask" });
    resolve(
      jsonResponse({
        mcp_server_id: "srv-1",
        tool: "send_email",
        previous: "default",
        mode: "dont_ask",
      })
    );
    await waitFor(() => expect(select).not.toBeDisabled());
    expect(screen.getByText("Never asks")).toBeInTheDocument();
  });

  it("reverts and shows the refusal inline when the save fails", async () => {
    fetchStub.mockResolvedValue(jsonResponse({ detail: "Not a tool of this server" }, 404));
    renderControl(tool());
    await userEvent.selectOptions(screen.getByLabelText("Ask before running"), "ask");
    expect(await screen.findByRole("alert")).toHaveTextContent("Not a tool of this server");
    expect((screen.getByLabelText("Ask before running") as HTMLSelectElement).value).toBe(
      "default"
    );
    expect(screen.getByText("Default: asks")).toBeInTheDocument();
  });
});
