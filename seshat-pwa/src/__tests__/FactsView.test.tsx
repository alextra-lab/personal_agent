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

  it('says how far the rounds are, and that a stopped check did not reach the end (FRE-2031)', async () => {
    fake.checks = [{ id: 'c1', message_id: 't1', state: 'running', pending: 6, items: [item('a', { verdict: 'confirmed' }), item('b'), item('c', { verdict: 'unclear' })] }];
    const { unmount } = render(<FactsView />);
    expect(await screen.findByTestId('facts-progress')).toHaveTextContent('3 of 9 facts checked.');
    expect(screen.getAllByTestId('fact-card')).toHaveLength(1);
    unmount();
    fake.checks = [{ ...fake.checks[0], state: 'failed' }];
    render(<FactsView />);
    expect(await screen.findByTestId('facts-progress')).toHaveTextContent('3 of 9 facts checked. The check stopped before the end.');
  });

  it('Correct it writes the decision with the found value, shows the result, and Undo reopens the card', async () => {
    seed();
    render(<FactsView />);
    await screen.findByText('The permit');
    fireEvent.click(screen.getAllByRole('button', { name: 'Correct it' })[0]);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await screen.findByText('Corrected: 20 years');
    const post = fake.calls.find((c) => c.method === 'POST')!;
    expect(post.path).toBe('/api/facts/items/a/decision');
    expect(post.body).toEqual({ decision: 'corrected', correction: '20 years' });
    expect(screen.getByTestId('facts-summary')).toHaveTextContent('1 to review.');
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(screen.getAllByTestId('fact-card').every((c) => c.dataset.state === 'open')).toBe(true));
    expect(fake.calls.filter((c) => c.method === 'POST').pop()!.body).toEqual({ decision: 'open', correction: null });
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

  it('shows the pause of the daily limit', async () => {
    seed();
    fake.paused = 'daily_limit';
    render(<FactsView />);
    expect(await screen.findByTestId('facts-paused')).toHaveTextContent('The limit of the day for facts checks is reached.');
  });
});

describe('FactsView — all conversations', () => {
  it('lists the open items of all conversations with the title of each', async () => {
    search = '';
    fake.titles = { s1: 'The Eiffel Tower', s2: 'The first moon landings' };
    fake.open = [
      { session_id: 's1', checks: [{ id: 'c1', message_id: 't1', state: 'done', items: [item('a', { statement: 'The permit' })] }] },
      { session_id: 's2', checks: [{ id: 'c2', message_id: 't2', state: 'done', items: [item('b', { statement: 'The moon' })] }] },
    ];
    render(<FactsView />);
    await screen.findByText('The permit');
    expect(fake.calls[0].path).toBe('/api/facts/open');
    expect(screen.getByRole('link', { name: 'The Eiffel Tower' })).toHaveAttribute('href', '/c/s1');
    expect(screen.getByRole('link', { name: 'The first moon landings' })).toHaveAttribute('href', '/c/s2');
    expect(screen.getByText('All conversations')).toBeInTheDocument();
  });

  it('says that the facts check is off when the server answers enabled false', async () => {
    search = '';
    fake.enabled = false;
    render(<FactsView />);
    expect(await screen.findByText('The facts check is off.')).toBeInTheDocument();
  });
});

describe('FactsView — Correct it', () => {
  it('opens a field filled with what the sources say; one tap on Save sends it', async () => {
    seed();
    render(<FactsView />);
    await screen.findByText('The permit');
    fireEvent.click(screen.getAllByRole('button', { name: 'Correct it' })[0]);
    const field = screen.getByRole('textbox', { name: /The correction/ });
    expect(field).toHaveValue('20 years');
    fireEvent.change(field, { target: { value: 'Twenty years (1889 to 1909)' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await screen.findByText('Corrected: Twenty years (1889 to 1909)');
    const post = fake.calls.find((c) => c.method === 'POST')!;
    expect(post.body).toEqual({ decision: 'corrected', correction: 'Twenty years (1889 to 1909)' });
  });

  it('cannot save an empty correction, and Cancel closes the field', async () => {
    seed();
    render(<FactsView />);
    await screen.findByText('The permit');
    fireEvent.click(screen.getAllByRole('button', { name: 'Correct it' })[0]);
    fireEvent.change(screen.getByRole('textbox', { name: /The correction/ }), { target: { value: '  ' } });
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(fake.calls.some((c) => c.method === 'POST')).toBe(false);
  });
});

describe('FactsView — "Check answers automatically"', () => {
  it('offers one line and a button when the setting is on_demand and nothing was ever checked, and sets it to on', async () => {
    fake.lookup = 'on_demand';
    render(<FactsView />);
    await screen.findByTestId('facts-auto-offer');
    fireEvent.click(screen.getByRole('button', { name: 'Check answers automatically' }));
    await screen.findByTestId('facts-auto-done');
    expect(fake.lookup).toBe('on');
    expect(fake.calls.find((c) => c.method === 'POST')!.body).toEqual({ lookup: 'on' });
  });

  it('does not offer it when the setting is on, or when something was checked', async () => {
    fake.lookup = 'on';
    const { unmount } = render(<FactsView />);
    await screen.findByText('Nothing to review.');
    expect(screen.queryByTestId('facts-auto-offer')).toBeNull();
    unmount();
    fake.lookup = 'on_demand';
    seed();
    render(<FactsView />);
    await screen.findByText('The permit');
    expect(screen.queryByTestId('facts-auto-offer')).toBeNull();
  });
});
