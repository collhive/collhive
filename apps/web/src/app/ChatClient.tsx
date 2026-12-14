"use client";

import { ChatScreen, PlatformAdapterProvider, setMarkdownWorkerFactory } from "@collhive/chat-ui";
import { createMarkdownWorker } from "@collhive/chat-ui/src/markdownWorkerWeb";
import { webAdapter } from "../adapter";

// Answers' Markdown is parsed in a Web Worker.
setMarkdownWorkerFactory(createMarkdownWorker);

interface Props {
  initialDisplayName?: string;
  initialWelcomeMessage?: string | null;
}

async function handleSignOut() {
  try {
    const resp = await fetch("/api/auth/web/logout", { method: "POST", credentials: "include" });
    if (resp.ok) {
      const data = (await resp.json()) as { idp_logout_url?: string | null };
      if (data.idp_logout_url) {
        // Redirect to IdP end-session endpoint; the IdP will bounce back to /signed-out.
        window.location.href = data.idp_logout_url;
        return;
      }
    }
  } catch {
    // best-effort — fall through to signed-out page
  }
  window.location.href = "/signed-out";
}

export default function ChatClient({ initialDisplayName, initialWelcomeMessage }: Props) {
  return (
    <PlatformAdapterProvider adapter={webAdapter}>
      <ChatScreen
        onSignOut={handleSignOut}
        initialDisplayName={initialDisplayName}
        initialWelcomeMessage={initialWelcomeMessage}
      />
    </PlatformAdapterProvider>
  );
}
