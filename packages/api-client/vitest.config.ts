import { defineConfig } from "vitest/config";
import { sharedPoolOptions } from "../../vitest.shared";

export default defineConfig({
  test: {
    ...sharedPoolOptions, // bound workers to avoid oversubscription under turbo
    environment: "node",
    globals: true,
    setupFiles: ["../../vitest.setup.ts"],
    include: ["src/**/*.{test,spec}.{ts,tsx}", "__tests__/**/*.{test,spec}.{ts,tsx}"],
  },
});
