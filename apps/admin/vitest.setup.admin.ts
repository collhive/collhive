// Apps/admin-only test setup: the shared picker lists
// (`lib/sharedResource.ts` — every ModelSelect/ChainSelect on a page shares
// one fetch) are module-level, so they would otherwise carry one test's
// fetched data into the next test in the same file.
import { beforeEach } from "vitest";
import { resetSharedResourcesForTests } from "@/lib/sharedResource";

beforeEach(() => {
  resetSharedResourcesForTests();
});
