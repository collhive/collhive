import { describe, expect, it } from "vitest";
import {
  completeEntries,
  entriesEqual,
  modelListProblem,
  modelSettingErrorOf,
  SETTING_RULE_TEXT,
} from "./modelList";

describe("modelList helpers", () => {
  it("completeEntries drops blank rows and keeps the order, chains included", () => {
    expect(
      completeEntries([{ chain_id: "c1" }, { model_id: "" }, { model_id: "m1" }, { chain_id: "" }])
    ).toEqual([{ chain_id: "c1" }, { model_id: "m1" }]);
  });

  it("entriesEqual ignores blank rows but not order", () => {
    expect(entriesEqual([{ model_id: "m1" }, { model_id: "" }], [{ model_id: "m1" }])).toBe(true);
    expect(
      entriesEqual(
        [{ model_id: "m1" }, { chain_id: "c1" }],
        [{ chain_id: "c1" }, { model_id: "m1" }]
      )
    ).toBe(false);
  });

  it("modelListProblem names the server's code for the first rule broken, in its order", () => {
    expect(modelListProblem([])).toBeNull();
    expect(modelListProblem([{ model_id: "" }])).toBeNull();
    // A required setting (a persona) needs a filled-in entry.
    expect(modelListProblem([], { required: true })).toBe("empty_list");
    expect(modelListProblem([{ model_id: "" }], { required: true })).toBe("empty_list");
    expect(modelListProblem([{ chain_id: "c1" }], { required: true })).toBeNull();
    expect(modelListProblem([{ model_id: "m2" }, { model_id: "m2" }])).toBe("duplicate_model");
    expect(modelListProblem([{ chain_id: "c1" }, { chain_id: "c1" }])).toBe("duplicate_chain");
    // A chain first is a valid list.
    expect(modelListProblem([{ chain_id: "c1" }, { model_id: "m1" }])).toBeNull();
  });

  it("every code has one wording", () => {
    expect(Object.keys(SETTING_RULE_TEXT).sort()).toEqual([
      "duplicate_chain",
      "duplicate_model",
      "empty_list",
      "unknown_chain",
      "unknown_model",
    ]);
  });

  it("modelSettingErrorOf reads a structured 422 by its code — never by its text", () => {
    const detail = { code: "duplicate_model", setting: "guard_models", message: "anything" };
    expect(modelSettingErrorOf({ status: 422, detail })).toEqual(detail);
    // The rule's sentence as a plain-text 422 is NOT a model-setting refusal.
    expect(
      modelSettingErrorOf({ status: 422, detail: SETTING_RULE_TEXT.duplicate_model })
    ).toBeNull();
    expect(modelSettingErrorOf({ status: 422, detail: "name must not be blank" })).toBeNull();
    expect(
      modelSettingErrorOf({ status: 422, detail: { code: "something_else", message: "x" } })
    ).toBeNull();
    // The earlier codes are gone with the rules.
    expect(
      modelSettingErrorOf({ status: 422, detail: { code: "needs_primary", message: "x" } })
    ).toBeNull();
    expect(modelSettingErrorOf({ status: 409, detail })).toBeNull();
    expect(modelSettingErrorOf(new Error("boom"))).toBeNull();
  });
});
