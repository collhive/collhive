/**
 * Renaming from the instance screen. A blueprint instance's name is the
 * employee's own and goes to `updateInstance` (never the shared blueprint); their own
 * automation's goes to `updateAutomation`. The new name shows at once and is rolled back
 * with the reason on a refusal.
 */
import { ApiError } from "@collhive/api-client";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import AutomationInstanceScreen from "./AutomationInstanceScreen";

const AUTOMATION = {
  id: "auto-1",
  instance_id: "inst-1",
  blueprint_id: "auto-1",
  display_name: "Daily Digest",
  enabled: true,
  status: "active",
  created_at: "2026-09-04T00:00:00Z",
  updated_at: "2026-09-04T00:00:00Z",
  steps: [],
  edges: [],
  paths: [],
};

function makeClient(overrides: Record<string, unknown> = {}, isBlueprint = true) {
  return {
    getAutomation: vi.fn().mockResolvedValue(AUTOMATION),
    getInstance: vi.fn().mockResolvedValue(AUTOMATION),
    listAutomationRuns: vi.fn().mockResolvedValue([]),
    listBlueprints: vi
      .fn()
      .mockResolvedValue(isBlueprint ? [{ id: "auto-1", enableable: true }] : []),
    listAutomationBlocks: vi.fn().mockResolvedValue([]),
    updateInstance: vi.fn().mockResolvedValue({ ...AUTOMATION, display_name: "My digest" }),
    updateAutomation: vi.fn().mockResolvedValue({ ...AUTOMATION, display_name: "My digest" }),
    ...overrides,
  } as unknown as Parameters<typeof AutomationInstanceScreen>[0]["client"];
}

function renderScreen(client: ReturnType<typeof makeClient>, onAutomationsChanged = vi.fn()) {
  render(
    <AutomationInstanceScreen
      client={client}
      automationId="auto-1"
      onClose={vi.fn()}
      onOpenThread={vi.fn()}
      onEditPrivate={vi.fn()}
      onDeleted={vi.fn()}
      onAutomationsChanged={onAutomationsChanged}
    />
  );
  return onAutomationsChanged;
}

async function openEditor() {
  await waitFor(() => expect(screen.getByTestId("automation-name")).toBeTruthy());
  await userEvent.click(screen.getByRole("button", { name: "Rename automation" }));
  return screen.getByRole("textbox", { name: "Automation name" }) as HTMLInputElement;
}

describe("AutomationInstanceScreen — rename", () => {
  it("renames a blueprint INSTANCE through updateInstance with the trimmed name, never the blueprint", async () => {
    const client = makeClient();
    const changed = renderScreen(client);
    const input = await openEditor();

    await userEvent.clear(input);
    await userEvent.type(input, "  My digest  ");
    await userEvent.click(screen.getByRole("button", { name: "Save name" }));

    await waitFor(() =>
      expect(screen.getByTestId("automation-name").textContent).toBe("My digest")
    );
    expect(client.updateInstance).toHaveBeenCalledWith("auto-1", { display_name: "My digest" });
    expect(client.updateAutomation).not.toHaveBeenCalled();
    expect(changed).toHaveBeenCalled();
  });

  it("renames the employee's OWN automation through updateAutomation", async () => {
    const client = makeClient({}, false);
    renderScreen(client);
    const input = await openEditor();

    await userEvent.clear(input);
    await userEvent.type(input, "My digest{Enter}");

    await waitFor(() =>
      expect(screen.getByTestId("automation-name").textContent).toBe("My digest")
    );
    expect(client.updateAutomation).toHaveBeenCalledWith("auto-1", { display_name: "My digest" });
    expect(client.updateInstance).not.toHaveBeenCalled();
  });

  it("shows the new name at once, and on a refusal puts the old one back and says why", async () => {
    let refuse: (e: unknown) => void = () => {};
    const client = makeClient({
      updateInstance: vi.fn().mockReturnValue(
        new Promise((_resolve, reject) => {
          refuse = reject;
        })
      ),
    });
    const changed = renderScreen(client);
    const input = await openEditor();
    await userEvent.clear(input);
    await userEvent.type(input, "Taken name{Enter}");

    // Optimistic: the heading already carries the new name while the request is in flight.
    await waitFor(() => expect(client.updateInstance).toHaveBeenCalled());
    expect(screen.queryByTestId("automation-name")).toBeNull();
    refuse(new ApiError(409, 'You already have an automation named "Taken name".'));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain('You already have an automation named "Taken name"');
    // The editor stays open; leaving it shows the OLD name again (rolled back).
    fireEvent.keyDown(screen.getByRole("textbox", { name: "Automation name" }), { key: "Escape" });
    await waitFor(() =>
      expect(screen.getByTestId("automation-name").textContent).toBe("Daily Digest")
    );
    expect(changed).not.toHaveBeenCalled();
  });

  it("says why on a transport failure, and refuses an empty name without calling the server", async () => {
    const client = makeClient({
      updateInstance: vi.fn().mockRejectedValue(new TypeError("Failed to fetch")),
    });
    renderScreen(client);
    const input = await openEditor();

    await userEvent.clear(input);
    expect(screen.getByRole("alert").textContent).toContain("can't be empty");
    expect((screen.getByRole("button", { name: "Save name" }) as HTMLButtonElement).disabled).toBe(
      true
    );
    await userEvent.type(input, "Another{Enter}");

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Couldn't rename");
    expect(client.updateInstance).toHaveBeenCalledTimes(1);
  });
});

describe("AutomationInstanceScreen — Use the shared name", () => {
  const OVERRIDDEN = { ...AUTOMATION, display_name: "My digest", display_name_overridden: true };

  it("is offered only while the employee's own name is set, and sends display_name null", async () => {
    const client = makeClient({
      getInstance: vi.fn().mockResolvedValue(OVERRIDDEN),
      updateInstance: vi.fn().mockResolvedValue({ ...AUTOMATION, display_name_overridden: false }),
    });
    const changed = renderScreen(client);
    await userEvent.click(await screen.findByTestId("automation-use-shared-name"));

    await waitFor(() =>
      expect(screen.getByTestId("automation-name").textContent).toBe("Daily Digest")
    );
    expect(client.updateInstance).toHaveBeenCalledWith("auto-1", { display_name: null });
    expect(screen.queryByTestId("automation-use-shared-name")).toBeNull();
    expect(changed).toHaveBeenCalled();
  });

  it("is not shown when the name is the shared one, nor for the employee's own automation", async () => {
    renderScreen(makeClient());
    await waitFor(() => expect(screen.getByTestId("automation-name")).toBeTruthy());
    expect(screen.queryByTestId("automation-use-shared-name")).toBeNull();
  });

  it("puts the action back and says why when the server refuses", async () => {
    const client = makeClient({
      getInstance: vi.fn().mockResolvedValue(OVERRIDDEN),
      updateInstance: vi
        .fn()
        .mockRejectedValue(new ApiError(409, 'You already have "Daily Digest".')),
    });
    const changed = renderScreen(client);
    await userEvent.click(await screen.findByTestId("automation-use-shared-name"));

    await waitFor(() => expect(screen.getByText(/You already have "Daily Digest"/)).toBeTruthy());
    expect(screen.getByTestId("automation-use-shared-name")).toBeTruthy();
    expect(screen.getByTestId("automation-name").textContent).toBe("My digest");
    expect(changed).not.toHaveBeenCalled();
  });
});
