import { randomUUID } from "node:crypto";
import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { psql } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The Running sandboxes list's View button and "Recently ended"
 * list, and a sandbox's View page, through the real backend and the real admin
 * portal. The e2e backend has no Docker and no sandbox runner, so the rows are
 * seeded straight into Postgres (an environment through the API; a user, a
 * conversation, two sessions, one audit call and the file trace events by SQL)
 * and the live part reads "no sandbox runner is configured": the inline state,
 * not an error. A real sandbox's Resources and Processes are covered by the
 * runner's unit tests (emulated daemon) and the admin vitest suite. Cleans up
 * in `finally`; the `E2E ` prefix puts a leftover in `globalTeardown.ts`'s sweep.
 */
test.describe("sandbox View page", () => {
  test("view a running and an ended sandbox from the list", async ({ page }) => {
    const client = adminApiClient();
    const name = `E2E Sandbox View ${Date.now()}`;
    const userId = randomUUID();
    const runningConv = randomUUID();
    const endedConv = randomUUID();
    const runningId = randomUUID();
    const endedId = randomUUID();
    const turnId = randomUUID();
    let environmentId: string | null = null;

    try {
      const env = await client.admin.createExecutionEnvironment({ display_name: name });
      environmentId = env.id;
      psql(
        `INSERT INTO users (id, email, display_name, sso_subject, role, active) ` +
          `VALUES ('${userId}', 'e2e-sandbox-view-${Date.now()}@collhive.local', 'E2E Sandbox User', 'e2e:${userId}', 'user', true);`
      );
      psql(
        `INSERT INTO conversations (id, user_id) VALUES ('${runningConv}', '${userId}'), ('${endedConv}', '${userId}');`
      );
      psql(
        `INSERT INTO environment_sessions ` +
          `(id, environment_id, conversation_id, user_id, sandbox_id, definition_hash, status, started_at, last_used_at) VALUES ` +
          `('${runningId}', '${env.id}', '${runningConv}', '${userId}', '${"a".repeat(64)}', '${"0".repeat(64)}', 'running', now() - interval '20 minutes', now() - interval '2 minutes');`
      );
      psql(
        `INSERT INTO environment_sessions ` +
          `(id, environment_id, conversation_id, user_id, definition_hash, status, ended_reason, started_at, last_used_at, ended_at) VALUES ` +
          `('${endedId}', '${env.id}', '${endedConv}', '${userId}', '${"0".repeat(64)}', 'ended', 'idle', now() - interval '3 hours', now() - interval '2 hours', now() - interval '1 hour');`
      );
      psql(
        `INSERT INTO audit_tool_calls (id, user_id, user_role, status, conversation_id) ` +
          `VALUES ('${turnId}', '${userId}', 'user', 'success', '${runningConv}');`
      );
      psql(
        `INSERT INTO audit_tool_call_steps ` +
          `(id, audit_tool_call_id, position, skill_group, mcp_server, mcp_server_id, mcp_tool, arguments, status, response_summary, latency_ms) ` +
          `VALUES ('${randomUUID()}', '${turnId}', 0, '', '${name}', '${env.id}', 'convert', '{"secret": "payroll.csv"}'::jsonb, 'success', 'SECRET-RESULT', 1250);`
      );
      // A call stamped with its session (new rows), outside any window and
      // with no parent row: attributed by the column.
      psql(
        `INSERT INTO audit_tool_call_steps ` +
          `(id, audit_tool_call_id, position, skill_group, mcp_server, mcp_server_id, environment_session_id, mcp_tool, status, response_summary, latency_ms, timestamp) ` +
          `VALUES ('${randomUUID()}', '${randomUUID()}', 0, '', '${name}', '${env.id}', '${runningId}', 'stamped_call', 'success', 'x', 5, now() + interval '30 days');`
      );
      for (const [seq, type, fileName] of [
        [0, "environment_file_in", "plan.dxf"],
        [1, "environment_file_out", "plan.svg"],
      ] as const) {
        psql(
          `INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor, payload) ` +
            `VALUES ('${randomUUID()}', '${turnId}', ${seq}, '${type}', 'environment', ` +
            `'{"session_id": "${runningId}", "name": "${fileName}", "size": 2048, "media_type": "x", "source": "turn"}'::jsonb);`
        );
      }

      await loginAsDevAdmin(page);
      await page.goto("/admin/tools/environments/sandboxes");

      // The running row: the environment name and View lead to the View page.
      const running = page.getByRole("table", { name: "Running sandboxes" });
      const row = running.getByRole("row").filter({ hasText: name });
      await expect(row).toContainText("E2E Sandbox User");
      await expect(row.getByRole("button", { name: /^Stop the/ })).toBeVisible();
      await row.getByRole("link", { name: /^View the/ }).click();
      await expect(page).toHaveURL(new RegExp(`/admin/tools/environments/sandboxes/${runningId}$`));

      await expect(page.getByRole("heading", { name: /sandbox/i }).first()).toBeVisible();
      const overview = page.getByTestId("sandbox-overview");
      await expect(overview).toContainText(name);
      await expect(overview).toContainText("Started on an older version of this environment");
      await expect(overview).toContainText("E2E Sandbox User");
      await expect(overview).toContainText("Conversation");
      await expect(overview).toContainText("Running");
      // No runner here: the live parts are inline notes, never an error page.
      await expect(
        page.getByTestId("sandbox-resources").getByTestId("sandbox-live-note")
      ).toContainText("No sandbox runner is configured");
      await expect(
        page.getByTestId("sandbox-processes").getByTestId("sandbox-live-note")
      ).toBeVisible();
      const activity = page.getByTestId("sandbox-activity");
      await expect(activity).toContainText("convert");
      await expect(activity).toContainText("stamped_call");
      await expect(activity).toContainText("1.3 s");
      await expect(activity).toContainText("OK");
      await expect(page.getByTestId("sandbox-files-in")).toContainText("plan.dxf");
      await expect(page.getByTestId("sandbox-files-out")).toContainText("plan.svg");
      // Never arguments or results.
      await expect(page.locator("body")).not.toContainText("payroll.csv");
      await expect(page.locator("body")).not.toContainText("SECRET-RESULT");

      // Back to the list; the ended one is under Recently ended.
      await page.getByRole("link", { name: /Back to Running sandboxes/ }).click();
      await expect(page).toHaveURL(/\/admin\/tools\/environments\/sandboxes$/);
      const recent = page.getByRole("table", { name: "Recently ended sandboxes" });
      const endedRow = recent.getByRole("row").filter({ hasText: name });
      await expect(endedRow).toContainText("It was idle for too long");
      await endedRow.getByRole("link", { name, exact: true }).click();
      await expect(page).toHaveURL(new RegExp(`/admin/tools/environments/sandboxes/${endedId}$`));
      await expect(page.getByTestId("sandbox-ended-notice")).toContainText(
        "This sandbox has ended"
      );
      await expect(page.getByTestId("sandbox-ended-notice")).toContainText(
        "It was idle for too long"
      );
      await expect(page.getByTestId("sandbox-resources")).toHaveCount(0);
      await expect(page.getByTestId("sandbox-processes")).toHaveCount(0);

      // An id that is not a UUID is "not found" too.
      await page.goto("/admin/tools/environments/sandboxes/not-a-uuid");
      await expect(page.getByText("This sandbox was not found.")).toBeVisible();

      // An unknown sandbox is an inline message inside the shell.
      await page.goto(`/admin/tools/environments/sandboxes/${randomUUID()}`);
      await expect(page.getByText("This sandbox was not found.")).toBeVisible();
      await expect(page.getByRole("link", { name: /Back to Running sandboxes/ })).toBeVisible();
    } finally {
      psql(`DELETE FROM audit_trace_events WHERE audit_event_id = '${turnId}';`);
      psql(
        `DELETE FROM audit_tool_call_steps WHERE audit_tool_call_id = '${turnId}' OR mcp_tool = 'stamped_call';`
      );
      psql(`DELETE FROM audit_tool_calls WHERE id = '${turnId}';`);
      if (environmentId)
        await client.admin.deleteExecutionEnvironment(environmentId).catch(() => {});
      psql(`DELETE FROM users WHERE id = '${userId}';`);
    }
  });
});
