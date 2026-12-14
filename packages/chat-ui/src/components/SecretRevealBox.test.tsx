/**
 * The reveal box under an answer, real SecretRevealBox + SecretRevealItem
 * against hand-built props; only `fetch`-shaped seams (onReveal / onDismiss) and the clipboard
 * are faked. The frame -> `Turn.secrets` and the Reveal / Dismiss round trips are
 * chat-core's (useChatEngine.secrets.test.tsx).
 */
import type { TurnSecret } from "@collhive/chat-core";
import {
  SECRET_DISMISS_CONFIRM_TEXT,
  SECRET_FOOTNOTE,
  SECRET_UNAVAILABLE_TEXT,
} from "@collhive/chat-core";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import SecretRevealBox from "./SecretRevealBox";

const SECRET: TurnSecret = {
  id: "s1",
  label: "Webhook secret for Daily digest",
  url: "https://collhive.example/api/webhooks/abc",
  authMode: "hmac",
  signatureHeader: "X-CollHive-Signature",
};
const VALUE = "whsec_TOP-SECRET-VALUE-123";

function setup(
  over: {
    secrets?: TurnSecret[];
    unavailable?: boolean;
    onReveal?: (id: string) => Promise<string>;
    onDismiss?: (id: string) => Promise<void>;
  } = {}
) {
  const onReveal = over.onReveal ?? vi.fn().mockResolvedValue(VALUE);
  const onDismiss = over.onDismiss ?? vi.fn().mockResolvedValue(undefined);
  const view = render(
    <SecretRevealBox
      secrets={over.secrets ?? [SECRET]}
      unavailable={over.unavailable ?? false}
      onReveal={onReveal}
      onDismiss={onDismiss}
    />
  );
  return { ...view, onReveal, onDismiss };
}

const writeText = vi.fn();

afterEach(() => {
  writeText.mockReset();
  vi.unstubAllGlobals();
});

function stubClipboard(ok = true) {
  writeText.mockImplementation(() => (ok ? Promise.resolve() : Promise.reject(new Error("no"))));
  vi.stubGlobal("navigator", { clipboard: { writeText } });
}

describe("SecretRevealBox", () => {
  it("shows the label, the details and the mask, never the value, with the footnote", () => {
    setup();
    expect(screen.getByText(SECRET.label)).toBeTruthy();
    expect(screen.getByText(/URL: https:\/\/collhive\.example\/api\/webhooks\/abc/)).toBeTruthy();
    expect(screen.getByText("Authentication: hmac")).toBeTruthy();
    expect(screen.getByText("Signature header: X-CollHive-Signature")).toBeTruthy();
    expect(screen.getByTestId("secret-value-masked")).toBeTruthy();
    expect(screen.queryByTestId("secret-value")).toBeNull();
    expect(screen.getByText(SECRET_FOOTNOTE)).toBeTruthy();
    expect(document.body.textContent).not.toContain(VALUE);
    // A screen reader meets "hidden", not the value, until it is revealed.
    expect(screen.getByLabelText(/Webhook secret for Daily digest: hidden/)).toBeTruthy();
  });

  it("does not fetch the value until Reveal is pressed, and Hide drops it again", async () => {
    const user = userEvent.setup();
    const { onReveal } = setup();
    expect(onReveal).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: `Reveal ${SECRET.label}` }));
    expect(onReveal).toHaveBeenCalledWith("s1");
    expect((await screen.findByTestId("secret-value")).textContent).toBe(VALUE);
    expect(screen.queryByTestId("secret-value-masked")).toBeNull();
    await user.click(screen.getByRole("button", { name: `Hide ${SECRET.label}` }));
    expect(screen.queryByTestId("secret-value")).toBeNull();
    expect(document.body.textContent).not.toContain(VALUE);
  });

  it("Copy puts the value on the clipboard without showing it", async () => {
    const user = userEvent.setup();
    stubClipboard(); // after setup(): user-event installs a clipboard stub of its own
    const { onReveal } = setup();
    await user.click(screen.getByRole("button", { name: `Copy ${SECRET.label}` }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(VALUE));
    expect(onReveal).toHaveBeenCalledTimes(1);
    expect(await screen.findByRole("button", { name: `Copy ${SECRET.label}` })).toBeTruthy();
    expect(screen.getByText("Copied")).toBeTruthy();
    expect(document.body.textContent).not.toContain(VALUE);
  });

  it("says so when the secret cannot be loaded (expired)", async () => {
    const user = userEvent.setup();
    setup({ onReveal: vi.fn().mockRejectedValue(new Error("404")) });
    await user.click(screen.getByRole("button", { name: `Reveal ${SECRET.label}` }));
    expect((await screen.findByRole("alert")).textContent).toMatch(/could not be loaded/);
    expect(screen.queryByTestId("secret-value")).toBeNull();
  });

  it("Dismiss asks first and drops nothing until it is confirmed", async () => {
    const user = userEvent.setup();
    const { onDismiss } = setup();
    await user.click(screen.getByRole("button", { name: `Dismiss ${SECRET.label}` }));
    expect(screen.getByText(SECRET_DISMISS_CONFIRM_TEXT)).toBeTruthy();
    expect(onDismiss).not.toHaveBeenCalled();
    // Keep cancels.
    await user.click(screen.getByRole("button", { name: "Keep" }));
    expect(screen.queryByText(SECRET_DISMISS_CONFIRM_TEXT)).toBeNull();
    expect(onDismiss).not.toHaveBeenCalled();
    // Confirm dismisses.
    await user.click(screen.getByRole("button", { name: `Dismiss ${SECRET.label}` }));
    await user.click(screen.getByRole("button", { name: "Dismiss secret" }));
    expect(onDismiss).toHaveBeenCalledWith("s1");
  });

  it("the confirm moves keyboard focus to its first button and is operable by keyboard", async () => {
    const user = userEvent.setup();
    const { onDismiss } = setup();
    screen.getByRole("button", { name: `Dismiss ${SECRET.label}` }).focus();
    await user.keyboard("{Enter}");
    const confirm = screen.getByRole("button", { name: "Dismiss secret" });
    await waitFor(() => expect(document.activeElement).toBe(confirm));
    await user.keyboard("{Enter}");
    expect(onDismiss).toHaveBeenCalledWith("s1");
  });

  it("reads 'no longer available' once the secrets are gone, on a reload or after Dismiss", () => {
    setup({ secrets: [], unavailable: true });
    expect(screen.getByTestId("secret-reveal-unavailable").textContent).toBe(
      SECRET_UNAVAILABLE_TEXT
    );
    expect(screen.queryByText(SECRET_FOOTNOTE)).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("renders nothing for an answer with no box", () => {
    const { container } = setup({ secrets: [], unavailable: false });
    expect(container.firstChild).toBeNull();
  });

  it("holds one item per secret (the trigger secret and the signing secret)", () => {
    setup({
      secrets: [SECRET, { ...SECRET, id: "s2", label: "Delivery signing secret for Daily digest" }],
    });
    expect(screen.getAllByTestId("secret-reveal-item")).toHaveLength(2);
    expect(screen.getAllByText(SECRET_FOOTNOTE)).toHaveLength(1);
  });
});
