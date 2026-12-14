import { describe, expect, it } from "vitest";
import { sourceFetchSummary, sourceFormErrors } from "./definitionSources";

const refusal = (field: string | null, message = "no") => ({
  status: 422,
  detail: { code: "x", field, message },
});

describe("sourceFormErrors", () => {
  it("places a refusal on the field it names", () => {
    expect(sourceFormErrors(refusal("display_name"), "f")).toEqual({ name: "no" });
    expect(sourceFormErrors(refusal("base_url"), "f")).toEqual({ url: "no" });
    expect(sourceFormErrors(refusal("token"), "f")).toEqual({ token: "no" });
    expect(sourceFormErrors(refusal(null), "f")).toEqual({ general: "no" });
  });

  it("reads a 409 as a taken name and anything else as the fallback", () => {
    expect(
      sourceFormErrors({ status: 409, detail: { code: "display_name_taken" } }, "f").name
    ).toMatch(/already exists/);
    expect(sourceFormErrors(new Error("boom"), "f")).toEqual({ general: "boom" });
    expect(sourceFormErrors({}, "fallback")).toEqual({ general: "fallback" });
  });
});

describe("sourceFetchSummary", () => {
  const base = {
    id: "s",
    display_name: "n",
    base_url: "u",
    enabled: true,
    has_token: false,
    created_at: "",
    updated_at: "",
  };
  it("says not fetched, the error, or the count", () => {
    expect(sourceFetchSummary(base)).toBe("Not fetched yet");
    expect(sourceFetchSummary({ ...base, fetch_error: "bad" })).toBe("bad");
    expect(sourceFetchSummary({ ...base, fetched_at: "t", definition_count: 1 })).toBe(
      "1 definition"
    );
    expect(sourceFetchSummary({ ...base, fetched_at: "t", definition_count: 3 })).toBe(
      "3 definitions"
    );
  });
});
