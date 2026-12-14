import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { AUTOMATION_NAME_MAX_LENGTH, normalizeAutomationName } from "./automationName";

describe("automation name", () => {
  it("matches the maxLength the server schema publishes", () => {
    const schema = JSON.parse(
      readFileSync(resolve(__dirname, "../../types/schema/openapi.json"), "utf8")
    );
    const name = schema.components.schemas.AutomationUpdate.properties.display_name;
    const limits = (name.anyOf ?? [name]).map((s: { maxLength?: number }) => s.maxLength);
    expect(limits).toContain(AUTOMATION_NAME_MAX_LENGTH);
  });

  it("trims, and refuses whitespace-only", () => {
    expect(normalizeAutomationName("  Weekly digest  ")).toBe("Weekly digest");
    expect(normalizeAutomationName(" \n\t ")).toBeNull();
    expect(normalizeAutomationName("x".repeat(300))).toHaveLength(AUTOMATION_NAME_MAX_LENGTH);
  });
});
