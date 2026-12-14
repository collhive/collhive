import { describe, expect, it } from "vitest";
import { describeToolConfirm, toolConfirmMoreText, toolConfirmValue } from "./toolConfirm";

describe("tool confirm copy", () => {
  it("describes each outcome of the trace row", () => {
    const row = (outcome: string) => describeToolConfirm({ tool: "transfer", outcome } as never);
    expect(row("approved")).toBe("Tool approved: transfer");
    expect(row("approved_dont_ask_again")).toBe("Tool approved, won't ask again: transfer");
    expect(row("declined")).toBe("Tool declined: transfer");
    expect(row("expired")).toBe("Tool request expired: transfer");
    expect(row("stopped")).toBe("Tool request stopped: transfer");
    expect(row("not_preapproved")).toBe("Tool not approved for this automation step: transfer");
    expect(describeToolConfirm(null)).toBe("Tool asked before running: a tool");
  });

  it("says how many arguments are left out", () => {
    expect(toolConfirmMoreText(1)).toBe("1 more argument not shown");
    expect(toolConfirmMoreText(3)).toBe("3 more arguments not shown");
  });

  it("ends a shortened value with an ellipsis", () => {
    expect(toolConfirmValue("abc", true)).toBe("abc…");
    expect(toolConfirmValue("abc", false)).toBe("abc");
  });
});
