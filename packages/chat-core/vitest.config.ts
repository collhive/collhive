import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";
import { sharedPoolOptions } from "../../vitest.shared";

export default defineConfig({
  plugins: [react()],
  test: {
    ...sharedPoolOptions, // bound workers to avoid oversubscription under turbo
    environment: "jsdom",
    globals: true,
    setupFiles: ["../../vitest.setup.ts"],
    include: ["src/**/*.{test,spec}.{ts,tsx}", "__tests__/**/*.{test,spec}.{ts,tsx}"],
  },
});
