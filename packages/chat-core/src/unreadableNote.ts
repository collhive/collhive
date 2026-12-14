/**
 * The quiet line that stands in for a stored message the server could not
 * decrypt. One copy for web, desktop and mobile; the server decides
 * (`MessageOut.unreadable`, with empty content), the client never derives it
 * and never treats it as the message's text.
 */
export const UNREADABLE_NOTE_TEXT = "This message can't be read.";
