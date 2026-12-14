/**
 * Sociable tests for WebhookCredentialsSection. External seam: none needed
 * at the component level — `onRotate` is the one collaborator a caller
 * injects (real `CollHiveClient` calls live in `AutomationInstanceScreen`,
 * not here); the browser clipboard API used by the real `CopyButton` it
 * composes is stubbed like every other webhook-reveal test in this
 * package.
 */
import { ApiError } from "@collhive/api-client";
import type { WebhookCredentialOut } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import WebhookCredentialsSection from "./WebhookCredentialsSection";

function webhook(overrides: Partial<WebhookCredentialOut> = {}): WebhookCredentialOut {
  return {
    step_id: "step-a",
    rotate_token: "step-a",
    step_name: "Webhook Trigger",
    url: "https://collhive.example/api/automations/webhooks/aaa",
    auth_mode: "token",
    signature_header: null,
    secret: null,
    ...overrides,
  };
}

describe("WebhookCredentialsSection", () => {
  beforeEach(() => {
    // jsdom's Navigator.prototype.clipboard is a getter with no setter —
    // defineProperty sidesteps "has only a getter" (mirrors
    // WebhookSecretReveal.test.tsx's own setup for the same reason).
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
      writable: true,
      configurable: true,
    });
  });

  it("shows the empty state when there is no webhook trigger", () => {
    render(<WebhookCredentialsSection webhooks={[]} onRotate={vi.fn()} />);
    expect(screen.getByText(/no webhook trigger/i)).toBeTruthy();
    expect(screen.queryByTestId("webhook-credentials")).toBeNull();
  });

  it("renders one row per webhooks[] entry — step name, URL, auth mode, signature header", () => {
    render(
      <WebhookCredentialsSection
        webhooks={[
          webhook({
            step_id: "step-a",
            rotate_token: "step-a",
            step_name: "First Trigger",
            url: "https://a.example/x",
          }),
          webhook({
            step_id: "step-b",
            rotate_token: "step-b",
            step_name: "Second Trigger",
            url: "https://a.example/y",
            auth_mode: "hmac",
            signature_header: "X-Hub-Signature-256",
          }),
        ]}
        onRotate={vi.fn()}
      />
    );

    expect(screen.getByText("First Trigger")).toBeTruthy();
    expect(screen.getByText("https://a.example/x")).toBeTruthy();
    expect(screen.getByText("Second Trigger")).toBeTruthy();
    expect(screen.getByText("https://a.example/y")).toBeTruthy();
    expect(screen.getByText(/hmac/)).toBeTruthy();
    expect(screen.getByText(/X-Hub-Signature-256/)).toBeTruthy();
  });

  it("gives each row an accessible name for Rotate and Copy, naming the step", () => {
    render(
      <WebhookCredentialsSection
        webhooks={[webhook({ step_name: "Order Webhook" })]}
        onRotate={vi.fn()}
      />
    );
    expect(screen.getByRole("button", { name: "Rotate webhook for Order Webhook" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Copy URL for Order Webhook" })).toBeTruthy();
  });

  it("rotating a row wires the CLICKED row's own rotate_token, not just the first row (mutation-provable)", async () => {
    const user = userEvent.setup();
    const onRotate = vi.fn().mockResolvedValue([
      webhook({ step_id: "step-a", rotate_token: "step-a" }),
      webhook({
        step_id: "step-b",
        rotate_token: "step-b",
        url: "https://a.example/y",
        secret: "new-secret",
      }),
    ]);
    render(
      <WebhookCredentialsSection
        webhooks={[
          webhook({ step_id: "step-a", rotate_token: "step-a" }),
          webhook({ step_id: "step-b", rotate_token: "step-b", url: "https://a.example/y" }),
        ]}
        onRotate={onRotate}
      />
    );

    // Click Rotate on the SECOND row specifically.
    await user.click(screen.getByTestId("webhook-rotate-step-b"));
    await user.click(screen.getByTestId("webhook-rotate-confirm-step-b"));

    expect(onRotate).toHaveBeenCalledExactlyOnceWith("step-b");
  });

  it("a legacy row (step_id: null) rotates with its OWN rotate_token, never step_id", async () => {
    const user = userEvent.setup();
    const legacy = webhook({ step_id: null, rotate_token: "legacy-row-id" });
    const onRotate = vi.fn().mockResolvedValue([{ ...legacy, secret: "s" }]);
    render(<WebhookCredentialsSection webhooks={[legacy]} onRotate={onRotate} />);

    await user.click(screen.getByTestId("webhook-rotate-legacy-row-id"));
    await user.click(screen.getByTestId("webhook-rotate-confirm-legacy-row-id"));

    expect(onRotate).toHaveBeenCalledExactlyOnceWith("legacy-row-id");
  });

  it("reveals the rotated secret once, via the copy-buttoned reveal panel, then it's gone after Done and stays gone on re-render", async () => {
    const user = userEvent.setup();
    const onRotate = vi.fn().mockResolvedValue([
      webhook({
        step_id: "step-a",
        rotate_token: "step-a",
        secret: "brand-new-secret",
        auth_mode: "token",
      }),
    ]);
    const { rerender } = render(
      <WebhookCredentialsSection webhooks={[webhook({ step_id: "step-a" })]} onRotate={onRotate} />
    );

    await user.click(screen.getByTestId("webhook-rotate-step-a"));
    await user.click(screen.getByTestId("webhook-rotate-confirm-step-a"));

    await waitFor(() => expect(screen.getByText("brand-new-secret")).toBeTruthy());
    expect(screen.getByRole("alert").textContent).toMatch(/shown only once/i);

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByText("brand-new-secret")).toBeNull();

    // Re-rendering with the SAME props (the parent's normal post-rotate
    // state, secret-stripped — see AutomationInstanceScreen's own handler)
    // must not resurrect it: the reveal lives only in this component's own
    // local state, cleared for good on Done.
    rerender(
      <WebhookCredentialsSection webhooks={[webhook({ step_id: "step-a" })]} onRotate={onRotate} />
    );
    expect(screen.queryByText("brand-new-secret")).toBeNull();
  });

  it("rotating row B while row A's one-time reveal is still on screen does NOT lose A's secret (mutation-provable)", async () => {
    const user = userEvent.setup();
    const rowA = webhook({
      step_id: "step-a",
      rotate_token: "step-a",
      step_name: "Trigger A",
      url: "https://a.example/a",
    });
    const rowB = webhook({
      step_id: "step-b",
      rotate_token: "step-b",
      step_name: "Trigger B",
      url: "https://a.example/b",
    });
    const onRotate = vi
      .fn()
      .mockResolvedValueOnce([{ ...rowA, secret: "SECRET-A" }, rowB])
      .mockResolvedValueOnce([rowA, { ...rowB, secret: "SECRET-B" }]);

    render(<WebhookCredentialsSection webhooks={[rowA, rowB]} onRotate={onRotate} />);

    // Rotate A first — its reveal appears.
    await user.click(screen.getByTestId("webhook-rotate-step-a"));
    await user.click(screen.getByTestId("webhook-rotate-confirm-step-a"));
    await waitFor(() => expect(screen.getByText("SECRET-A")).toBeTruthy());

    // Now rotate B WHILE A's reveal is still showing, undismissed.
    await user.click(screen.getByTestId("webhook-rotate-step-b"));
    await user.click(screen.getByTestId("webhook-rotate-confirm-step-b"));
    await waitFor(() => expect(screen.getByText("SECRET-B")).toBeTruthy());

    // A's secret must STILL be visible — rotating B must never evict it.
    expect(screen.getByText("SECRET-A")).toBeTruthy();
  });

  it("surfaces a 409 (ambiguous rotate) with its reason, not a generic failure", async () => {
    const user = userEvent.setup();
    const conflict = new ApiError(409, "placeholder");
    (conflict as unknown as { detail: unknown }).detail = {
      code: "webhook_step_id_required",
      message:
        "This automation instance has 2 webhook credentials — pass step_id to name which one to rotate.",
      step_ids: ["step-a", "step-b"],
    };
    const onRotate = vi.fn().mockRejectedValue(conflict);
    render(<WebhookCredentialsSection webhooks={[webhook()]} onRotate={onRotate} />);

    await user.click(screen.getByTestId("webhook-rotate-step-a"));
    await user.click(screen.getByTestId("webhook-rotate-confirm-step-a"));

    await waitFor(() =>
      expect(screen.getByRole("alert").textContent).toMatch(
        /pass step_id to name which one to rotate/i
      )
    );
    // No reveal panel — the rotate never actually happened.
    expect(screen.queryByText(/shown only once/i)).toBeNull();
  });

  it("Cancel on the confirm step backs out without calling onRotate", async () => {
    const user = userEvent.setup();
    const onRotate = vi.fn();
    render(<WebhookCredentialsSection webhooks={[webhook()]} onRotate={onRotate} />);

    await user.click(screen.getByTestId("webhook-rotate-step-a"));
    expect(screen.getByText(/stops working immediately/i)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText(/stops working immediately/i)).toBeNull();
    expect(onRotate).not.toHaveBeenCalled();
  });

  it("the confirm prompt is a ConfirmModal dialog naming the step", async () => {
    const user = userEvent.setup();
    render(<WebhookCredentialsSection webhooks={[webhook()]} onRotate={vi.fn()} />);

    await user.click(screen.getByTestId("webhook-rotate-step-a"));
    const dialog = screen.getByRole("dialog", { name: /rotate secret for webhook trigger/i });
    expect(dialog).toBeTruthy();
    // ConfirmModal's own focus-management guarantees (Escape/trap/initial
    // focus on Cancel) are covered by its own test in this package — not
    // re-proven here.
  });

  it("focus returns to the row's own Rotate button after Cancel", async () => {
    const user = userEvent.setup();
    render(<WebhookCredentialsSection webhooks={[webhook()]} onRotate={vi.fn()} />);

    await user.click(screen.getByTestId("webhook-rotate-step-a"));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    // Re-queried, not the pre-click reference: the confirm <-> normal
    // views are structurally different JSX at that position, so React
    // remounts a fresh <button> rather than reusing the one clicked —
    // expected and harmless (it's the same LOGICAL row action either
    // way); asserting focus by role/name rather than object identity is
    // what a real user (or a screen reader) actually observes.
    await waitFor(() => expect(screen.getByTestId("webhook-rotate-step-a")).toHaveFocus());
  });

  it("focus returns to the row's own Rotate button after Done dismisses the reveal", async () => {
    const user = userEvent.setup();
    const onRotate = vi.fn().mockResolvedValue([webhook({ secret: "s3cr3t" })]);
    render(<WebhookCredentialsSection webhooks={[webhook()]} onRotate={onRotate} />);

    await user.click(screen.getByTestId("webhook-rotate-step-a"));
    await user.click(screen.getByTestId("webhook-rotate-confirm-step-a"));
    await waitFor(() => expect(screen.getByText("s3cr3t")).toBeTruthy());

    await user.click(screen.getByRole("button", { name: "Done" }));
    // Re-queried — see the Cancel-path test above for why identity isn't
    // the right check here.
    await waitFor(() => expect(screen.getByTestId("webhook-rotate-step-a")).toHaveFocus());
  });
});
