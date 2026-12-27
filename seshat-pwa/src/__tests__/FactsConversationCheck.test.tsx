/** FRE-2017: "Check this conversation" — the row of the menu and the button of the Facts page. */

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams('session=s1'),
  useRouter: () => ({ push: vi.fn() }),
}));

import { FactsNavLink } from '@/components/FactsNavLink';
import { FactsView } from '@/components/FactsView';
import { parseSessionFacts } from '@/lib/facts';
import type { OpenFacts } from '@/lib/facts';
import { installFake, item, makeFake } from './facts-fake-server';
import type { FakeFacts } from './facts-fake-server';

let fake: FakeFacts;
beforeEach(() => {
  fake = makeFake();
  installFake(fake);
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const OPEN: OpenFacts = { enabled: true, total: 0, counts: {}, sessions: [] };

describe('the row of the menu', () => {
  it('opens the Facts page of the open conversation, with a 44 px target', () => {
    render(<FactsNavLink open={OPEN} sessionId="s1" />);
    const row = screen.getByRole('link', { name: /Check this conversation/ });
    expect(row).toHaveAttribute('href', '/facts?session=s1');
    expect(row.className).toContain('min-h-[44px]');
  });

  it('is absent without a conversation, and with the switch off', () => {
    const { rerender } = render(<FactsNavLink open={OPEN} />);
    expect(screen.queryByRole('link', { name: /Check this conversation/ })).toBeNull();
    rerender(<FactsNavLink open={null} sessionId="s1" />);
    expect(screen.queryByRole('link', { name: /Check this conversation/ })).toBeNull();
  });
});

describe('the parse of the server answer', () => {
  it('reads the count, the highest cost and the progress, and survives their absence', () => {
    const facts = parseSessionFacts({
      enabled: true,
      lookup: 'on_demand',
      checks: [],
      unchecked: { count: 4, max_usd: 0.18 },
      run: { total: 4, done: 1, stopped: null, active: true },
    });
    expect(facts.unchecked).toEqual({ count: 4, maxUsd: 0.18 });
    expect(facts.run).toEqual({ total: 4, done: 1, stopped: null, active: true });
    const bare = parseSessionFacts({ enabled: true, lookup: 'on', checks: [] });
    expect(bare.unchecked).toBeNull();
    expect(bare.run).toBeNull();
  });
});

describe('the button of the Facts page', () => {
  it('shows the count and the highest cost of the server, then the progress, and the results appear', async () => {
    fake.lookup = 'on_demand';
    fake.unchecked = { count: 3, max_usd: 0.108 };
    render(<FactsView />);
    const box = await screen.findByTestId('facts-run');
    expect(box).toHaveTextContent('3 answers have no check');
    expect(box).toHaveTextContent('$0.11');
    const button = screen.getByRole('button', { name: 'Check this conversation' });
    expect(button.className).toContain('min-h-[44px]');
    fireEvent.click(button);
    await waitFor(() => expect(screen.getByTestId('facts-run')).toHaveTextContent(/\d of 3 answers checked/));
    expect(fake.calls.filter((c) => c.path === '/api/facts/conversation')).toHaveLength(1);
    expect(fake.calls.find((c) => c.path === '/api/facts/conversation')!.body).toEqual({ session_id: 's1' });
    // the button cannot start a second run while one goes
    expect(screen.queryByRole('button', { name: 'Check this conversation' })).toBeNull();
    fake.checks = [{ id: 'c1', message_id: 't1', state: 'done', items: [item('a')] }];
    await waitFor(() => expect(screen.getByText('Statement a')).toBeInTheDocument(), { timeout: 15_000 });
    await waitFor(() => expect(screen.queryByTestId('facts-run')).toBeNull(), { timeout: 15_000 });
  }, 30_000);

  it('says why a run stopped at the limit of the day, and keeps the count', async () => {
    fake.lookup = 'on_demand';
    fake.paused = 'daily_limit';
    fake.unchecked = { count: 5, max_usd: 0.18 };
    fake.run = { total: 8, done: 3, stopped: 'daily_limit', active: false };
    render(<FactsView />);
    const box = await screen.findByTestId('facts-run');
    expect(box).toHaveTextContent('5 answers are still unchecked');
    expect(box).toHaveTextContent('Tap again tomorrow');
    expect(screen.getByTestId('facts-paused')).toHaveTextContent('limit of the day');
    expect(screen.getByRole('button', { name: 'Check this conversation' })).toBeDisabled();
  });

  it('shows no button when the setting is off, when nothing is unchecked, and says what it must', async () => {
    fake.lookup = 'off';
    fake.unchecked = { count: 2, max_usd: 0.07 };
    const { unmount } = render(<FactsView />);
    await screen.findByTestId('facts-help');
    await screen.findByText(/off/i);
    expect(screen.queryByRole('button', { name: 'Check this conversation' })).toBeNull();
    unmount();
    fake.lookup = 'on_demand';
    fake.unchecked = { count: 0, max_usd: 0 };
    render(<FactsView />);
    await screen.findByTestId('facts-help');
    await waitFor(() => expect(fake.calls.length).toBeGreaterThan(1));
    expect(screen.queryByTestId('facts-run')).toBeNull();
  });

  it('shows the refusal of the server and keeps the button', async () => {
    fake.lookup = 'on_demand';
    fake.unchecked = { count: 2, max_usd: 0.07 };
    fake.conversationError = { status: 409, detail: { code: 'daily_limit', message: 'x' } };
    render(<FactsView />);
    fireEvent.click(await screen.findByRole('button', { name: 'Check this conversation' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('limit of the day');
    expect(screen.getByRole('button', { name: 'Check this conversation' })).toBeEnabled();
  });

  it('still offers the automatic check when the only checks have no item', async () => {
    fake.lookup = 'on_demand';
    fake.checks = [{ id: 'c1', message_id: 't1', state: 'done', items: [] }];
    render(<FactsView />);
    expect(await screen.findByTestId('facts-auto-offer')).toBeInTheDocument();
  });
});
