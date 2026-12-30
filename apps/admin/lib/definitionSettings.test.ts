import type { SettingView } from "@collhive/types";
import { describe, expect, it } from "vitest";
import {
  buildPatch,
  defaultText,
  draftError,
  draftOf,
  isEdited,
  listItems,
  stateText,
} from "./definitionSettings";

function setting(declaration: Record<string, unknown>, extra: Partial<SettingView> = {}) {
  return { declaration, value: declaration.default, changed: false, ...extra } as SettingView;
}

const RETRIES = setting({
  name: "RETRIES",
  label: "Retries",
  type: "integer",
  default: 3,
  min: 1,
  max: 10,
});
const HOSTS = setting({
  name: "HOSTS",
  label: "Hosts",
  type: "list",
  default: ["a"],
  max_items: 2,
  max_length: 5,
});
const SECRET = setting({ name: "KEY", label: "Key", type: "secret" }, { is_set: true });

describe("definition settings helpers", () => {
  it("starts a draft from the value, a list one item per line", () => {
    expect(draftOf(RETRIES)).toBe("3");
    expect(draftOf(HOSTS)).toBe("a");
  });

  it("names the limit a value breaks", () => {
    expect(draftError(RETRIES, "0")).toBe("Retries must be at least 1.");
    expect(draftError(RETRIES, "11")).toBe("Retries must be at most 10.");
    expect(draftError(RETRIES, "2.5")).toBe("Retries must be a whole number.");
    expect(draftError(RETRIES, "5")).toBeUndefined();
    expect(draftError(HOSTS, "a\nb\nc")).toBe("Hosts takes at most 2 items.");
    expect(draftError(HOSTS, "toolong")).toBe("An item of Hosts is at most 5 characters.");
  });

  it("drops blank list lines", () => {
    expect(listItems(" a \n\n b\n")).toEqual(["a", "b"]);
  });

  it("builds a patch of the edited ordinary settings only", () => {
    expect(isEdited(RETRIES, "3")).toBe(false);
    expect(buildPatch([RETRIES, HOSTS, SECRET], { RETRIES: "4", HOSTS: "a", KEY: "x" })).toEqual({
      RETRIES: 4,
    });
  });

  it("words the state and the default", () => {
    expect(stateText(RETRIES)).toBe("Default");
    expect(stateText({ ...RETRIES, changed: true })).toBe("Changed from the default");
    expect(stateText(SECRET)).toBe("Set");
    expect(defaultText(HOSTS.declaration)).toBe("a");
  });
});
