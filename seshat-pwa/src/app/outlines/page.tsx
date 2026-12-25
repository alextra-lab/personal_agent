import { OutlinesView } from '@/components/OutlinesView';

export const metadata = { title: 'Outlines — Seshat' };

export default function OutlinesPage() {
  return (
    <main className="h-full overflow-y-auto">
      <OutlinesView />
    </main>
  );
}
