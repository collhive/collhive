import type { Server } from "node:http";
import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";
import { startMcpStub } from "./fixtures/mcpStub";

/** Mirrors apps/admin/app/admin/_components/RowMenu.tsx's own rowMenuTriggerId(). */
function rowMenuTriggerId(rowId: string): string {
  return `rowmenu-trigger-${rowId}`;
}

/**
 * A native MCP server configured with a Basic, shared
 * static credential: the admin fills in the key + scope + scheme fields
 * in AuthConfigSection (see ARCHITECTURE.md §Static Credential Auth) and
 * Test Connection succeeds against a real HTTP stub that verifies the
 * exact Authorization header CollHive is expected to send
 * (`Basic base64("e2e-user:e2e-pass")`) — a 401 on any other header
 * value, so a passing test is a genuine end-to-end proof the backend
 * actually built and sent the right header, not just that SOME request
 * arrived.
 *
 * The stub is the shared MCP stub (`fixtures/mcpStub.ts`) with a required
 * Authorization header.
 */

const STUB_PORT = 39631;
const STUB_USER = "e2e-user";
const STUB_PASS = "e2e-pass";
const EXPECTED_AUTH_HEADER = `Basic ${Buffer.from(`${STUB_USER}:${STUB_PASS}`).toString("base64")}`;

function startStubMcpServer(): Promise<Server> {
  return startMcpStub({
    port: STUB_PORT,
    requiredAuthorization: EXPECTED_AUTH_HEADER,
    tools: () => [
      { name: "stub_tool", description: "A stub tool", inputSchema: { type: "object" } },
    ],
  });
}

test.describe("native MCP server: shared Basic static credential", () => {
  let stub: Server;

  test.beforeAll(async () => {
    stub = await startStubMcpServer();
  });

  test.afterAll(async () => {
    await new Promise<void>((resolve) => stub.close(() => resolve()));
  });

  test("admin configures a Basic shared static credential and Test connection succeeds", async ({
    page,
  }) => {
    const client = adminApiClient();
    const server = await client.admin.createMcpServer({
      display_name: `E2E mcp-static-credential Basic Server ${Date.now()}`,
      base_url: `http://localhost:${STUB_PORT}`,
    });

    try {
      await loginAsDevAdmin(page);
      // ?server=<id> deep-link — the same redirect NativeServerForm's own
      // create-success uses — scrolls the native row into view and opens
      // its Edit panel, Authentication section included.
      await page.goto(`/admin/tools/mcp-servers?server=${server.id}`);
      await expect(page.getByText("Edit MCP Server")).toBeVisible();

      const trigger = page.locator(`#${rowMenuTriggerId(server.id)}`);
      await trigger.scrollIntoViewIfNeeded();

      // AuthConfigSection: switch Type to Static API Key, then fill in its
      // field order — Scope, then the key (rendered only for Shared scope),
      // then the header scheme.
      await page.getByLabel("Type").selectOption("static_api_key");
      await page.getByLabel("Scope").selectOption("shared");
      await page.getByLabel("Static API Key").fill(`${STUB_USER}:${STUB_PASS}`);
      await page.getByLabel("Header Scheme").selectOption("basic");
      await page.getByRole("button", { name: "Save Auth" }).click();
      await expect(page.getByText("Saved!")).toBeVisible();

      // Test Connection via the kebab menu again.
      await trigger.click();
      await page.getByRole("menuitem", { name: "Test Connection" }).click();

      await expect(page.getByText(/Reachable/)).toBeVisible({ timeout: 10_000 });
      await expect(page.getByText(/1 tools/)).toBeVisible();
    } finally {
      await client.admin.deleteMcpServer(server.id).catch(() => {});
    }
  });
});
