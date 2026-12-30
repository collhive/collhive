import { afterEach, describe, expect, it } from "vitest";
import { highlightQuote } from "./answerQuote";

afterEach(() => {
  document.body.innerHTML = "";
  window.getSelection()?.removeAllRanges();
});

function mount(html: string): HTMLElement {
  const root = document.createElement("div");
  root.innerHTML = html;
  document.body.appendChild(root);
  return root;
}

describe("highlightQuote", () => {
  it("selects the quoted words in one text node", () => {
    const root = mount("<p>The capital of Australia is Sydney.</p>");
    expect(highlightQuote(root, "Sydney")).toBe(true);
    expect(window.getSelection()?.toString()).toBe("Sydney");
  });

  it("selects a quote that runs across inline elements", () => {
    const root = mount("<p>The capital is <strong>Syd</strong>ney, they say.</p>");
    expect(highlightQuote(root, "is Sydney,")).toBe(true);
    expect(window.getSelection()?.toString()).toBe("is Sydney,");
  });

  it("returns false and selects nothing for words that are not in the answer", () => {
    const root = mount("<p>Hello</p>");
    expect(highlightQuote(root, "Goodbye")).toBe(false);
    expect(highlightQuote(root, "  ")).toBe(false);
    expect(highlightQuote(null, "Hello")).toBe(false);
    expect(window.getSelection()?.toString()).toBe("");
  });

  it("leaves the DOM as it was", () => {
    const root = mount("<p>The <em>quick</em> fox</p>");
    const before = root.innerHTML;
    highlightQuote(root, "quick fox");
    expect(root.innerHTML).toBe(before);
  });
});
