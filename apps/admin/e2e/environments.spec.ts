import { expect, test } from "@playwright/test";
import {
  EMPTY_ENVIRONMENT_DRAFT,
  environmentBodyOf,
  environmentRefusalOf,
  newToken,
  newTool,
} from "../lib/executionEnvironments";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * The admin Environments section, through
 * the real backend and the real admin portal: the nav entry, the create
 * route with a tool built in the parameter builder and argv token list,
 * the edit page (whole definition saved; the "Image and test" card's
 * build and test, run to their end on a backend with no sandbox
 * runner) and delete through a ConfirmModal; plus the real server's refusal shape
 * against the form's field-path placement. Cleans up in `finally`; the
 * `E2E ` display-name prefix puts a leftover in `globalTeardown.ts`'s
 * mcp_servers sweep (an environment is an mcp_servers row; its sidecar
 * rows cascade).
 */
test.describe("Environments", () => {
  test("define an environment with a tool, edit it and delete it", async ({ page }) => {
    const client = adminApiClient();
    const name = `E2E Env ${Date.now()}`;
    let environmentId: string | null = null;

    try {
      await loginAsDevAdmin(page);
      await page.goto("/admin");
      await page.getByRole("link", { name: "Tools", exact: true }).click();
      await expect(page).toHaveURL(/\/admin\/tools\/mcp-servers$/);
      await page.getByRole("link", { name: "Environments", exact: true }).click();
      await expect(page).toHaveURL(/\/admin\/tools\/environments$/);

      await page.getByRole("button", { name: "New environment" }).first().click();
      await expect(page).toHaveURL(/\/admin\/tools\/environments\/new$/);

      await page.getByLabel("Display name", { exact: true }).fill(name);
      await page.getByRole("button", { name: "Add package" }).click();
      await page.getByLabel("Package 1", { exact: true }).fill("python3");

      await page.getByRole("button", { name: "Add tool" }).click();
      await page.getByLabel("Tool name", { exact: true }).fill("run_script");
      await page.getByRole("button", { name: "Add parameter" }).click();
      await page.getByLabel("Parameter", { exact: true }).fill("path");
      await page.getByLabel("Program", { exact: true }).fill("python3");
      await page.getByRole("button", { name: "Insert parameter path" }).click();
      await expect(page.getByLabel("Argument 1", { exact: true })).toHaveValue("{path}");

      await page.getByRole("button", { name: "Create environment" }).click();
      await expect(page).toHaveURL(/\/admin\/tools\/environments\/[0-9a-f-]{36}$/);
      environmentId = page.url().split("/").pop() ?? null;

      await expect(page.getByRole("heading", { name: "Edit environment" })).toBeVisible();
      await expect(page.getByTestId("environment-manifest-tools")).toContainText("run_script");

      // The "Image and test" card. Creating queues a build; the e2e
      // backend has no sandbox runner, so the in-process orchestrator fails
      // it at once and the card, polling it, shows that end. Test then runs
      // the same way: started, polled while queued or running, failed.
      const slot = page.getByTestId("environment-status-slot");
      await expect(slot.getByTestId("environment-image-badge")).toHaveText("Build failed", {
        timeout: 30_000,
      });
      await expect(slot.getByTestId("environment-latest-build")).toContainText(
        "The sandbox runner is not configured on this deployment"
      );
      await expect(slot.getByRole("button", { name: "Build", exact: true })).toBeEnabled();
      await expect(slot.getByTestId("environment-test-badge")).toHaveText("Untested");
      await slot.getByRole("button", { name: "Test", exact: true }).click();
      await expect(slot.getByTestId("environment-test-badge")).toHaveText("Tests failed", {
        timeout: 30_000,
      });
      await expect(slot.getByTestId("environment-test-announcer")).toContainText("Test failed");
      await expect(slot.getByRole("button", { name: "Test", exact: true })).toBeEnabled();
      await slot.getByRole("button", { name: /^Show history/ }).click();
      await expect(slot.getByRole("table", { name: "Build history" })).toContainText("Failed");
      await expect(slot.getByRole("table", { name: "Test history" })).toContainText("Failed");

      const stored = await client.admin.getExecutionEnvironment(environmentId as string);
      expect(stored.packages).toEqual(["python3"]);
      expect(stored.tools.map((t) => [t.name, t.argv_template, t.input_schema])).toEqual([
        [
          "run_script",
          ["python3", "{path}"],
          {
            additionalProperties: false,
            type: "object",
            properties: { path: { type: "string" } },
            required: ["path"],
          },
        ],
      ]);

      // Edit: a second package and a longer timeout; the whole definition
      // is saved, the tool unchanged.
      await page.getByRole("button", { name: "Add package" }).click();
      await page.getByLabel("Package 2", { exact: true }).fill("git");
      await page.getByLabel("Maximum instances", { exact: true }).fill("5");
      await page.getByRole("button", { name: "Save" }).click();
      await expect(page.getByRole("button", { name: "Save" })).toBeDisabled();
      const edited = await client.admin.getExecutionEnvironment(environmentId as string);
      expect(edited.packages).toEqual(["python3", "git"]);
      expect(edited.max_instances).toBe(5);
      expect(edited.tools.map((t) => t.argv_template)).toEqual([["python3", "{path}"]]);

      // Back on the list: the row carries the counts; delete confirms.
      await page.getByRole("button", { name: "Cancel" }).click();
      await expect(page).toHaveURL(/\/admin\/tools\/environments$/);
      const row = page.getByRole("row").filter({ hasText: name });
      await expect(row).toContainText("2 packages");
      await expect(row).toContainText("1 tool");
      // The badges: the edit above changed the definition after the test,
      // so the list reads that test as out of date, with the reason as its
      // tooltip.
      await expect(row.getByTestId("environment-image-badge")).toBeVisible();
      const testBadge = row.getByTestId("environment-test-badge");
      await expect(testBadge).toHaveText("Test out of date");
      await expect(testBadge).toHaveAttribute(
        "title",
        "The definition changed since the last test."
      );
      // The MCP Servers page no longer lists the environment; its
      // row menu's View tools opens the shared tools panel instead.
      await row.getByRole("button", { name: `Actions for ${name}` }).click();
      await page.getByRole("menuitem", { name: "View tools" }).click();
      const toolsPanel = page.locator(`[data-agent-id="mcp-tools-panel-${environmentId}"]`);
      await expect(toolsPanel).toContainText("run_script");
      await page.getByRole("button", { name: "Close" }).click();
      await row.getByRole("button", { name: `Actions for ${name}` }).click();
      await page.getByRole("menuitem", { name: "Delete" }).click();
      const dialog = page.getByRole("dialog");
      await expect(dialog.getByText(name)).toBeVisible();
      await dialog.getByRole("button", { name: "Delete" }).click();
      await expect(page.getByRole("link", { name })).toHaveCount(0);
      environmentId = null;
    } finally {
      if (environmentId)
        await client.admin.deleteExecutionEnvironment(environmentId).catch(() => {});
    }
  });

  test("Python and Node.js boxes with pip and npm lists, through the UI", async ({ page }) => {
    const client = adminApiClient();
    const name = `E2E Env langs ${Date.now()}`;
    let environmentId: string | null = null;
    try {
      await loginAsDevAdmin(page);
      await page.goto("/admin/tools/environments/new");
      await page.getByLabel("Display name", { exact: true }).fill(name);

      // Nothing is revealed until a box is checked.
      await expect(page.getByTestId("environment-python-section")).toHaveCount(0);
      await page.getByRole("checkbox", { name: "Python", exact: true }).check();
      await expect(page.getByTestId("environment-python-added")).toContainText(
        "python3, python3-venv"
      );
      await expect(page.getByTestId("environment-automatic-packages")).toContainText(
        "added for Python"
      );
      await page.getByRole("button", { name: "Add pip package" }).click();
      await page.getByLabel("pip package 1", { exact: true }).fill("pandas==2.2.3");
      await page.getByRole("checkbox", { name: "Node.js", exact: true }).check();
      await page.getByRole("button", { name: "Add npm package" }).click();
      await page.getByLabel("npm package 1", { exact: true }).fill("lodash@4.17.21");
      await expect(page.getByRole("switch", { name: "Allow install scripts" })).not.toBeChecked();

      // A bad entry is stopped on its row, before anything is sent.
      await page.getByLabel("npm package 1", { exact: true }).fill("lodash@https://evil/x.tgz");
      await page.getByRole("button", { name: "Create environment" }).click();
      await expect(page.getByText(/is not an npm package/)).toBeVisible();
      await expect(page).toHaveURL(/\/environments\/new$/);
      await page.getByLabel("npm package 1", { exact: true }).fill("lodash@4.17.21");

      await page.getByRole("button", { name: "Create environment" }).click();
      await expect(page).toHaveURL(/\/admin\/tools\/environments\/[0-9a-f-]{36}$/);
      environmentId = page.url().split("/").pop() ?? null;
      const stored = await client.admin.getExecutionEnvironment(environmentId as string);
      expect(stored).toMatchObject({
        python_enabled: true,
        node_enabled: true,
        pip_packages: ["pandas==2.2.3"],
        npm_packages: ["lodash@4.17.21"],
        allow_install_scripts: false,
      });

      // Unchecking Python (its list is not empty) asks first, then clears it.
      await page.getByRole("checkbox", { name: "Python", exact: true }).click();
      const dialog = page.getByRole("dialog");
      await expect(dialog).toContainText("clears the pip package list");
      await dialog.getByRole("button", { name: "Turn off Python" }).click();
      await expect(page.getByTestId("environment-python-section")).toHaveCount(0);
      await page.getByRole("button", { name: "Save" }).click();
      await expect(page.getByRole("button", { name: "Save" })).toBeDisabled();
      const edited = await client.admin.getExecutionEnvironment(environmentId as string);
      expect(edited).toMatchObject({
        python_enabled: false,
        pip_packages: [],
        node_enabled: true,
        npm_packages: ["lodash@4.17.21"],
      });
    } finally {
      if (environmentId)
        await client.admin.deleteExecutionEnvironment(environmentId).catch(() => {});
    }
  });

  test("the real server's refusal is the shape the form places by field path", async () => {
    // The form mirrors every definition rule, so the UI never sends a
    // definition the server refuses; vitest covers the placement. This
    // pins the contract that placement relies on against the REAL server:
    // its 422 is an object `{code, field, message}` that
    // `environmentRefusalOf` maps onto the matching input.
    const client = adminApiClient();
    const name = `E2E Env refusal ${Date.now()}`;
    let environmentId: string | null = null;
    try {
      const created = await client.admin.createExecutionEnvironment({ display_name: name });
      environmentId = created.id;
      const draft = {
        ...EMPTY_ENVIRONMENT_DRAFT(),
        displayName: name,
        tools: [{ ...newTool(), name: "exec", argv: [newToken("true")] }],
      };
      const refusal = await client.admin
        .patchExecutionEnvironment(created.id, environmentBodyOf(draft))
        .then(() => null)
        .catch((e: unknown) => e);
      expect(refusal).toMatchObject({
        status: 422,
        detail: { code: "tool_name_reserved", field: "tools[0].name" },
      });
      expect(Object.keys(environmentRefusalOf(refusal, draft) ?? {})).toEqual(["tools[0].name"]);
    } finally {
      if (environmentId)
        await client.admin.deleteExecutionEnvironment(environmentId).catch(() => {});
    }
  });
});
