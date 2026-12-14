import SetupClient from "./SetupClient";

interface SetupPageProps {
  params: Promise<{ token: string }>;
}

export default async function SetupPage({ params }: SetupPageProps) {
  const { token } = await params;
  return <SetupClient token={token} />;
}
