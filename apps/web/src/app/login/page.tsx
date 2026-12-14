import { loadBranding } from "../../lib/branding";
import BackendUnavailable from "./BackendUnavailable";
import LoginClient from "./LoginClient";

interface SearchParams {
  error?: string;
}

interface LoginPageProps {
  searchParams: Promise<SearchParams>;
}

function resolveErrorMessage(error: string | undefined): string | null {
  if (!error) return null;
  if (error === "oidc_not_configured") {
    return "SSO isn’t configured for this workspace yet — an admin can set it under Branding → Identity Provider.";
  }
  if (error === "oidc_unavailable") {
    return "SSO is temporarily unavailable — please try again in a moment or contact your administrator.";
  }
  return "An error occurred during sign-in. Please try again.";
}

export default async function LoginPage({ searchParams }: LoginPageProps) {
  const result = await loadBranding();

  if (!result.ok) {
    return <BackendUnavailable />;
  }

  const { branding } = result;
  const params = await searchParams;
  const errorMessage = resolveErrorMessage(params.error);

  return (
    <LoginClient
      appDisplayName={branding.displayName}
      devEnabled={branding.devAuthEnabled}
      error={errorMessage}
      authSources={branding.authSources}
      oidcConfigured={branding.oidcConfigured}
    />
  );
}
