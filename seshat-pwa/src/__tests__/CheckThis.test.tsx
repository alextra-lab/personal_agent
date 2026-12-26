/**
 * FRE-2010: select text in an answer, tap "Check this".
 *
 * jsdom has a Selection but does not fire `selectionchange` by itself, so the test fires it. The rules under
 * test: the button shows only for a selection inside a finished answer; it keeps the text when the selection is
 * gone at the tap (iOS); it refuses more than 300 characters; the result opens as a card.
 */

import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('mermaid', () => ({ default: { initialize: vi.fn(), render: vi.fn().mockResolvedValue({ svg: '<svg></svg>' }) } }));

import { CheckThis } from '@/components/CheckThis';
import { ChatMessage } from '@/components/ChatMessage';
import { FactsContext } from '@/hooks/useSessionFacts';
import { installFake, item, makeFake } from './facts-fake-server';
import type { FakeFacts } from './facts-fake-server';

const refresh = vi.fn();
let fake: FakeFacts;

function Page({ content = 'The permit was for 10 years only.' }: { content?: string }) {
  return (
    <FactsContext.Provider value={{ sessionId: 's1', enabled: true, checks: [], paused: null, lookup: 'on', refresh }}>
      <ChatMessage
        message={{ id: 'm', role: 'assistant', content, timestamp: new Date(), traceId: 'trace-1', complete: true }}
        sessionId="s1"
      />
      <div data-testid="outside">Text outside any answer.</div>
      <CheckThis />
    </FactsContext.Provider>
  );
}

function select(node: Node, from: number, to: number) {
  const range = document.createRange();
  range.setStart(node, from);
  range.setEnd(node, to);
  const sel = document.getSelection()!;
  sel.removeAllRanges();
  sel.addRange(range);
  act(() => {
    document.dispatchEvent(new Event('selectionchange'));
  });
}

beforeEach(() => {
  fake = makeFake();
  installFake(fake);
  refresh.mockReset();
  vi.useFakeTimers({ shouldAdvanceTime: true });
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.getSelection()?.removeAllRanges();
});

const answerText = () => screen.getByText('The permit was for 10 years only.').firstChild as Text;

describe('CheckThis', () => {
  it('shows the button for a selection inside an answer, and sends the selected text, the session and the answer', async () => {
    fake.checkAnswer = item('x', { statement: 'The permit', quote: '10 years', found: '20 years', origin: 'ask' });
    render(<Page />);
    expect(screen.queryByTestId('check-this')).toBeNull();
    select(answerText(), 19, 27);
    fireEvent.click(screen.getByTestId('check-this'));
    await screen.findByRole('dialog', { name: 'Result of the check' });
    const post = fake.calls.find((c) => c.path === '/api/facts/check')!;
    expect(post.body).toEqual({ session_id: 's1', message_id: 'trace-1', text: '10 years' });
    expect(screen.getByText('Seshat wrote')).toBeInTheDocument();
    expect(refresh).toHaveBeenCalled();
  });

  it('keeps the text when the selection is gone at the tap (iOS)', async () => {
    fake.checkAnswer = item('x', { origin: 'ask' });
    render(<Page />);
    select(answerText(), 19, 27);
    const button = screen.getByTestId('check-this');
    // The finger goes down on the button, then the selection collapses, then the click comes.
    fireEvent.pointerDown(button);
    document.getSelection()!.removeAllRanges();
    act(() => {
      document.dispatchEvent(new Event('selectionchange'));
    });
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    fireEvent.pointerUp(button);
    fireEvent.click(screen.getByTestId('check-this'));
    await waitFor(() => expect(fake.calls.some((c) => c.path === '/api/facts/check')).toBe(true));
    expect(fake.calls.find((c) => c.path === '/api/facts/check')!.body).toMatchObject({ text: '10 years' });
  });

  it('hides the button after the selection is gone and no tap is on it', () => {
    render(<Page />);
    select(answerText(), 19, 27);
    expect(screen.getByTestId('check-this')).toBeInTheDocument();
    document.getSelection()!.removeAllRanges();
    act(() => {
      document.dispatchEvent(new Event('selectionchange'));
      vi.advanceTimersByTime(1000);
    });
    expect(screen.queryByTestId('check-this')).toBeNull();
  });

  it('does not show for a selection outside an answer', () => {
    render(<Page />);
    select(screen.getByTestId('outside').firstChild!, 0, 10);
    expect(screen.queryByTestId('check-this')).toBeNull();
  });

  it('refuses more than 300 characters and sends nothing', () => {
    const long = 'word '.repeat(80).trim();
    render(<Page content={long} />);
    select(screen.getByText(long).firstChild!, 0, long.length);
    const button = screen.getByTestId('check-this');
    expect(button).toBeDisabled();
    expect(screen.getByText(/at most 300 characters/)).toBeInTheDocument();
    fireEvent.click(button);
    expect(fake.calls.some((c) => c.path === '/api/facts/check')).toBe(false);
  });

  it('sends exactly 300 characters', async () => {
    fake.checkAnswer = item('x', { origin: 'ask' });
    const text = 'a'.repeat(300);
    render(<Page content={text} />);
    select(screen.getByText(text).firstChild!, 0, 300);
    expect(screen.getByTestId('check-this')).toBeEnabled();
  });

  it('shows the reason of the server when the check is refused', async () => {
    fake.checkError = { status: 403, detail: { code: 'lookup_off', message: 'Lookup is off.' } };
    render(<Page />);
    select(answerText(), 19, 27);
    fireEvent.click(screen.getByTestId('check-this'));
    expect(await screen.findByRole('alert')).toHaveTextContent('The facts check is off. Turn it on in the settings.');
  });

  it('explains a text that is not in the answer as it was written (422 text_not_in_answer)', async () => {
    fake.checkError = { status: 422, detail: { code: 'text_not_in_answer', message: 'x' } };
    render(<Page />);
    select(answerText(), 19, 27);
    fireEvent.click(screen.getByTestId('check-this'));
    expect(await screen.findByRole('alert')).toHaveTextContent('not found in the answer as it was written');
  });

  it('waits while the check runs, then opens the new item of this selection, not an older one', async () => {
    const older = item('old', { origin: 'ask', statement: 'An older check' });
    fake.checks = [{ id: 'c1', message_id: 'trace-1', state: 'done', items: [older] }];
    fake.checkAnswer = item('new', { origin: 'ask', statement: 'The new check' });
    fake.runningPolls = 1;
    render(<Page />);
    select(answerText(), 19, 27);
    fireEvent.click(screen.getByTestId('check-this'));
    await waitFor(() => expect(fake.calls.filter((c) => c.method === 'GET').length).toBe(1));
    expect(screen.queryByRole('dialog')).toBeNull();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    await screen.findByRole('dialog', { name: 'Result of the check' });
    expect(screen.getByText('The new check')).toBeInTheDocument();
    expect(screen.queryByText('An older check')).toBeNull();
  });

  it('says why when the check ended with no item (the limit of the day)', async () => {
    fake.checks = [{ id: 'c1', message_id: 'trace-1', state: 'failed', reason: 'daily_limit', items: [] }];
    render(<Page />);
    select(answerText(), 19, 27);
    fireEvent.click(screen.getByTestId('check-this'));
    expect(await screen.findByRole('alert')).toHaveTextContent('limit of the day');
  });

  it('asks before it searches a text that looks private: Do not search sends nothing more', async () => {
    fake.privateText = true;
    fake.checkAnswer = item('x', { origin: 'ask' });
    render(<Page />);
    select(answerText(), 19, 27);
    fireEvent.click(screen.getByTestId('check-this'));
    const ask = await screen.findByTestId('check-private');
    expect(ask).toHaveTextContent('This looks private, so it is not searched on the internet.');
    // The safe choice has the focus.
    expect(screen.getByRole('button', { name: 'Do not search' })).toHaveFocus();
    // The first request carried no confirmation.
    expect(fake.calls.filter((c) => c.path === '/api/facts/check')[0].body).not.toHaveProperty('confirm_private');
    fireEvent.click(screen.getByRole('button', { name: 'Do not search' }));
    expect(screen.queryByTestId('check-private')).toBeNull();
    expect(fake.calls.filter((c) => c.path === '/api/facts/check')).toHaveLength(1);
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('Search anyway sends the same request with confirm_private true, even when the selection is gone', async () => {
    fake.privateText = true;
    fake.checkAnswer = item('x', { origin: 'ask', statement: 'The private fact' });
    render(<Page />);
    select(answerText(), 19, 27);
    fireEvent.click(screen.getByTestId('check-this'));
    await screen.findByTestId('check-private');
    document.getSelection()!.removeAllRanges();
    fireEvent.click(screen.getByRole('button', { name: 'Search anyway' }));
    await screen.findByRole('dialog', { name: 'Result of the check' });
    const posts = fake.calls.filter((c) => c.path === '/api/facts/check');
    expect(posts).toHaveLength(2);
    expect(posts[1].body).toEqual({ session_id: 's1', message_id: 'trace-1', text: '10 years', confirm_private: true });
    expect(screen.queryByTestId('check-private')).toBeNull();
  });

  it('refuses fewer than 8 characters', () => {
    render(<Page />);
    select(answerText(), 4, 10);
    expect(screen.getByTestId('check-this')).toBeDisabled();
    expect(screen.getByText(/at least 8 characters/)).toBeInTheDocument();
  });

  it('renders the result as text and runs nothing from it', async () => {
    fake.checkAnswer = item('x', {
      origin: 'ask',
      statement: '<img src=x onerror="window.__pwned=1">',
      sources: [{ title: '<img src=x onerror="window.__pwned=1">', url: 'javascript:alert(1)', site: '' }],
    });
    const { container } = render(<Page />);
    select(answerText(), 19, 27);
    fireEvent.click(screen.getByTestId('check-this'));
    await screen.findByRole('dialog');
    expect(container.querySelector('img')).toBeNull();
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('lets the person correct the checked text from the card', async () => {
    fake.checkAnswer = item('x', { origin: 'ask', quote: '10 years', found: '20 years' });
    render(<Page />);
    select(answerText(), 19, 27);
    fireEvent.click(screen.getByTestId('check-this'));
    await screen.findByRole('dialog');
    fireEvent.click(screen.getByRole('button', { name: 'Correct it' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await screen.findByText('Corrected: 20 years');
  });
});

describe('with the switch off', () => {
  it('shows nothing without a facts context', () => {
    render(<CheckThis />);
    expect(screen.queryByTestId('check-this')).toBeNull();
  });
});
