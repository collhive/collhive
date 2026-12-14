"use client";

import { CredentialForm } from "@collhive/chat-ui";
import type { ServiceResponse, ServiceTryResponse } from "@collhive/types";
import { OwnAdminOAuthConnect } from "@/app/admin/tools/mcp-servers/_components/OwnAdminOAuthConnect";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";

/**
 * Try it runs as the admin with their own credential or account, exactly like
 * an employee's call. When they have none yet the run answers
 * `needs_credential` (the same Connect form an employee gets, stored through
 * the same `PUT /api/me/tokens/{server_id}`) or `needs_oauth` (the same OAuth
 * consent popup). After connecting, `onConnected` runs the tool again.
 */
export function TryConnectPrompt({
  service,
  response,
  intro,
  onConnected,
  onDismiss,
}: {
  service: Pick<ServiceResponse, "id" | "display_name">;
  /** Try it's answer, or "Read tools as me"'s: both carry `needs_credential` the same way. */
  response: Pick<ServiceTryResponse, "needs_credential">;
  /** The sentence above the form (default: Try it's). */
  intro?: string;
  onConnected: () => Promise<unknown>;
  onDismiss: () => void;
}) {
  const client = useClient();
  const needs = response.needs_credential;
  const sentence =
    intro ??
    `To try this as yourself, connect your own account for ${needs?.server_name ?? service.display_name}. Employees get the same prompt.`;

  if (needs) {
    const scheme =
      needs.credential_scheme === "basic" || needs.credential_scheme === "header"
        ? needs.credential_scheme
        : "bearer";
    return (
      <div className="flex flex-col gap-2" data-testid="try-connect-credential">
        <p role="status" className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
          {sentence}
        </p>
        <CredentialForm
          serverName={needs.server_name}
          scheme={scheme}
          onDismiss={onDismiss}
          onSubmit={async (credential) => {
            try {
              await client.setMyCredential(needs.server_id, credential);
            } catch (e) {
              return apiErrorText(e, "Failed to save your credential");
            }
            try {
              await onConnected();
            } catch (e) {
              return apiErrorText(e, "Connected, but the run failed.");
            }
            return undefined;
          }}
        />
      </div>
    );
  }

  return (
    <div data-testid="try-connect-oauth">
      <OwnAdminOAuthConnect
        server={{ id: service.id, display_name: service.display_name }}
        message={sentence}
        onConnected={onConnected}
        onDismiss={onDismiss}
      />
    </div>
  );
}
