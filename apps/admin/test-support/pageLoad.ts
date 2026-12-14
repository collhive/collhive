import { configure, getConfig } from "@testing-library/react";

/**
 * FORCE_FETCH_DELAY_MS makes every mocked answer arrive late, to force the
 * slow load a loaded host produces.
 */
export function forceFetchDelay(response: Promise<Response>): Promise<Response> {
  const delay = Number(process.env.FORCE_FETCH_DELAY_MS ?? 0);
  return delay > 0
    ? response.then((r) => new Promise<Response>((ok) => setTimeout(() => ok(r), delay)))
    : response;
}

/**
 * The wait budget for the page's first load: the whole tree's cold import
 * plus three fetches, which starves past Testing Library's 1 s default on a
 * loaded host. Every `findBy`/`waitFor` still returns
 * the moment its element or state appears; this only bounds how long it may
 * take. Call from `beforeAll`; returns the restore for `afterAll`.
 */
export const PAGE_LOAD_TIMEOUT_MS = 10_000;
export function loadedPageBudget() {
  const previous = getConfig().asyncUtilTimeout;
  configure({ asyncUtilTimeout: PAGE_LOAD_TIMEOUT_MS });
  return () => configure({ asyncUtilTimeout: previous });
}
