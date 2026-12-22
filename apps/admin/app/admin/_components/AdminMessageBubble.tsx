"use client";

import type { ConsentStatus, Turn } from "@collhive/chat-ui";
import { MessageBubble } from "@collhive/chat-ui";
import type { AdminFileChip, AdminTurn } from "../_lib/adminTurn";
import { ActionChip } from "./ActionChip";
import { ConfirmPrompt } from "./ConfirmPrompt";
import { FileChip } from "./FileChip";

// eslint-disable-next-line @typescript-eslint/no-unused-vars
const noopConsent = (_: ConsentStatus) => {};

interface Props {
  turn: AdminTurn;
  detailedView: boolean;
  debugView?: boolean;
  onRespondConfirm?: (turnId: string, requestId: string, approved: boolean) => void;
  /** Save a file of the conversation (an attached one, or one a tool produced). */
  onDownloadFile?: (file: AdminFileChip) => void;
}

export function AdminMessageBubble({
  turn,
  detailedView,
  debugView,
  onRespondConfirm,
  onDownloadFile,
}: Props) {
  const baseTurn: Turn = {
    id: turn.id,
    userText: turn.userText,
    responseText: turn.responseText,
    traceEvents: turn.traceEvents.map((e) => ({ ...e, payload: e.payload ?? {} })),
    errorDetail: turn.errorDetail ?? null,
    status: turn.status,
    cutOff: turn.cutOff,
    cutOffReason: turn.cutOffReason,
    persona: null,
    consentState: null,
    credentialState: null,
  };

  const visibleActions = turn.actions;

  const chips = (files: AdminFileChip[]) =>
    files.map((f) => (
      <li key={f.id} className="min-w-0">
        <FileChip
          name={f.name}
          size={f.size}
          state={f.expired ? "expired" : undefined}
          onDownload={onDownloadFile ? () => onDownloadFile(f) : undefined}
        />
      </li>
    ));

  return (
    <div>
      {turn.userFiles && turn.userFiles.length > 0 && (
        <ul aria-label="Attached files" className="mb-1 flex flex-wrap justify-end gap-1 list-none">
          {chips(turn.userFiles)}
        </ul>
      )}
      <MessageBubble
        turn={baseTurn}
        detailedView={detailedView}
        debugView={debugView}
        appDisplayName="Studio Assistant"
        popupCount={0}
        onInlineConnect={noopConsent}
      />
      {turn.files && turn.files.length > 0 && (
        <ul aria-label="Files from the assistant" className="mt-1.5 flex flex-wrap gap-1 list-none">
          {chips(turn.files)}
        </ul>
      )}
      {visibleActions && visibleActions.length > 0 && (
        <div className="mt-1.5 flex flex-wrap gap-1">
          {visibleActions.map((a) => (
            <ActionChip key={a.action_type ?? "unknown"} action={a} />
          ))}
        </div>
      )}
      {turn.pendingConfirm && (
        <ConfirmPrompt
          pending={turn.pendingConfirm}
          onApprove={() => {
            const req = turn.pendingConfirm;
            if (req) onRespondConfirm?.(turn.id, req.requestId, true);
          }}
          onDecline={() => {
            const req = turn.pendingConfirm;
            if (req) onRespondConfirm?.(turn.id, req.requestId, false);
          }}
        />
      )}
    </div>
  );
}
