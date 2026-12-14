import {
  type AttachableFile,
  type ChatEngineOpts,
  NO_SANDBOX_FILES,
  type SandboxFilePolicy,
  useChatEngine,
} from "@collhive/chat-core";
import type React from "react";
import { useRef, useState } from "react";
import { useStickToBottom } from "./useStickToBottom";

export function useChatSession(onSignOut: () => void | Promise<void>, opts?: ChatEngineOpts) {
  const engine = useChatEngine(onSignOut, opts);

  // DOM touchpoint 1: the thread scroller follows the end while the reader is
  // there - see useStickToBottom.
  const stick = useStickToBottom(engine.turns);

  // DOM touchpoint 2: textarea ref for focus management
  const inputRef = useRef<HTMLTextAreaElement>(null);

  // Inline validation error message for attachments
  const [attachmentError, setAttachmentError] = useState<string | null>(null);

  /**
   * Add files to the composer; each is uploaded at once.
   * `policy` is what the open conversation (or the personas about to start
   * one) accept, from the server's flags: any type up to its cap when an
   * environment persona is in play, else the model-readable list.
   */
  function addFiles(files: FileList | File[], policy: SandboxFilePolicy = NO_SANDBOX_FILES) {
    const batch: AttachableFile[] = Array.from(files).map((f) => ({
      blob: f,
      name: f.name,
      type: f.type,
      size: f.size,
    }));
    setAttachmentError(engine.attachFiles(batch, policy));
  }

  // Wrap handleSend to focus the input after sending (preserves original behavior)
  function handleSend() {
    stick.markSend();
    engine.handleSend();
    setAttachmentError(null);
    inputRef.current?.focus();
  }

  // The save-as chip's click sends a message: follow it to the end like a send.
  function acceptSaveAs(turnId: string) {
    stick.markSend();
    engine.acceptSaveAs(turnId);
  }

  // DOM touchpoint 3: keyboard shortcut — Enter submits, Shift+Enter adds newline
  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  }

  return {
    ...engine,
    handleSend,
    acceptSaveAs,
    stick,
    inputRef,
    handleKeyDown,
    addFiles,
    attachmentError,
    setAttachmentError,
  } as const;
}

export type { ConsentStatus, Turn } from "@collhive/chat-core";
