/** FRE-2011: the Facts page, against a fake server. */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

let search = 'session=s1';
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(search),
  useRouter: () => ({ push: vi.fn() }),
}));

import { FactsView, HELP_LINE } from '@/components/FactsView';
import { installFake, item, makeFake } from './facts-fake-server';
import type { FakeFacts } from './facts-fake-server';

let fake: FakeFacts;
beforeEach(() => {
  search = 'session=s1';
  fake = makeFake();
  installFake(fake);
});
afterEach(() => {
  vi.unstubAllGlobals();
});

function seed() {
  fake.checks = [
    {
      id: 'c1',
      message_id: 't1',
      state: 'done',
      items: [
        item('a', { statement: 'The permit', quote: '10 years', found: '20 years', main: true }),
        item('b', { statement: 'The workers', verdict: 'values_differ', quote: '300', found: '150 to 300' }),
        item('c', { statement: 'Hard to say', verdict: 'unclear' }),
        item('d', { statement: 'No page found', verdict: 'no_source' }),
        item('e', { statement: 'The city', verdict: 'confirmed' }),
      ],
    },
  ];
}

describe('FactsView — one conversation', () => {
  it('says once that this is a help, and lists open items as cards, the rest folded', async () => {
    seed();
    render(<FactsView />);
    await screen.findByText('The permit');
    expect(screen.getAllByText(HELP_LINE)).toHaveLength(1);
    expect(screen.getAllByTestId('fact-card')).toHaveLength(2);
    expect(screen.getByTestId('facts-summary')).toHaveTextContent('2 to review. 1 other fact is confirmed.');
    const unsure = screen.getByTestId('facts-unsure');
    expect(unsure.tagName).toBe('DETAILS');
    expect(unsure).not.toHaveAttribute('open');
    expect(within(unsure).getByText(/Hard to say/)).toBeInTheDocument();
    expect(within(unsure).getByText(/No page found/)).toBeInTheDocument();
  });

  it('Correct it writes the decision with the found value, shows the result, and Undo reopens the card', async () => {
    seed();
    render(<FactsView />);
    await screen.findByText('The permit');
    fireEvent.click(screen.getAllByRole('button', { name: 'Correct it' })[0]);
    await screen.findByText('Corrected: 20 years');
    const post = fake.calls.find((c) => c.method === 'POST')!;
    expect(post.path).toBe('/api/facts/items/a/decision');
    expect(post.body).toEqual({ decision: 'corrected', correction: '20 years' });
    expect(screen.getByTestId('facts-summary')).toHaveTextContent('1 to review.');
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(screen.getAllByTestId('fact-card').every((c) => c.dataset.state === 'open')).toBe(true));
    expect(fake.calls.filter((c) => c.method === 'POST').pop()!.body).toEqual({ decision: 'open' });
  });

  it('says nothing left to review when every card is decided', async () => {
    fake.checks = [{ id: 'c1', message_id: 't1', state: 'done', items: [item('a')] }];
    render(<FactsView />);
    await screen.findByText('Statement a');
    fireEvent.click(screen.getByRole('button', { name: 'Keep as it is' }));
    await screen.findByText(/Kept:/);
    expect(screen.getByTestId('facts-summary')).toHaveTextContent('Nothing left to review.');
  });

  it('says that the facts check is off when the server answers 404', async () => {
    fake.enabled = false;
    render(<FactsView />);
    expect(await screen.findByText('The facts check is off.')).toBeInTheDocument();
  });

  it('shows the pause text of the server', async () => {
    seed();
    const real = globalThis.fetch;
    vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await real(input, init);
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/api/facts?session_id=')) {
        const body = (await res.json()) as object;
        return new Response(JSON.stringify({ ...body, paused: 'The limit of the day is reached.' }), { status: 200 });
      }
      return res;
    });
    render(<FactsView />);
    expect(await screen.findByTestId('facts-paused')).toHaveTextContent('The limit of the day is reached.');
  });
});

describe('FactsView — all conversations', () => {
  it('lists the open items of all conversations with the conversation of each', async () => {
    search = '';
    fake.open = [
      { ...item('a', { statement: 'The permit' }), session_id: 's1', session_title: 'The Eiffel Tower', message_id: 't1' },
      { ...item('b', { statement: 'The moon' }), session_id: 's2', session_title: 'The first moon landings', message_id: 't2' },
    ];
    render(<FactsView />);
    await screen.findByText('The permit');
    expect(fake.calls[0].path).toBe('/api/facts/open');
    expect(screen.getByRole('link', { name: 'The Eiffel Tower' })).toHaveAttribute('href', '/c/s1');
    expect(screen.getByRole('link', { name: 'The first moon landings' })).toHaveAttribute('href', '/c/s2');
    expect(screen.getByText('All conversations')).toBeInTheDocument();
  });
});
