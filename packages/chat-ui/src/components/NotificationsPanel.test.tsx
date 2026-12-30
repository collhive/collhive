/**
 * Settings > Notifications: the real panel over a real client with only `fetch` and the browser's
 * push device faked. Every state: working (off, on), and the ones where it cannot work.
 */
import { createClient } from "@collhive/api-client";
import type { PushDevice, PushSupport } from "@collhive/chat-core";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import NotificationsPanel from "./NotificationsPanel";

const HASH = "c".repeat(64);
const SETTINGS = {
  endpoint_hash: HASH,
  notify_answers: true,
  notify_waiting: true,
  notify_automations: true,
  label: "Chrome on Android",
};

interface DeviceState {
  support: PushSupport;
  permission: NotificationPermission;
  subscribed: boolean;
  requestResult: NotificationPermission;
}

function setup(
  device: Partial<DeviceState> = {},
  server: { exists?: boolean; enabled?: boolean; failSubscribe?: boolean; failPatch?: boolean } = {}
) {
  const state: DeviceState = {
    support: "supported",
    permission: "default",
    subscribed: false,
    requestResult: "granted",
    ...device,
  };
  let settings = { ...SETTINGS };
  let exists = server.exists ?? false;
  const calls: string[] = [];
  const bodies: unknown[] = [];
  const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    const path = new URL(url).pathname;
    calls.push(`${method} ${path}`);
    if (init?.body) bodies.push(JSON.parse(String(init.body)));
    if (path === "/api/push/config") {
      return json({ enabled: server.enabled ?? true, public_key: "BPublicKey" });
    }
    if (method === "POST") {
      if (server.failSubscribe) return json({ detail: "Too many devices." }, 422);
      exists = true;
      return json(settings);
    }
    if (!exists) return json({ detail: "Not found" }, 404);
    if (method === "GET") return json(settings);
    if (method === "PATCH") {
      if (server.failPatch) return json({ detail: "Could not save. Try again." }, 500);
      settings = { ...settings, ...JSON.parse(String(init?.body)) };
      return json(settings);
    }
    exists = false;
    return new Response(null, { status: 204 });
  });
  const push: PushDevice = {
    support: () => state.support,
    permission: () => state.permission,
    requestPermission: vi.fn(async () => {
      state.permission = state.requestResult;
      return state.requestResult;
    }),
    deviceId: vi.fn(async () => (state.subscribed ? HASH : null)),
    subscribe: vi.fn(async () => {
      state.subscribed = true;
      return { endpoint: "https://push.example/x", p256dh: "p", auth: "a", label: "Chrome" };
    }),
    unsubscribe: vi.fn(async () => {
      state.subscribed = false;
    }),
  };
  const client = createClient({
    baseUrl: "http://localhost:8000",
    getToken: () => "tok",
    transport: { fetch: fetchMock as unknown as typeof fetch },
  });
  const onChanged = vi.fn();
  render(
    <NotificationsPanel client={client} push={push} onClose={vi.fn()} onChanged={onChanged} />
  );
  return { calls, bodies, push, onChanged };
}

describe("NotificationsPanel", () => {
  it("offers the switch off, with no boxes, on a device that has not turned it on", async () => {
    setup();
    const toggle = await screen.findByRole("switch", { name: "Notify me on this device" });
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(screen.queryByTestId("notifications-boxes")).toBeNull();
  });

  it("turns on: asks permission, subscribes with the install's key, registers the device", async () => {
    const { calls, bodies, push, onChanged } = setup();
    await userEvent.click(await screen.findByRole("switch", { name: "Notify me on this device" }));
    await waitFor(() =>
      expect(screen.getByRole("switch", { name: "Notify me on this device" })).toHaveAttribute(
        "aria-checked",
        "true"
      )
    );
    expect(push.requestPermission).toHaveBeenCalledOnce();
    expect(push.subscribe).toHaveBeenCalledWith("BPublicKey");
    expect(calls).toContain("POST /api/push/subscriptions");
    expect(bodies[0]).toEqual({
      endpoint: "https://push.example/x",
      p256dh: "p",
      auth: "a",
      label: "Chrome",
    });
    expect(onChanged).toHaveBeenCalledOnce();
    for (const name of ["Answers ready", "Waiting for me", "Automations"]) {
      expect(screen.getByRole("checkbox", { name: new RegExp(name) })).toBeChecked();
    }
  });

  it("shows this device's saved settings when it already has them", async () => {
    setup({ permission: "granted", subscribed: true }, { exists: true });
    const toggle = await screen.findByRole("switch", { name: "Notify me on this device" });
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(await screen.findByText("This device: Chrome on Android")).toBeInTheDocument();
  });

  it("saves a box at once", async () => {
    const { bodies } = setup({ permission: "granted", subscribed: true }, { exists: true });
    await userEvent.click(await screen.findByRole("checkbox", { name: /Waiting for me/ }));
    await waitFor(() =>
      expect(screen.getByRole("checkbox", { name: /Waiting for me/ })).not.toBeChecked()
    );
    expect(bodies).toEqual([{ notify_waiting: false }]);
    expect(screen.getByRole("checkbox", { name: /Answers ready/ })).toBeChecked();
  });

  it("says so when a box could not be saved, and keeps the old value", async () => {
    setup({ permission: "granted", subscribed: true }, { exists: true, failPatch: true });
    await userEvent.click(await screen.findByRole("checkbox", { name: /Automations/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not save");
    expect(screen.getByRole("checkbox", { name: /Automations/ })).toBeChecked();
  });

  it("turns off: the server forgets the device and the browser drops its subscription", async () => {
    const { calls, push, onChanged } = setup(
      { permission: "granted", subscribed: true },
      { exists: true }
    );
    await userEvent.click(await screen.findByRole("switch", { name: "Notify me on this device" }));
    await waitFor(() =>
      expect(screen.getByRole("switch", { name: "Notify me on this device" })).toHaveAttribute(
        "aria-checked",
        "false"
      )
    );
    expect(calls).toContain(`DELETE /api/push/subscriptions/${HASH}`);
    expect(push.unsubscribe).toHaveBeenCalledOnce();
    expect(onChanged).toHaveBeenCalledOnce();
    expect(screen.queryByTestId("notifications-boxes")).toBeNull();
  });

  it("explains a permission that was blocked, with no switch", async () => {
    setup({ permission: "denied" });
    expect(await screen.findByTestId("notifications-blocked")).toHaveTextContent("blocked");
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it("turns nothing on when the browser prompt is dismissed, and says so", async () => {
    const { calls } = setup({ requestResult: "default" });
    await userEvent.click(await screen.findByRole("switch", { name: "Notify me on this device" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("weren't allowed");
    expect(calls).not.toContain("POST /api/push/subscriptions");
    expect(screen.getByRole("switch")).toHaveAttribute("aria-checked", "false");
  });

  it("explains a prompt answered Block", async () => {
    setup({ requestResult: "denied" });
    await userEvent.click(await screen.findByRole("switch", { name: "Notify me on this device" }));
    expect(await screen.findByTestId("notifications-blocked")).toBeInTheDocument();
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it("explains a browser with no Web Push, with no switch", async () => {
    const { calls } = setup({ support: "unsupported" });
    expect(await screen.findByTestId("notifications-unsupported")).toBeInTheDocument();
    expect(screen.queryByRole("switch")).toBeNull();
    expect(calls).toEqual([]);
  });

  it("tells an iPhone user to add the app to the Home Screen first, with no switch", async () => {
    setup({ support: "needs_install" });
    expect(await screen.findByTestId("notifications-needs-install")).toHaveTextContent(
      "Home Screen"
    );
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it("says when the workspace turned notifications off since the menu was drawn", async () => {
    const { calls } = setup({}, { enabled: false });
    await userEvent.click(await screen.findByRole("switch", { name: "Notify me on this device" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("workspace has turned");
    expect(calls).not.toContain("POST /api/push/subscriptions");
  });

  it("shows the server's refusal when registering fails", async () => {
    setup({}, { failSubscribe: true });
    await userEvent.click(await screen.findByRole("switch", { name: "Notify me on this device" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Too many devices.");
    expect(screen.getByRole("switch")).toHaveAttribute("aria-checked", "false");
  });
});
