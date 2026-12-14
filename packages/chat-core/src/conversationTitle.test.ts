import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { CONVERSATION_TITLE_MAX_LENGTH, normalizeConversationTitle } from "./conversationTitle";

describe("conversation title", () => {
  it("matches the maxLength the server schema publishes", () => {
    const schema = JSON.parse(
      readFileSync(resolve(__dirname, "../../types/schema/openapi.json"), "utf8")
    );
    const title = schema.components.schemas.ConversationPatch.properties.title;
    const limits = (title.anyOf ?? [title]).map((s: { maxLength?: number }) => s.maxLength);
    expect(limits).toContain(CONVERSATION_TITLE_MAX_LENGTH);
  });

  it("trims, and refuses whitespace-only", () => {
    expect(normalizeConversationTitle("  Plan  ")).toBe("Plan");
    expect(normalizeConversationTitle(" \n\t ")).toBeNull();
    expect(normalizeConversationTitle("x".repeat(300))).toHaveLength(CONVERSATION_TITLE_MAX_LENGTH);
  });
});
