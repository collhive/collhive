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
    include: ["src/**/*.{test,spec}.{ts,tsx}", "__tests__/**/*.{test,spec}.{ts,tsx}"],
  },
});
