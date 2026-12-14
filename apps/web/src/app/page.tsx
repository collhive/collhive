import { loadBranding } from "../lib/branding";
import ChatClient from "./ChatClient";

export default async function Page() {
  const result = await loadBranding();
  return (
    <ChatClient
      initialDisplayName={result.ok ? result.branding.displayName : "CollHive"}
      initialWelcomeMessage={result.ok ? result.branding.welcomeMessage : null}
    />
  );
}
