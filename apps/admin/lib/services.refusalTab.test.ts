import { describe, expect, it } from "vitest";
import { serviceTabForRefusal } from "./services";

describe("serviceTabForRefusal", () => {
  it.each([
    ["oauth_client_id_required", "enabled", "auth"],
    ["auth_type_unsupported", null, "auth"],
    ["launch_package_required", "launch", "code"],
    ["launch_package_not_pinned", null, "code"],
    ["secret_name_invalid", null, "secrets"],
    ["allowlist_required", null, "network"],
    ["public_web_with_credential", null, "network"],
    ["pip_package_invalid", "pip_packages", "packages"],
    ["file_url_invalid", null, "packages"],
    ["source_invalid", "source", "code"],
    ["memory_out_of_range", "memory_mib", "settings"],
  ])("%s -> %s tab", (code, field, tab) => {
    expect(serviceTabForRefusal(code, field)?.tab).toBe(tab);
  });

  it("gives no link for no code, or an unmapped refusal on the enabled switch", () => {
    expect(serviceTabForRefusal(null, null)).toBeNull();
    expect(serviceTabForRefusal("something_else", "enabled")).toBeNull();
  });
});
