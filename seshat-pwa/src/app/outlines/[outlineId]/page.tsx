import { OutlineView } from '@/components/OutlineView';

export const metadata = { title: 'Outline — Seshat' };

interface Props {
  params: Promise<{ outlineId: string }>;
}

export default async function OutlinePage({ params }: Props) {
  const { outlineId } = await params;
  return (
    <main className="h-full overflow-y-auto">
      <OutlineView outlineId={outlineId} />
    </main>
  );
}
