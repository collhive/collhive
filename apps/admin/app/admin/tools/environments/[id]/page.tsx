import { EnvironmentEditPageInner } from "./EnvironmentEditPageInner";

export default async function EnvironmentEditPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  return <EnvironmentEditPageInner environmentId={id} />;
}
