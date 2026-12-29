"use client";

import { ChatScreen, PlatformAdapterProvider, setMarkdownWorkerFactory } from "@collhive/chat-ui";
import { createMarkdownWorker } from "@collhive/chat-ui/src/markdownWorkerWeb";
import { webAdapter } from "../adapter";
import { signOut } from "../lib/signOut";

// Answers' Markdown is parsed in a Web Worker.
setMarkdownWorkerFactory(createMarkdownWorker);

interface Props {
  initialDisplayName?: string;
  initialWelcomeMessage?: string | null;
}

export default function ChatClient({ initialDisplayName, initialWelcomeMessage }: Props) {
  return (
    <PlatformAdapterProvider adapter={webAdapter}>
      <ChatScreen
        onSignOut={signOut}
        initialDisplayName={initialDisplayName}
        initialWelcomeMessage={initialWelcomeMessage}
      />
    </PlatformAdapterProvider>
  );
}
