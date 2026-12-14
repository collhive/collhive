import { describe, expect, it } from "vitest";
import { describeModelCut, describeToolResult, describeToolResultCompacted } from "./toolResultCut";

describe("describeToolResult", () => {
  it("says nothing extra for a result sent whole", () => {
    expect(describeToolResult({})).toBe("Tool result received");
    expect(describeToolResult(null)).toBe("Tool result received");
    expect(describeToolResult({ model_cut: null })).toBe("Tool result received");
  });

  it("notes the sent and full sizes in KB", () => {
    expect(
      describeToolResult({ model_cut: { call: "c1", sent_chars: 16384, full_chars: 1048576 } })
    ).toBe("Tool result received — sent to the model cut to 16.0 KB of 1024.0 KB");
  });

  it("ignores a marker without sizes", () => {
    expect(describeModelCut({ call: "c1" })).toBeNull();
  });
});

describe("describeToolResultCompacted", () => {
  it("names the tool and the size, and says it was already read", () => {
    expect(
      describeToolResultCompacted({ tool: "inspect.py", full_chars: 12288, sent_chars: 12288 })
    ).toBe("Compacted the output of `inspect.py` (12.0 KB, already read)");
  });

  it("still reads on a row without a name or a size", () => {
    expect(describeToolResultCompacted({})).toBe("Compacted the output (already read)");
    expect(describeToolResultCompacted(null)).toBe("Compacted the output (already read)");
  });
});
