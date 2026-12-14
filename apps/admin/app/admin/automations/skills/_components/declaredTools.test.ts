/**
 * Unit tests for the skill editor's pure classification helpers.
 *
 * These exist specifically because the sociable component tests
 * (`SkillForm.test.tsx`) originally paired declared-override and inferred
 * values that AGREED with each other — which cannot distinguish
 * `resolveClassification` actually preferring the override from it simply
 * falling through to an inferred value that happened to match. Inverting
 * `classificationLabel`'s null-resolves-to-mutating fail-safe, or deleting
 * `resolveClassification`'s override-wins branch, left that suite green.
 * Every test below uses DISAGREEING inputs where that matters, so either
 * mutation fails here directly.
 */

import { describe, expect, it } from "vitest";
import {
  classificationLabel,
  declaredKey,
  effectiveMutating,
  parseDeclaredKey,
  resolveClassification,
} from "./declaredTools";

describe("declaredKey / parseDeclaredKey", () => {
  it("round-trips a (server, tool) pair", () => {
    const key = declaredKey("srv-1", "freebusy.query");
    expect(parseDeclaredKey(key)).toEqual({ mcpServerId: "srv-1", mcpTool: "freebusy.query" });
  });

  it("survives a tool name containing the separator character", () => {
    // mcp_tool is free text (backend/schemas/skills.py's DeclaredToolIn)
    // and could in principle contain "|" — only the mcp_server_id (a UUID)
    // is guaranteed not to.
    const key = declaredKey("srv-1", "a|b|c");
    expect(parseDeclaredKey(key)).toEqual({ mcpServerId: "srv-1", mcpTool: "a|b|c" });
  });
});

describe("resolveClassification — override wins over a DISAGREEING inferred value", () => {
  it("declared=true wins over inferred=false", () => {
    expect(resolveClassification(true, false)).toBe(true);
  });

  it("declared=false wins over inferred=true", () => {
    // This is the branch a mutant that "always falls through to inferred"
    // would break: inferred is true here, but the correct answer is false.
    expect(resolveClassification(false, true)).toBe(false);
  });

  it("falls through to the inferred value only when declared is null", () => {
    expect(resolveClassification(null, true)).toBe(true);
    expect(resolveClassification(null, false)).toBe(false);
  });

  it("falls through to the inferred value only when declared is undefined", () => {
    expect(resolveClassification(undefined, true)).toBe(true);
    expect(resolveClassification(undefined, false)).toBe(false);
  });

  it("is null when both declared and inferred are absent", () => {
    expect(resolveClassification(null, null)).toBeNull();
    expect(resolveClassification(undefined, undefined)).toBeNull();
    expect(resolveClassification(null, undefined)).toBeNull();
  });
});

describe("classificationLabel — fail-safe direction", () => {
  it("resolved=false reads 'read-only'", () => {
    expect(classificationLabel(false).label).toBe("read-only");
  });

  it("resolved=true reads 'mutating'", () => {
    expect(classificationLabel(true).label).toBe("mutating");
  });

  it("resolved=null (still-unresolved) reads 'mutating' — the fail-safe case a label-inverting mutant would flip", () => {
    expect(classificationLabel(null).label).toBe("mutating");
  });
});

describe("effectiveMutating — fail-safe across a declared set", () => {
  it("is read-only only when EVERY entry is explicitly mutating=false", () => {
    expect(effectiveMutating([{ mutating: false }, { mutating: false }])).toBe(false);
  });

  it("is mutating when any entry is explicitly mutating=true", () => {
    expect(effectiveMutating([{ mutating: false }, { mutating: true }])).toBe(true);
  });

  it("is mutating when any entry is unclassified (null) — fail-safe, not vacuously read-only", () => {
    expect(effectiveMutating([{ mutating: false }, { mutating: null }])).toBe(true);
  });

  it("is read-only for an empty set — a tool-less skill can never write", () => {
    expect(effectiveMutating([])).toBe(false);
  });
});
