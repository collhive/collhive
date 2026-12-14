import userEvent from "@testing-library/user-event";

/**
 * `userEvent` without the per-action macrotask pause (`delay: null`).
 *
 * The default `delay: 0` awaits a real `setTimeout` between every keystroke
 * and pointer action. Under CPU contention (the pre-push hook runs turbo
 * packages concurrently) each of those turns waits for a
 * starved event loop, so a test that types a few dozen characters blows
 * its 5 s budget while doing no more work. React still flushes inside
 * `act`; nothing here depends on the pause.
 *
 * Each call gets a fresh instance, matching the direct `userEvent.click(...)`
 * API this stands in for.
 */
export const instantUserEvent = {
  click: (...args: Parameters<ReturnType<typeof userEvent.setup>["click"]>) =>
    userEvent.setup({ delay: null }).click(...args),
  type: (...args: Parameters<ReturnType<typeof userEvent.setup>["type"]>) =>
    userEvent.setup({ delay: null }).type(...args),
  clear: (...args: Parameters<ReturnType<typeof userEvent.setup>["clear"]>) =>
    userEvent.setup({ delay: null }).clear(...args),
  selectOptions: (...args: Parameters<ReturnType<typeof userEvent.setup>["selectOptions"]>) =>
    userEvent.setup({ delay: null }).selectOptions(...args),
};
