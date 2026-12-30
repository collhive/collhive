/** Below this width (px) the chat uses its phone layout: the sidebar starts folded, the run strip collapsed. */
export const NARROW_WINDOW_MAX_PX = 768;

export function isNarrowWindow(): boolean {
  return typeof window !== "undefined" && window.innerWidth < NARROW_WINDOW_MAX_PX;
}
