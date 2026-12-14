/**
 * Renaming an automation from the Automations screen: the list row's Rename,
 * the composer toolbar's pencil, and the starter flow's name handling. External seam
 * mocked: the CollHiveClient.
 */
import { ApiError } from "@collhive/api-client";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import AutomationsScreen from "./AutomationsScreen";

const ACTION_BLOCK = {
  id: "block-1",
  kind: "action",
  subtype: "ai_step",
  display_name: "Daily Digest",
  parameter_schema: {},
  max_autonomy: null,
};
const TRIGGER_BLOCK = {
  id: "trigger-1",
  kind: "trigger",
  subtype: "scheduled",
  display_name: "Scheduled",
  parameter_schema: {},
  max_autonomy: null,
};
const DELIVERY_BLOCK = {
  id: "delivery-1",
  kind: "delivery",
  subtype: "chat",
  display_name: "Chat Delivery",
  parameter_schema: {},
  max_autonomy: null,
};
const AUTOMATION = {
  id: "auto-1",
  display_name: "My Digest",
  enabled: true,
  status: "active",
  last_run_at: null,
  created_at: "2026-07-01T00:00:00Z",
  updated_at: "2026-07-01T00:00:00Z",
  steps: [
    {
      id: "step-trigger",
      block_id: "trigger-1",
      role: "trigger",
      position: 0,
      params: { cron: "0 8 * * *" },
      next_run_at: null,
    },
  ],
};

function makeClient(overrides: Record<string, unknown> = {}) {
  return {
    listAutomations: vi.fn().mockResolvedValue([AUTOMATION]),
    getAutomation: vi.fn().mockResolvedValue(AUTOMATION),
    listAutomationBlocks: vi.fn((kind?: string) =>
      Promise.resolve(
        kind === "trigger"
          ? [TRIGGER_BLOCK]
          : kind === "delivery"
            ? [DELIVERY_BLOCK]
            : [ACTION_BLOCK]
      )
    ),
    listPersonas: vi.fn().mockResolvedValue([{ id: "persona-1", name: "Persona One" }]),
    listAutomationPersonalSkills: vi.fn().mockResolvedValue([]),
    createAutomation: vi.fn().mockResolvedValue({ ...AUTOMATION, id: "auto-new" }),
    updateAutomation: vi.fn().mockResolvedValue({ ...AUTOMATION, display_name: "Renamed" }),
    ...overrides,
  } as unknown as Parameters<typeof AutomationsScreen>[0]["client"];
}

async function renameRow(name: string) {
  await userEvent.click(await screen.findByRole("button", { name: "Rename automation" }));
  const input = screen.getByRole("textbox", { name: "Automation name" });
  await userEvent.clear(input);
  await userEvent.type(input, name);
  return input;
}

describe("AutomationsScreen — rename from the list", () => {
  it("renames with the trimmed name, shows it, and tells the sidebar", async () => {
    const client = makeClient();
    const changed = vi.fn();
    render(<AutomationsScreen client={client} onClose={vi.fn()} onAutomationsChanged={changed} />);

    await renameRow("  Renamed  ");
    await userEvent.click(screen.getByRole("button", { name: "Save name" }));

    await waitFor(() => expect(screen.getByText("Renamed")).toBeTruthy());
    expect(client.updateAutomation).toHaveBeenCalledWith("auto-1", { display_name: "Renamed" });
    expect(screen.queryByText("My Digest")).toBeNull();
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("rolls the name back and says why when the server refuses a duplicate", async () => {
    let refuse: (e: unknown) => void = () => {};
    const client = makeClient({
      updateAutomation: vi.fn().mockReturnValue(
        new Promise((_resolve, reject) => {
          refuse = reject;
        })
      ),
    });
    const changed = vi.fn();
    render(<AutomationsScreen client={client} onClose={vi.fn()} onAutomationsChanged={changed} />);

    const input = await renameRow("Other digest");
    await userEvent.type(input, "{Enter}");
    // The editor holds the row while the request is in flight (read-only, busy).
    await waitFor(() => expect(client.updateAutomation).toHaveBeenCalled());
    expect(
      (screen.getByRole("textbox", { name: "Automation name" }) as HTMLInputElement).readOnly
    ).toBe(true);

    refuse(new ApiError(409, 'You already have an automation named "Other digest".'));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain('You already have an automation named "Other digest"');

    // Leaving the editor shows the ROLLED-BACK name: the optimistic one is gone.
    await userEvent.click(screen.getByRole("button", { name: "Cancel rename" }));
    expect(screen.getByText("My Digest")).toBeTruthy();
    expect(screen.queryByText("Other digest")).toBeNull();
    expect(changed).not.toHaveBeenCalled();
  });

  it("a transport failure also rolls back and keeps the editor open", async () => {
    const client = makeClient({
      updateAutomation: vi.fn().mockRejectedValue(new TypeError("Failed to fetch")),
    });
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    const input = await renameRow("Other digest");
    await userEvent.type(input, "{Enter}");

    expect((await screen.findByRole("alert")).textContent).toContain("Couldn't rename");
    expect(screen.getByRole("textbox", { name: "Automation name" })).toBeTruthy();
  });

  it("refuses a blank name before calling the server", async () => {
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: "Rename automation" }));
    await userEvent.clear(screen.getByRole("textbox", { name: "Automation name" }));

    expect(screen.getByRole("alert").textContent).toContain("can't be empty");
    expect((screen.getByRole("button", { name: "Save name" }) as HTMLButtonElement).disabled).toBe(
      true
    );
    expect(client.updateAutomation).not.toHaveBeenCalled();
  });
});

describe("AutomationsScreen — rename from the composer header", () => {
  it("renames through the toolbar pencil and the header shows the new name", async () => {
    const client = makeClient();
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: "Open automation" }));
    await waitFor(() => expect(screen.getByText("WHEN")).toBeTruthy());

    await userEvent.click(screen.getByRole("button", { name: "Rename automation" }));
    const input = screen.getByRole("textbox", { name: "Automation name" });
    await userEvent.clear(input);
    await userEvent.type(input, "Renamed{Enter}");

    await waitFor(() =>
      expect(client.updateAutomation).toHaveBeenCalledWith("auto-1", { display_name: "Renamed" })
    );
    await waitFor(() => expect(screen.getByText("Renamed")).toBeTruthy());
    expect(screen.queryByText("My Digest")).toBeNull();
  });
});

describe("AutomationsScreen — the starter flow's name", () => {
  async function createWith(client: ReturnType<typeof makeClient>, typed: string) {
    render(<AutomationsScreen client={client} onClose={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /New/ }));
    await userEvent.click(await screen.findByRole("button", { name: /Persona One/ }));
    if (typed) await userEvent.type(screen.getByLabelText("Name"), typed);
    await userEvent.click(screen.getByRole("button", { name: "Create" }));
  }

  it("asks the server to number the fallback name instead of refusing it", async () => {
    const client = makeClient({ listAutomations: vi.fn().mockResolvedValue([]) });
    await createWith(client, "");
    expect(client.createAutomation).toHaveBeenCalledWith(
      expect.objectContaining({ display_name: "Untitled automation", suffix_if_taken: true })
    );
  });

  it("sends a typed name as it is, so a taken one is refused and the reason shown", async () => {
    const client = makeClient({
      listAutomations: vi.fn().mockResolvedValue([]),
      createAutomation: vi
        .fn()
        .mockRejectedValue(new ApiError(409, 'You already have an automation named "Mine".')),
    });
    await createWith(client, "Mine");
    const sent = (client.createAutomation as ReturnType<typeof vi.fn>).mock.calls[0][0];
    expect(sent.display_name).toBe("Mine");
    expect("suffix_if_taken" in sent).toBe(false);
    expect(
      (await screen.findByText(/already have an automation named "Mine"/)).textContent
    ).not.toContain("API error");
  });
});
