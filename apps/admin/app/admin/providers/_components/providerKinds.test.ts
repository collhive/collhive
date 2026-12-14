/**
 * `kindFromName` must be exactly migration 0113's backfill rule — the same name table as `test_llm_providers_kind_migration_
 * backfills_from_the_name` in backend/tests/contracts/test_migrations_part7.py —
 * and `discoveryUrlFor` the backend's `default_discovery_url`.
 * Pure functions: no seams.
 */
import { describe, expect, it } from "vitest";
import { discoveryUrlFor, kindFromName } from "./providerKinds";
import { PROVIDER_KINDS_FIXTURE } from "./providerKinds.fixture";

describe("kindFromName", () => {
  it.each([
    ["anthropic", "anthropic"],
    ["Anthropic", "anthropic"],
    ["ANTHROPIC", "anthropic"],
    ["Anthropic (prod)", "openai_compatible"],
    [" anthropic", "openai_compatible"],
    ["google", "google"],
    ["Google Vertex", "google"],
    ["my-GOOGLE-proxy", "google"],
    ["gemini", "google"],
    ["Gemini", "google"],
    ["gemini-proxy", "openai_compatible"],
    ["OpenAI", "openai_compatible"],
    ["e2e-mock-llm", "openai_compatible"],
    ["", "openai_compatible"],
  ])("%j -> %s", (name, kind) => {
    expect(kindFromName(name)).toBe(kind);
  });
});

describe("discoveryUrlFor", () => {
  const info = (kind: string) => PROVIDER_KINDS_FIXTURE.find((k) => k.kind === kind);

  it("appends the kind's discovery path, ignoring a trailing slash and surrounding space", () => {
    expect(discoveryUrlFor(info("anthropic"), " https://api.anthropic.com/ ")).toBe(
      "https://api.anthropic.com/v1/models"
    );
    expect(discoveryUrlFor(info("openai"), "https://api.openai.com/v1")).toBe(
      "https://api.openai.com/v1/models"
    );
    expect(discoveryUrlFor(info("groq"), "https://api.groq.com")).toBe(
      "https://api.groq.com/openai/v1/models"
    );
  });

  it("is null with no Base URL, no kind, or a kind without a default listing", () => {
    expect(discoveryUrlFor(info("anthropic"), "  ")).toBeNull();
    expect(discoveryUrlFor(undefined, "https://x.example")).toBeNull();
    expect(discoveryUrlFor(info("huggingface"), "https://endpoint.example")).toBeNull();
  });
});
