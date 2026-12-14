import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";
import { COMPONENT_TEST_TIMEOUT_MS, sharedPoolOptions } from "../../vitest.shared";

export default defineConfig({
  plugins: [react()],
  test: {
    ...sharedPoolOptions, // bound workers to avoid oversubscription under turbo
    environment: "jsdom",
    testTimeout: COMPONENT_TEST_TIMEOUT_MS, // load-sensitive full-tree tests
    globals: true,
    setupFiles: ["../../vitest.setup.ts"],
    include: ["**/*.{test,spec}.{ts,tsx}"],
    // E2e/*.spec.ts are Playwright specs (apps/web/e2e/) — vitest's own default *.spec.ts glob would
    // otherwise try to collect them and choke on `@playwright/test`'s
    // `test.describe` (mirrors apps/admin/vitest.config.ts's identical
    // exclude for its own e2e/).
    exclude: ["node_modules", ".next", "dist", "e2e/**"],
  },
});
