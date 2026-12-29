import { clearAppCaches } from "@collhive/brand/pwa";

/**
 * Signs the employee out of the chat: clears every cache the installed app's service worker
 * made (it keeps nothing of the user's, but nothing is left behind), ends the server session
 * (the cookie goes server-side), then follows the identity provider's end-session URL if the
 * backend names one, else lands on /signed-out. The worker stays registered. Runs for an
 * explicit sign-out and for an expired session alike.
 */
export async function signOut(): Promise<void> {
  await clearAppCaches();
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
