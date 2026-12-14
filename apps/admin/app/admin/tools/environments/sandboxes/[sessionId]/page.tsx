import { SandboxViewPageInner } from "./SandboxViewPageInner";

export default async function SandboxViewPage({
  params,
}: {
  params: Promise<{ sessionId: string }>;
}) {
  const { sessionId } = await params;
  return <SandboxViewPageInner sessionId={sessionId} />;
}
