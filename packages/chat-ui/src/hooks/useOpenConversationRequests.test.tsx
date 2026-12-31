/**
 * A tapped notification opens its conversation: from the address the page was opened on
 * (`?conversation=<id>`, taken out of the address afterwards) and from the service worker's
 * message to a page that was already open. Only well-formed ids count.
 */
import { renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  conversationFromSearch,
  OPEN_CONVERSATION_MESSAGE,
  useOpenConversationRequests,
} from "./useOpenConversationRequests";

const ID = "0b0f8e2e-3f55-4c1a-9a53-2f6d5f0e4c11";

class FakeServiceWorkerContainer extends EventTarget {}
let container: FakeServiceWorkerContainer;

beforeEach(() => {
  container = new FakeServiceWorkerContainer();
  Object.defineProperty(navigator, "serviceWorker", { value: container, configurable: true });
  window.history.replaceState(null, "", "/");
});
afterEach(() => {
  Reflect.deleteProperty(navigator, "serviceWorker");
  window.history.replaceState(null, "", "/");
});

function tell(data: unknown) {
  container.dispatchEvent(new MessageEvent("message", { data }));
}

describe("conversationFromSearch", () => {
  it("reads a well-formed id and ignores anything else", () => {
    expect(conversationFromSearch(`?conversation=${ID.toUpperCase()}`)).toBe(ID);
    expect(conversationFromSearch("?conversation=../../etc")).toBeNull();
    expect(conversationFromSearch("")).toBeNull();
  });
});

describe("useOpenConversationRequests", () => {
  it("opens the conversation named in the address, then takes it out of the address", () => {
    window.history.replaceState(null, "", `/?conversation=${ID}&x=1#top`);
    const open = vi.fn();
    renderHook(() => useOpenConversationRequests(open));
    expect(open).toHaveBeenCalledExactlyOnceWith(ID);
    expect(window.location.search).toBe("?x=1");
    expect(window.location.hash).toBe("#top");
  });

  it("opens nothing for an address without one", () => {
    const open = vi.fn();
    renderHook(() => useOpenConversationRequests(open));
    expect(open).not.toHaveBeenCalled();
  });

  it("opens the conversation the service worker names", () => {
    const open = vi.fn();
    renderHook(() => useOpenConversationRequests(open));
    tell({ type: OPEN_CONVERSATION_MESSAGE, conversationId: ID });
    expect(open).toHaveBeenCalledExactlyOnceWith(ID);
  });

  it("ignores other messages and malformed ids", () => {
    const open = vi.fn();
    renderHook(() => useOpenConversationRequests(open));
    tell({ type: "something-else", conversationId: ID });
    tell({ type: OPEN_CONVERSATION_MESSAGE, conversationId: "not-an-id" });
    tell({ type: OPEN_CONVERSATION_MESSAGE, conversationId: 7 });
    tell(null);
    expect(open).not.toHaveBeenCalled();
  });

  it("stops listening when the screen goes away", () => {
    const open = vi.fn();
    const { unmount } = renderHook(() => useOpenConversationRequests(open));
    unmount();
    tell({ type: OPEN_CONVERSATION_MESSAGE, conversationId: ID });
    expect(open).not.toHaveBeenCalled();
  });
});
