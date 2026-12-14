import { joinContinuation } from "./retry";
import type { Turn } from "./types";

/**
 * The text a turn this client FOLLOWS (a reload, a second tab or
 * device: `Turn.attached`) has taken from the server, in code points.
 *
 * The server tells where every `text_chunk` frame starts (`offset`, code points
 * since the turn began or its last `stream_reset`), and a `turn_state` frame
 * says the text the turn had written when this client attached (`text`). A
 * chunk is appended when it continues what the turn has; one that starts
 * further on is held until the text reaches it (chunks and the snapshot can
 * arrive in either order); one the snapshot already covers is dropped; one that
 * straddles the end of what the turn has (the bus merges neighbouring chunks)
 * adds only its new tail.
 *
 * A turn this client started itself is not attached: its chunks always
 * continue its text, and anything else is dropped, as before.
 */

/** A chunk that starts past the end of the text the turn has. */
export interface HeldChunk {
  offset: number;
  content: string;
}

/** The most chunks held for one turn; past it they are dropped (the answer then shows whole at the end). */
const MAX_HELD_CHUNKS = 2000;

function points(text: string): string[] {
  return [...text];
}

function appendText(t: Turn, text: string): Turn {
  const seen = t.streamedChars ?? 0;
  return {
    ...t,
    streamedChars: seen + points(text).length,
    // A Continue's first chunk joins the answer it continues by the server's
    // rule (`joinContinuation`); the closing `response` frame then carries the
    // stored text.
    responseText:
      t.continuing && t.responseText === t.continuing.base
        ? joinContinuation(t.responseText, text)
        : t.responseText + text,
  };
}

/** Append every held chunk the text now reaches, dropping the ones it covers. */
function drain(t: Turn): Turn {
  let turn = t;
  for (;;) {
    const held = turn.heldChunks;
    if (!held || held.length === 0) {
      return held ? { ...turn, heldChunks: undefined } : turn;
    }
    const seen = turn.streamedChars ?? 0;
    const next = held.find((h) => h.offset <= seen && h.offset + points(h.content).length > seen);
    // What stays: everything the text has not passed yet (the chunk being taken goes).
    const rest = held.filter((h) => h !== next && h.offset + points(h.content).length > seen);
    if (!next) {
      return { ...turn, heldChunks: rest.length > 0 ? rest : undefined };
    }
    turn = appendText(
      { ...turn, heldChunks: rest.length > 0 ? rest : undefined },
      points(next.content)
        .slice(seen - next.offset)
        .join("")
    );
  }
}

/**
 * Take a `text_chunk` frame's content into *t*. `offset` is the frame's
 * (null on an older server, which sends none: the chunk is appended).
 */
export function takeChunk(t: Turn, offset: number | null, content: string): Turn {
  if (!content) return t;
  if (offset === null) return appendText(t, content);
  const seen = t.streamedChars ?? 0;
  const length = points(content).length;
  if (offset === seen) return drain(appendText(t, content));
  if (offset < seen) {
    // Covered by what the turn has - or only partly (a merged chunk): the tail.
    if (!t.attached || offset + length <= seen) return t;
    return drain(
      appendText(
        t,
        points(content)
          .slice(seen - offset)
          .join("")
      )
    );
  }
  // Starts past the end: a follower holds it until the text reaches it.
  if (!t.attached) return t;
  const held = t.heldChunks ?? [];
  if (held.length >= MAX_HELD_CHUNKS) return { ...t, heldChunks: undefined };
  return { ...t, heldChunks: [...held, { offset, content }] };
}

/**
 * Take the text the server says the turn had written when this client attached
 * (`turn_state.text`). Applied only to a followed turn, and only when it is
 * ahead of what the turn has - the same state frame is sent again as the turn
 * goes on, and a later one must never shorten the text on screen.
 */
export function takeSnapshot(t: Turn, text: string): Turn {
  if (!t.attached) return t;
  const length = points(text).length;
  if (length <= (t.streamedChars ?? 0)) return t;
  return drain({
    ...t,
    streamedChars: length,
    responseText: t.continuing ? joinContinuation(t.continuing.base, text) : text,
  });
}
