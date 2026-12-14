import { BlueprintComposerPageInner } from "./BlueprintComposerPageInner";

export default async function BlueprintComposerPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return <BlueprintComposerPageInner blueprintId={id} />;
}
