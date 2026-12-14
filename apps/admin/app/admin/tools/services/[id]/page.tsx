import { ServiceEditPageInner } from "./ServiceEditPageInner";

export default async function ServiceEditPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  return <ServiceEditPageInner serviceId={id} />;
}
