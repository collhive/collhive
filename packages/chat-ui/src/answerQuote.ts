/**
 * Select the words an Answer check issue quotes inside the rendered answer and scroll them
 * into view. The page's DOM is never changed: the words are selected with a `Range` over
 * the answer's text nodes (a quote may run across inline elements, so the text of every node is
 * joined and the match mapped back to its nodes). Returns whether the quote was found.
 */
export function highlightQuote(root: HTMLElement | null, quote: string): boolean {
  const wanted = quote.trim();
  if (!root || !wanted) return false;
  const nodes: Text[] = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) nodes.push(n as Text);
  const joined = nodes.map((n) => n.data).join("");
  const at = joined.indexOf(wanted);
  if (at < 0) return false;

  const locate = (offset: number, atEnd: boolean): [Text, number] | null => {
    let seen = 0;
    for (const node of nodes) {
      const end = seen + node.data.length;
      if (offset < end || (atEnd && offset === end)) return [node, offset - seen];
      seen = end;
    }
    return null;
  };
  const start = locate(at, false);
  const end = locate(at + wanted.length, true);
  if (!start || !end) return false;

  const range = document.createRange();
  range.setStart(start[0], start[1]);
  range.setEnd(end[0], end[1]);
  const selection = window.getSelection();
  selection?.removeAllRanges();
  selection?.addRange(range);
  start[0].parentElement?.scrollIntoView?.({ block: "center", behavior: "smooth" });
  return true;
}
