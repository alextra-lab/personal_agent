import { Suspense } from 'react';

import { FactsView } from '@/components/FactsView';

export const metadata = { title: 'Facts — Seshat' };

export default function FactsPage() {
  return (
    <main className="h-full overflow-y-auto">
      <Suspense fallback={null}>
        <FactsView />
      </Suspense>
    </main>
  );
}
