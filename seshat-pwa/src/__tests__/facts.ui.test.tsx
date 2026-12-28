/**
 * FRE-2011 / FRE-2010: the pieces around the chat. The header icon, the line under an answer, the marks
 * (and no marks while an answer streams), the red mark in the session list, the drawer entry, the setting,
 * and the `fact_check` event of the stream.
 */

import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('mermaid', () => ({ default: { initialize: vi.fn(), render: vi.fn().mockResolvedValue({ svg: '<svg></svg>' }) } }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }), useSearchParams: () => new URLSearchParams('') }));

import { ChatMessage } from '@/components/ChatMessage';
import { FactCheckSetting } from '@/components/FactCheckSetting';
import { FactsHeaderIcon } from '@/components/FactsHeaderIcon';
import { SessionList } from '@/components/SessionList';
import { FactsContext, useSessionFacts } from '@/hooks/useSessionFacts';
import type { SessionFactsApi } from '@/hooks/useSessionFacts';
import { iconState } from '@/lib/facts';
import type { FactCheck } from '@/lib/facts';
import type { ChatMessage as ChatMessageType } from '@/lib/types';
import { installFake, item, makeFake } from './facts-fake-server';
import type { FakeFacts } from './facts-fake-server';

const CONTENT = 'The permit was for 10 years only.';
const START = CONTENT.indexOf('10 years');

function api(checks: FactCheck[]): SessionFactsApi {
  return { sessionId: 's1', enabled: true, checks, paused: null, lookup: 'on', refresh: vi.fn() };
}
const doneCheck = (items: ReturnType<typeof item>[]): FactCheck => ({
  id: 'c1',
  message_id: 'trace-1',
  state: 'done',
  reason: '',
  created_at: null,
  items,
  pending: 0,
  listed: 0,
  rounds: 0,
});
function msg(over: Partial<ChatMessageType> = {}): ChatMessageType {
  return {
    id: 'm1',
    role: 'assistant',
    content: CONTENT,
    timestamp: new Date('2026-12-26T10:00:00Z'),
    traceId: 'trace-1',
    complete: true,
    ...over,
  };
}
const wrong = item('a', { quote: '10 years', start: START, end: START + 8, found: '20 years' });

let fake: FakeFacts;
beforeEach(() => {
  fake = makeFake();
  installFake(fake);
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe('header icon', () => {
  const show = (checks: FactCheck[]) =>
    render(
      <FactsContext.Provider value={api(checks)}>
        <FactsHeaderIcon />
      </FactsContext.Provider>,
    );

  it('is red with the number, and opens the Facts view of the conversation', () => {
    show([doneCheck([wrong, item('b', { verdict: 'values_differ' })])]);
    const icon = screen.getByTestId('facts-icon');
    expect(icon.dataset.state).toBe('open');
    expect(icon).toHaveTextContent('2');
    expect(icon).toHaveAttribute('href', '/facts?session=s1');
    expect(icon.className).toContain('h-11');
    expect(icon.className).toContain('-my-1');
  });
  it('is grey while a check runs', () => {
    show([{ ...doneCheck([]), state: 'running' }]);
    expect(screen.getByTestId('facts-icon').dataset.state).toBe('running');
  });
  it('is green with a check mark when the main facts are confirmed', () => {
    show([doneCheck([item('a', { verdict: 'confirmed' })])]);
    const icon = screen.getByTestId('facts-icon');
    expect(icon.dataset.state).toBe('confirmed');
    expect(icon).toHaveAttribute('aria-label', 'Main facts confirmed');
  });
  it('shows nothing with the switch off (no context)', () => {
    render(<FactsHeaderIcon />);
    expect(screen.queryByTestId('facts-icon')).toBeNull();
  });
  it('is there with no check, and after a check with no fact', () => {
    const { unmount } = show([]);
    expect(screen.getByTestId('facts-icon')).toHaveAttribute('data-state', 'idle');
    expect(screen.getByTestId('facts-icon')).toHaveAccessibleName('No facts check yet');
    unmount();
    show([doneCheck([])]);
    expect(screen.getByTestId('facts-icon')).toHaveAttribute('data-state', 'nothing');
  });
});

describe('answer with a check', () => {
  const answer = (message: ChatMessageType, checks: FactCheck[]) =>
    render(
      <FactsContext.Provider value={api(checks)}>
        <ChatMessage message={message} sessionId="s1" />
      </FactsContext.Provider>,
    );

  it('marks the statement and shows the line under the answer', () => {
    const { container } = answer(msg(), [doneCheck([wrong, item('b', { verdict: 'confirmed' }), item('c', { verdict: 'confirmed' })])]);
    expect(container.querySelector('mark.fact-mark')!.textContent).toBe('10 years');
    expect(screen.getByTestId('facts-line')).toHaveTextContent('3 facts · 1 to review');
    expect(screen.getByTestId('facts-line')).toHaveAttribute('href', '/facts?session=s1');
  });

  it('says "3 of 9 facts" under the answer during the rounds, with no time, and the last line at the end (FRE-2031)', () => {
    const three = [item('a', { verdict: 'confirmed' }), item('b', { verdict: 'confirmed' }), item('c', { verdict: 'unclear' })];
    const running = { ...doneCheck(three), state: 'running' as const, pending: 6, finished_at: '2026-12-28T21:27:00Z' };
    const { unmount } = answer(msg(), [running]);
    expect(screen.getByTestId('facts-line')).toHaveTextContent(/^3 of 9 facts$/);
    unmount();
    answer(msg(), [{ ...doneCheck(three), finished_at: '2026-12-28T21:27:00Z' }]);
    expect(screen.getByTestId('facts-line')).toHaveTextContent(/^3 facts · 2 confirmed · 1 unclear · /);
  });

  it('says all confirmed with no mark', () => {
    const { container } = answer(msg(), [doneCheck([item('a', { verdict: 'confirmed' })])]);
    expect(container.querySelector('mark')).toBeNull();
    expect(screen.getByTestId('facts-line')).toHaveTextContent('1 fact · confirmed');
  });

  it('shows no marks and no line while the answer streams (not complete)', () => {
    const { container } = answer(msg({ complete: false }), [doneCheck([wrong])]);
    expect(container.querySelector('mark')).toBeNull();
    expect(screen.queryByTestId('facts-line')).toBeNull();
  });

  it('shows the old value crossed out and the new one beside it once corrected', () => {
    const { container } = answer(msg(), [doneCheck([{ ...wrong, decision: 'corrected', correction: '20 years' }])]);
    expect(container.querySelector('s.fact-old')!.textContent).toBe('10 years');
    expect(container.querySelector('strong.fact-new')!.textContent).toBe('20 years');
  });

  it('after Undo of a correction the crossed-out text is gone: the statement is marked as open again', () => {
    const view = (decision: 'corrected' | 'open') => (
      <FactsContext.Provider
        value={api([doneCheck([{ ...wrong, decision, correction: decision === 'corrected' ? '20 years' : null }])])}
      >
        <ChatMessage message={msg()} sessionId="s1" />
      </FactsContext.Provider>
    );
    const { container, rerender } = render(view('corrected'));
    expect(container.querySelector('s.fact-old')).not.toBeNull();
    rerender(view('open'));
    expect(container.querySelector('s')).toBeNull();
    expect(container.querySelector('strong.fact-new')).toBeNull();
    expect(container.querySelector('mark.fact-mark')!.textContent).toBe('10 years');
    expect(container.querySelector('p')!.textContent).toBe('The permit was for 10 years only.');
  });

  it('renders an answer of another turn, or with no context, exactly as before', () => {
    const { container } = answer(msg({ traceId: 'other' }), [doneCheck([wrong])]);
    expect(container.querySelector('mark')).toBeNull();
    expect(screen.queryByTestId('facts-line')).toBeNull();
    const plain = render(<ChatMessage message={msg()} sessionId="s1" />);
    expect(plain.container.querySelector('mark')).toBeNull();
  });

  it('marks the finished answer for "Check this": the attribute holds the trace id only when complete', () => {
    const { container } = answer(msg(), []);
    expect(container.querySelector('[data-answer-trace="trace-1"]')).not.toBeNull();
    const live = render(<ChatMessage message={msg({ complete: false })} sessionId="s1" />);
    expect(live.container.querySelector('[data-answer-trace]')).toBeNull();
  });
});

describe('conversation list', () => {
  beforeEach(() => {
    fake.titles = { s1: 'T1', s2: 'T2', s3: 'T3' };
    fake.open = [
      { session_id: 's1', checks: [{ id: 'c1', message_id: 't1', state: 'done', items: [item('a'), item('b'), item('u', { verdict: 'unclear' })] }] },
      { session_id: 's2', checks: [{ id: 'c2', message_id: 't2', state: 'done', items: [item('c')] }] },
    ];
  });

  it('shows a red mark with the number only, never a green one, and the Facts entry with the total', async () => {
    const { container } = render(<SessionList onSelect={() => {}} />);
    await waitFor(() => expect(screen.getAllByTestId('session-facts-mark')).toHaveLength(2));
    const marks = screen.getAllByTestId('session-facts-mark');
    // The red count: two wrong items in the first conversation (the unclear one does not count).
    expect(marks[0]).toHaveTextContent('2');
    expect(marks[1]).toHaveTextContent('1');
    expect(screen.getByTestId('facts-nav-count')).toHaveTextContent('3');
    expect(screen.getByRole('link', { name: /Facts/ })).toHaveAttribute('href', '/facts');
    // Nothing green in the list.
    expect(container.innerHTML).not.toMatch(/text-ok|bg-ok/);
  });

  it('shows no Facts entry and no mark with the switch off', async () => {
    fake.enabled = false;
    render(<SessionList onSelect={() => {}} />);
    await screen.findByText('T1');
    expect(screen.queryByRole('link', { name: /Facts/ })).toBeNull();
    expect(screen.queryByTestId('session-facts-mark')).toBeNull();
  });
});

describe('setting "Check facts on the internet"', () => {
  it('shows three choices, marks the stored one, and writes a change', async () => {
    fake.lookup = 'on_demand';
    render(<FactCheckSetting />);
    const ask = await screen.findByRole('radio', { name: 'Only when I ask' });
    expect(ask).toBeChecked();
    expect(screen.getByRole('radio', { name: 'On' })).not.toBeChecked();
    fireEvent.click(screen.getByRole('radio', { name: 'Off' }));
    await waitFor(() => expect(fake.lookup).toBe('off'));
    expect(fake.calls.find((c) => c.method === 'POST' && c.path === '/api/facts/settings')!.body).toEqual({ lookup: 'off' });
    await waitFor(() => expect(screen.getByRole('radio', { name: 'Off' })).toBeChecked());
    fireEvent.click(screen.getByRole('radio', { name: 'Only when I ask' }));
    await waitFor(() => expect(fake.lookup).toBe('on_demand'));
  });

  it('shows nothing with the server switch off', async () => {
    fake.enabled = false;
    render(<FactCheckSetting />);
    await waitFor(() => expect(fake.calls.length).toBeGreaterThan(0));
    expect(screen.queryByTestId('fact-check-setting')).toBeNull();
  });
});

describe('the facts hook', () => {
  it('gives no api with the switch off, and asks only once for a session', async () => {
    fake.enabled = false;
    const { result } = renderHook(() => useSessionFacts('s1'));
    await waitFor(() => expect(fake.calls).toHaveLength(1));
    expect(result.current.api).toBeNull();
    act(() => result.current.refresh());
    await act(async () => {});
    expect(fake.calls).toHaveLength(1);
  });

  it('takes the whole check of a fact_check event: the newest of an answer wins', async () => {
    fake.checks = [{ id: 'c1', message_id: 'trace-1', state: 'running', items: [] }];
    const { result } = renderHook(() => useSessionFacts('s1'));
    await waitFor(() => expect(result.current.api?.checks).toHaveLength(1));
    expect(iconState(result.current.api!.checks)).toEqual({ kind: 'running' });
    const callsBefore = fake.calls.length;
    act(() =>
      result.current.applyEvent({
        id: 'c1',
        session_id: 's1',
        message_id: 'trace-1',
        state: 'done',
        reason: '',
        items: [{ id: 'a', verdict: 'wrong', quote: 'q', decision: 'open' }],
      }),
    );
    expect(result.current.api!.checks).toHaveLength(1);
    expect(iconState(result.current.api!.checks)).toEqual({ kind: 'open', count: 1 });
    // The event is the whole check: no new request.
    expect(fake.calls).toHaveLength(callsBefore);
    act(() => result.current.applyEvent({ nonsense: true }));
    expect(result.current.api!.checks).toHaveLength(1);
  });

  it('loads the checks of the conversation, and a refresh asks again', async () => {
    fake.checks = [{ id: 'c1', message_id: 'trace-1', state: 'done', items: [item('a')] }];
    const { result } = renderHook(() => useSessionFacts('s1'));
    await waitFor(() => expect(result.current.api?.checks).toHaveLength(1));
    expect(fake.calls[0].path).toBe('/api/facts?session_id=s1');
    act(() => result.current.refresh());
    await waitFor(() => expect(fake.calls).toHaveLength(2));
  });
});
