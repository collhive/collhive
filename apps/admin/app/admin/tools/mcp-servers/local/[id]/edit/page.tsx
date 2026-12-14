import { LocalServerEditPageInner } from "./LocalServerEditPageInner";

export default async function LocalServerEditPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  return <LocalServerEditPageInner localServerId={id} />;
}
