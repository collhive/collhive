/**
 * The quiet line under a turn the employee stopped while a call ran in a workspace sandbox with
 * background processes (a headless browser, a local database): the runner restarted them, so
 * what they held in memory (sign-ins, open pages) is gone. One copy for every surface; the
 * server decides (`error` / `response` frame, `MessageRetryOut.workspace_daemons_restarted`), the
 * client never derives it.
 */
export const WORKSPACE_DAEMONS_RESTARTED_NOTE_TEXT =
  "Workspace background processes were restarted.";
