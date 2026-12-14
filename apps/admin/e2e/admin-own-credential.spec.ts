import type { Server } from "node:http";
import http from "node:http";
import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/** Mirrors apps/admin/app/admin/_components/RowMenu.tsx's own rowMenuTriggerId(). */
function rowMenuTriggerId(rowId: string): string {
  return `rowmenu-trigger-${rowId}`;
}

/**
 * A native MCP server configured `credential_scope=per_user`
 * (which never uses a shared `static_api_key`): the admin's own Test
 * connection has no employee identity to act as either, so it resolves as
 * the CALLING ADMIN (`resolve_admin_auth_headers(..., acting_user_id=
 * admin.id)`) — with nothing stored, `needs_admin_credential=true`; the
 * admin stores their own credential inline (the SAME `CredentialForm`/
 * `PUT /api/me/tokens/{id}` an employee would use — there is no separate
 * admin-only credential endpoint), and Test connection then succeeds
 * against a real HTTP stub that verifies the exact Basic Authorization
 * header (mirrors `mcp-static-credential.spec.ts`'s stub exactly, one
 * `credential_scope` different).
 */

const STUB_PORT = 39646;
const STUB_USER = "e2e-admin-own-credential-user";
const STUB_PASS = "e2e-admin-own-credential-pass";
const EXPECTED_AUTH_HEADER = `Basic ${Buffer.from(`${STUB_USER}:${STUB_PASS}`).toString("base64")}`;

function startStubMcpServer(): Promise<Server> {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      let body = "";
      req.on("data", (chunk) => {
        body += chunk;
      });
      req.on("end", () => {
        const authHeader = req.headers.authorization ?? "";
        if (authHeader !== EXPECTED_AUTH_HEADER) {
          res.writeHead(401, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ error: { message: "unauthorized" } }));
          return;
        }
        let payload: { id?: number } = {};
        try {
          payload = JSON.parse(body);
        } catch {
          // fall through with default id
        }
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            jsonrpc: "2.0",
            id: payload.id ?? 1,
            result: {
              tools: [
                {
                  name: "stub_tool",
                  description: "A stub tool",
                  inputSchema: { type: "object" },
                },
              ],
            },
          })
        );
      });
    });
    server.listen(STUB_PORT, () => resolve(server));
  });
}

test.describe("per_user MCP server, no shared key: admin's own credential", () => {
  let stub: Server;

  test.beforeAll(async () => {
    stub = await startStubMcpServer();
  });

  test.afterAll(async () => {
    await new Promise<void>((resolve) => stub.close(() => resolve()));
  });

  test("Test connection needs a credential, the admin stores their own inline, then it succeeds and fetches the manifest", async ({
    page,
  }) => {
    const client = adminApiClient();
    // credential_scope=per_user + credential_scheme=basic, no static_api_key
    // at all — a per-user server never uses a shared key.
    const server = await client.admin.createMcpServer({
      display_name: `E2E admin-own-credential Per-User Basic Server ${Date.now()}`,
      base_url: `http://localhost:${STUB_PORT}`,
      auth_type: "static_api_key",
      credential_scope: "per_user",
      credential_scheme: "basic",
    });

    try {
      await loginAsDevAdmin(page);
      await page.goto(`/admin/tools/mcp-servers?server=${server.id}`);

      const trigger = page.locator(`#${rowMenuTriggerId(server.id)}`);
      await trigger.scrollIntoViewIfNeeded();

      // 1. Test Connection — nothing stored yet, so it needs the admin's own
      // credential; the inline CredentialForm renders (Basic scheme -> a
      // Username field + a Password field, not a single "Credential" field).
      await trigger.click();
      await page.getByRole("menuitem", { name: "Test Connection" }).click();

      await expect(page.getByText(/uses a per-user credential/i)).toBeVisible({
        timeout: 10_000,
      });
      await expect(page.getByLabel("Username")).toBeVisible();

      // 2. The admin enters their own credential and submits — this is the
      // SAME PUT /api/me/tokens/{id} an employee's own CredentialForm calls.
      await page.getByLabel("Username").fill(STUB_USER);
      await page.getByLabel("Password", { exact: true }).fill(STUB_PASS);
      await page.getByRole("button", { name: "Connect" }).click();

      // 3. Success re-ran Test connection: reachable, the manifest was
      // actually fetched (1 tool from the real stub), and the panel now
      // offers Replace/Remove instead of the credential form.
      await expect(page.getByText(/Reachable/)).toBeVisible({ timeout: 10_000 });
      await expect(page.getByText(/1 tools/)).toBeVisible();
      await expect(page.getByText("Using your own stored credential.")).toBeVisible();
      await expect(page.getByLabel("Username")).not.toBeVisible();
    } finally {
      // Deleting the server cascades its oauth_tokens row (ON DELETE CASCADE)
      // — the admin's own stored credential goes with it, no separate cleanup.
      await client.admin.deleteMcpServer(server.id).catch(() => {});
    }
  });
});
