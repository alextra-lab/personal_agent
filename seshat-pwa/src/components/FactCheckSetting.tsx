/**
 * "Check facts on the internet" (FRE-2011): the setting of the user. On, only when the person asks, or off.
 *
 * It reads `GET /api/facts/settings`. With the server switch off (`enabled: false`, or 404) or on any failure, it
 * shows nothing.
 * A write that fails puts the old choice back and shows the reason.
 */

'use client';

import { useEffect, useState } from 'react';

import { getLookup, setLookup } from '@/lib/facts';
import type { Lookup } from '@/lib/facts';

const OPTIONS: { value: Lookup; label: string }[] = [
  { value: 'on', label: 'On' },
  { value: 'on_demand', label: 'Only when I ask' },
  { value: 'off', label: 'Off' },
];

export function FactCheckSetting() {
  const [value, setValue] = useState<Lookup | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    getLookup()
      .then((v) => {
        if (!cancelled && v.enabled) setValue(v.lookup);
      })
      .catch(() => {
        // Nothing shows when the switch is off or the answer fails.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (value === null) return null;

  const choose = (next: Lookup) => {
    const before = value;
    setError(null);
    setValue(next);
    setLookup(next)
      .then((saved) => setValue(saved))
      .catch((err: unknown) => {
        setValue(before);
        setError(err instanceof Error ? err.message : 'Could not save. Try again.');
      });
  };

  return (
    <section data-testid="fact-check-setting" aria-labelledby="fact-check-setting-title" className="space-y-2">
      <h2 id="fact-check-setting-title" className="text-sm font-semibold text-ink">
        Check facts on the internet
      </h2>
      <div role="radiogroup" aria-labelledby="fact-check-setting-title" className="flex flex-col gap-1.5">
        {OPTIONS.map((o) => (
          <label
            key={o.value}
            className="flex min-h-[44px] cursor-pointer items-center gap-3 rounded-lg border border-line bg-surface px-3 text-sm text-ink"
          >
            <input
              type="radio"
              name="fact-check-lookup"
              value={o.value}
              checked={value === o.value}
              onChange={() => choose(o.value)}
              className="h-4 w-4 accent-[rgb(var(--accent))]"
            />
            {o.label}
          </label>
        ))}
      </div>
      {error !== null && (
        <p role="alert" className="text-xs text-bad">
          {error}
        </p>
      )}
    </section>
  );
}
