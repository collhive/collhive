import path from "node:path";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";
import { COMPONENT_TEST_TIMEOUT_MS, sharedPoolOptions } from "../../vitest.shared";

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "."),
    },
  },
  test: {
    ...sharedPoolOptions, // bound workers to avoid oversubscription under turbo
    environment: "jsdom",
    testTimeout: COMPONENT_TEST_TIMEOUT_MS, // load-sensitive full-tree tests
    globals: true,
    setupFiles: ["../../vitest.setup.ts", "./vitest.setup.admin.ts"],
    include: ["**/*.{test,spec}.{ts,tsx}"],
    // E2e/*.spec.ts are Playwright specs (apps/admin/e2e/) —
    // vitest's own default *.spec.ts glob would otherwise try to collect them
    // and choke on `@playwright/test`'s `test.describe`.
    exclude: ["node_modules", ".next", "dist", "e2e/**"],
  },
});
