/**
 * Sociable tests for WebhookSecretReveal — the compose-UI
 *  * "shown once" panel. External seam: none needed (pure props-in component),
 * except the browser clipboard API used by the real CopyButton it composes.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import WebhookSecretReveal from "./WebhookSecretReveal";

describe("WebhookSecretReveal", () => {
  beforeEach(() => {
    // Object.assign(navigator, {clipboard: ...}) is unreliable here — jsdom's
    // Navigator.prototype.clipboard is a getter with no setter, so a plain
    // assignment can throw "has only a getter". defineProperty replaces the
    // own-property descriptor outright, sidestepping that entirely.
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
      writable: true,
      configurable: true,
    });
  });

  it("renders the webhook URL and secret", () => {
    render(
      <WebhookSecretReveal
        webhookUrl="https://collhive.example/api/automations/webhooks/abc123"
        webhookSecret="super-secret-token-value"
        onDone={vi.fn()}
      />
    );

    expect(
      screen.getByText("https://collhive.example/api/automations/webhooks/abc123")
    ).toBeTruthy();
    expect(screen.getByText("super-secret-token-value")).toBeTruthy();
  });

  it("shows an unmistakable shown-once warning", () => {
    render(
      <WebhookSecretReveal
        webhookUrl="https://collhive.example/api/automations/webhooks/abc123"
        webhookSecret="super-secret-token-value"
        onDone={vi.fn()}
      />
    );

    const warning = screen.getByRole("alert");
    expect(warning.textContent).toMatch(/only once/i);
    expect(warning.textContent).toMatch(/cannot be retrieved again/i);
  });

  it("mentions the X-Webhook-Secret header the caller must send (token, the default)", () => {
    render(
      <WebhookSecretReveal
        webhookUrl="https://collhive.example/api/automations/webhooks/abc123"
        webhookSecret="super-secret-token-value"
        onDone={vi.fn()}
      />
    );

    expect(screen.getByText("X-Webhook-Secret")).toBeTruthy();
  });

  it("mentions the X-Webhook-Secret header for an explicit token auth type, not the HMAC copy", () => {
    render(
      <WebhookSecretReveal
        webhookUrl="https://collhive.example/api/automations/webhooks/abc123"
        webhookSecret="super-secret-token-value"
        webhookAuthType="token"
        onDone={vi.fn()}
      />
    );

    expect(screen.getByText("X-Webhook-Secret")).toBeTruthy();
    expect(screen.queryByText(/HMAC-SHA256/)).toBeNull();
    expect(screen.queryByText(/configure this secret in your webhook provider/i)).toBeNull();
  });

  it("shows the HMAC-SHA256/signature-header instruction for auth_type=hmac, not the token copy", () => {
    render(
      <WebhookSecretReveal
        webhookUrl="https://collhive.example/api/automations/webhooks/abc123"
        webhookSecret="super-secret-hmac-value"
        webhookAuthType="hmac"
        webhookSignatureHeader="X-Hub-Signature-256"
        onDone={vi.fn()}
      />
    );

    expect(screen.getByText(/HMAC-SHA256/)).toBeTruthy();
    expect(screen.getByText("X-Hub-Signature-256")).toBeTruthy();
    expect(screen.getByText(/configure this secret in your webhook provider/i)).toBeTruthy();
    expect(screen.queryByText("X-Webhook-Secret")).toBeNull();
  });

  it("has a working copy button for the URL and for the secret", async () => {
    // Deliberately the static userEvent.click(...) here, not userEvent.setup()
    // — setup() installs its OWN navigator.clipboard stub (a real Clipboard
    // shim for Ctrl+C/Ctrl+V support), which would silently shadow the
    // vi.fn() mock set up in beforeEach above and make this assertion
    // observe user-event's stub instead of ours (see CopyButton.test.tsx,
    // which uses the same static-call pattern for the same reason).
    render(
      <WebhookSecretReveal
        webhookUrl="https://collhive.example/api/automations/webhooks/abc123"
        webhookSecret="super-secret-token-value"
        onDone={vi.fn()}
      />
    );

    await userEvent.click(screen.getByRole("button", { name: "Copy webhook URL" }));
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
      "https://collhive.example/api/automations/webhooks/abc123"
    );

    await userEvent.click(screen.getByRole("button", { name: "Copy webhook secret" }));
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith("super-secret-token-value");
  });

  it("calls onDone when Done is clicked", async () => {
    const user = userEvent.setup();
    const onDone = vi.fn();
    render(
      <WebhookSecretReveal
        webhookUrl="https://collhive.example/api/automations/webhooks/abc123"
        webhookSecret="super-secret-token-value"
        onDone={onDone}
      />
    );

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(onDone).toHaveBeenCalledOnce();
  });
});

describe("WebhookSecretReveal — outbound direction (delivery webhook)", () => {
  beforeEach(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
      writable: true,
      configurable: true,
    });
  });

  it("labels the URL field as the delivery target, not 'Webhook URL'", () => {
    render(
      <WebhookSecretReveal
        direction="outbound"
        webhookUrl="https://receiver.example.com/hooks/collhive"
        webhookSecret="outbound-secret-value"
        onDone={vi.fn()}
      />
    );

    expect(screen.getByText("Delivery target URL")).toBeTruthy();
    expect(screen.queryByText("Webhook URL")).toBeNull();
    expect(screen.getByText("https://receiver.example.com/hooks/collhive")).toBeTruthy();
    expect(screen.getByText("outbound-secret-value")).toBeTruthy();
  });

  it("shows the outbound 'CollHive sends' token instruction, not the inbound 'Send the secret' copy", () => {
    render(
      <WebhookSecretReveal
        direction="outbound"
        webhookUrl="https://receiver.example.com/hooks/collhive"
        webhookSecret="outbound-secret-value"
        webhookAuthType="token"
        onDone={vi.fn()}
      />
    );

    expect(screen.getByText(/CollHive will POST each result to this URL/)).toBeTruthy();
    expect(screen.getByText(/configure your\s*receiver to verify it/i)).toBeTruthy();
    expect(screen.getByText("X-Webhook-Secret")).toBeTruthy();
    // The inbound copy talks about the CALLER sending — must not appear here.
    expect(screen.queryByText(/^Send the secret in/)).toBeNull();
  });

  it("shows the outbound HMAC instruction naming the signature header, not the inbound HMAC copy", () => {
    render(
      <WebhookSecretReveal
        direction="outbound"
        webhookUrl="https://receiver.example.com/hooks/collhive"
        webhookSecret="outbound-hmac-secret"
        webhookAuthType="hmac"
        webhookSignatureHeader="X-CollHive-Signature"
        onDone={vi.fn()}
      />
    );

    expect(screen.getByText(/CollHive signs each request body with/)).toBeTruthy();
    expect(screen.getByText(/HMAC-SHA256/)).toBeTruthy();
    expect(screen.getByText("X-CollHive-Signature")).toBeTruthy();
    // The inbound HMAC copy tells the user to configure THEIR provider —
    // wrong direction for an outbound delivery, must not appear.
    expect(screen.queryByText(/configure this secret in your webhook provider/i)).toBeNull();
  });

  it("still shows the shown-once warning and a working copy button for the secret", async () => {
    render(
      <WebhookSecretReveal
        direction="outbound"
        webhookUrl="https://receiver.example.com/hooks/collhive"
        webhookSecret="outbound-secret-value"
        onDone={vi.fn()}
      />
    );

    const warning = screen.getByRole("alert");
    expect(warning.textContent).toMatch(/only once/i);

    await userEvent.click(screen.getByRole("button", { name: "Copy webhook secret" }));
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith("outbound-secret-value");
  });

  it("defaults to inbound copy when direction is omitted (unchanged behavior)", () => {
    render(
      <WebhookSecretReveal
        webhookUrl="https://collhive.example/api/automations/webhooks/abc123"
        webhookSecret="super-secret-token-value"
        onDone={vi.fn()}
      />
    );

    expect(screen.getByText("Webhook URL")).toBeTruthy();
    expect(screen.queryByText("Delivery target URL")).toBeNull();
    expect(screen.queryByText(/CollHive will POST each result to this URL/)).toBeNull();
  });
});
