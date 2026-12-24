/**
 * Tests for DevJobCard (FRE-1688, ADR-0159 D10.6): state, latest step, spend, and the result.
 */

import { act, fireEvent, render, screen } from '@testing-library/react';
import { vi, describe, it, expect } from 'vitest';

vi.mock('@/components/ArtifactCard', () => ({
  ArtifactCard: ({ artifactId }: { artifactId: string }) => (
    <div data-testid="artifact-card">{artifactId}</div>
  ),
}));

import { DevJobCard } from '@/components/DevJobCard';
import { formatUsd } from '@/lib/dev-job';
import type { DevJobCardData } from '@/lib/types';

function card(overrides: Partial<DevJobCardData> = {}): DevJobCardData {
  return {
    event: 'state',
    job_id: '11111111-1111-1111-1111-111111111111',
    mode: 'build',
    state: 'running',
    ended: false,
    step: null,
    spend_usd: '0.250000',
    cap_usd: '2.360000',
    failure_reason: null,
    check_result: null,
    repo_url: null,
    result_artifact_id: null,
    main_moved: null,
    ...overrides,
  };
}

describe('DevJobCard — a running job', () => {
  it('shows the state and the latest step', () => {
    render(<DevJobCard card={card({ state: 'running', step: 'tool shell' })} />);
    expect(screen.getByText('Building')).toBeDefined();
    expect(screen.getByText('tool shell')).toBeDefined();
  });

  it('shows no agent step once the job is checking or publishing', () => {
    render(<DevJobCard card={card({ state: 'checking', step: 'tool shell' })} />);
    expect(screen.getByText('Checking the page')).toBeDefined();
    expect(screen.queryByText('tool shell')).toBeNull();
  });

  it('is a status region that does not interrupt the reader', () => {
    render(<DevJobCard card={card()} />);
    expect(screen.getByRole('status').getAttribute('aria-live')).toBe('polite');
  });

  it('shows the spend of the payload against the cap', () => {
    const data = card({ spend_usd: '0.250000', cap_usd: '2.360000' });
    render(<DevJobCard card={data} />);
    expect(screen.getByTestId('dev-job-spend').textContent).toBe(
      `${formatUsd(data.spend_usd)} of ${formatUsd(data.cap_usd)}`,
    );
    expect(screen.getByTestId('dev-job-spend').textContent).toBe('$0.25 of $2.36');
  });

  it('shows a spend below one cent with four decimals, so it is not shown as zero', () => {
    expect(formatUsd('0.004200')).toBe('$0.0042');
    expect(formatUsd('0.000000')).toBe('$0.00');
    expect(formatUsd(null)).toBe('—');
  });

  it('shows no cap when none is known', () => {
    render(<DevJobCard card={card({ cap_usd: null })} />);
    expect(screen.getByTestId('dev-job-spend').textContent).toBe('$0.25');
  });
});

describe('DevJobCard — a job that ended', () => {
  it('shows the artifact card for a job that succeeded', () => {
    render(
      <DevJobCard
        card={card({
          event: 'end',
          state: 'succeeded',
          ended: true,
          result_artifact_id: '22222222-2222-2222-2222-222222222222',
        })}
      />,
    );
    expect(screen.getByText('Done')).toBeDefined();
    expect(screen.getByTestId('artifact-card').textContent).toBe(
      '22222222-2222-2222-2222-222222222222',
    );
  });

  it('says that main did not move when it did not', () => {
    render(
      <DevJobCard
        card={card({
          event: 'end',
          state: 'succeeded',
          ended: true,
          result_artifact_id: '22222222-2222-2222-2222-222222222222',
          main_moved: false,
        })}
      />,
    );
    expect(screen.getByText(/main did not move to this result/i)).toBeDefined();
  });

  it('says nothing about main when it moved', () => {
    render(
      <DevJobCard
        card={card({ event: 'end', state: 'succeeded', ended: true, main_moved: true })}
      />,
    );
    expect(screen.queryByText(/main did not move/i)).toBeNull();
  });

  it('shows the failure with the repo link and the failed check step', () => {
    render(
      <DevJobCard
        card={card({
          event: 'end',
          state: 'failed_check',
          ended: true,
          failure_reason: 'check_failed',
          repo_url: 'https://github.com/example-org/page-abc',
          check_result: {
            passed: false,
            steps: [
              { name: 'load', passed: true, messages: [] },
              { name: 'interaction', passed: false, messages: ['clicking Save threw'] },
            ],
          },
        })}
      />,
    );
    expect(screen.getByText('Check failed')).toBeDefined();
    expect(screen.getByText(/interaction/)).toBeDefined();
    expect(screen.getByText(/clicking Save threw/)).toBeDefined();
    const link = screen.getByRole('link', { name: /repo/i });
    expect(link.getAttribute('href')).toBe('https://github.com/example-org/page-abc');
    expect(link.getAttribute('rel')).toContain('noopener');
    expect(screen.queryByTestId('artifact-card')).toBeNull();
  });

  it('explains a restart in plain words', () => {
    render(
      <DevJobCard
        card={card({
          event: 'end',
          state: 'failed',
          ended: true,
          failure_reason: 'supervisor_restart',
        })}
      />,
    );
    expect(screen.getByText(/gateway restarted/i)).toBeDefined();
  });

  it('says in plain words that the model service did not start, and that no money was spent (FRE-1984)', () => {
    render(
      <DevJobCard
        card={card({ event: 'end', state: 'failed', ended: true, failure_reason: 'broker_not_started' })}
      />,
    );
    expect(screen.getByText(/model service did not start/i)).toBeDefined();
    expect(screen.getByText(/no money was spent/i)).toBeDefined();
    expect(screen.queryByText(/broker_not_started/)).toBeNull();
  });

  it('says in plain words that a job stopped because its build files grew too large (FRE-1964)', () => {
    render(
      <DevJobCard
        card={card({ event: 'end', state: 'failed', ended: true, failure_reason: 'volume_too_large' })}
      />,
    );
    expect(screen.getByText(/build files grew too large/i)).toBeDefined();
    expect(screen.queryByText(/volume_too_large/)).toBeNull();
  });

  it('says in plain words that the size of the build files could not be read (FRE-1964)', () => {
    render(
      <DevJobCard
        card={card({ event: 'end', state: 'failed', ended: true, failure_reason: 'volume_unreadable' })}
      />,
    );
    expect(screen.getByText(/could not be read/i)).toBeDefined();
    expect(screen.queryByText(/volume_unreadable/)).toBeNull();
  });

  it('shows an unknown failure reason as it is', () => {
    render(
      <DevJobCard
        card={card({ event: 'end', state: 'failed', ended: true, failure_reason: 'agent: no_result' })}
      />,
    );
    expect(screen.getByText(/agent: no_result/)).toBeDefined();
  });

  it('is not a live region once the job ended', () => {
    render(<DevJobCard card={card({ event: 'end', state: 'failed', ended: true })} />);
    expect(screen.getByRole('status').getAttribute('aria-live')).toBe('off');
  });
});

describe('DevJobCard — the saved work (ADR-0159 A2, FRE-1822)', () => {
  it.each(['failed', 'cap_reached', 'timed_out', 'failed_check', 'stopped_by_owner'] as const)(
    'links the repo and the branch when the job ended as %s',
    (state) => {
      render(
        <DevJobCard
          card={card({
            event: 'end',
            state,
            ended: true,
            repo_url: 'https://github.com/example-org/page-abc',
            branch_url: 'https://github.com/example-org/page-abc/tree/job/1',
          })}
        />,
      );
      expect(screen.getByRole('link', { name: /^repo$/i }).getAttribute('href')).toBe(
        'https://github.com/example-org/page-abc',
      );
      expect(screen.getByRole('link', { name: /^branch$/i }).getAttribute('href')).toBe(
        'https://github.com/example-org/page-abc/tree/job/1',
      );
    },
  );

  it('shows no branch link while the job runs', () => {
    render(<DevJobCard card={card({ branch_url: 'https://github.com/x/y/tree/job/1' })} />);
    expect(screen.queryByRole('link', { name: /branch/i })).toBeNull();
  });

  it('says that the committed work is kept when the save step gave no save commit', () => {
    render(
      <DevJobCard
        card={card({ event: 'end', state: 'failed', ended: true, save_problem: 'save_too_large' })}
      />,
    );
    expect(screen.getByText(/too large to save/i)).toBeDefined();
  });
});

describe('DevJobCard — a job that waits for a budget answer (ADR-0159 A1.5)', () => {
  const budget = {
    step: 2,
    binding_cap: 'job' as const,
    needed_usd: '0.430000',
    extend_usd: '5.000000',
    answer_by: '2030-01-01T12:15:00+00:00',
  };
  const waiting = () =>
    card({ state: 'awaiting_budget', spend_usd: '4.900000', cap_usd: '5.000000', budget });

  it('shows the question with the amount and the cap that binds', () => {
    render(<DevJobCard card={waiting()} onBudgetDecision={() => undefined} />);
    expect(screen.getByText('Waiting for your answer: budget')).toBeDefined();
    expect(screen.getByText(/Extend adds \$5\.00/)).toBeDefined();
    expect(screen.getByRole('button', { name: /Extend/ })).toBeDefined();
    expect(screen.getByRole('button', { name: /Stop/ })).toBeDefined();
  });

  it('sends the job, the step and the decision, and no amount', () => {
    const onDecision = vi.fn();
    render(<DevJobCard card={waiting()} onBudgetDecision={onDecision} />);
    fireEvent.click(screen.getByRole('button', { name: /Extend/ }));
    expect(onDecision).toHaveBeenCalledTimes(1);
    expect(onDecision).toHaveBeenCalledWith(
      '11111111-1111-1111-1111-111111111111',
      2,
      'extend',
    );
  });

  it('sends a stop', () => {
    const onDecision = vi.fn();
    render(<DevJobCard card={waiting()} onBudgetDecision={onDecision} />);
    fireEvent.click(screen.getByRole('button', { name: /Stop/ }));
    expect(onDecision).toHaveBeenCalledWith('11111111-1111-1111-1111-111111111111', 2, 'stop');
  });

  it('sends one answer: both buttons stop working after the first click', () => {
    const onDecision = vi.fn();
    render(<DevJobCard card={waiting()} onBudgetDecision={onDecision} />);
    fireEvent.click(screen.getByRole('button', { name: /Extend/ }));
    fireEvent.click(screen.getByRole('button', { name: /Stop/ }));
    fireEvent.click(screen.getByRole('button', { name: /Extend/ }));
    expect(onDecision).toHaveBeenCalledTimes(1);
  });

  it('offers the buttons again for the next step', () => {
    const onDecision = vi.fn();
    const { rerender } = render(<DevJobCard card={waiting()} onBudgetDecision={onDecision} />);
    fireEvent.click(screen.getByRole('button', { name: /Extend/ }));
    rerender(
      <DevJobCard
        card={card({ state: 'awaiting_budget', budget: { ...budget, step: 3 } })}
        onBudgetDecision={onDecision}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Extend/ }));
    expect(onDecision).toHaveBeenCalledTimes(2);
    expect(onDecision).toHaveBeenLastCalledWith('11111111-1111-1111-1111-111111111111', 3, 'extend');
  });

  it('shows no buttons once the job runs again or ended', () => {
    render(<DevJobCard card={card({ state: 'running' })} onBudgetDecision={() => undefined} />);
    expect(screen.queryByRole('button', { name: /Extend/ })).toBeNull();
  });

  it('shows no buttons when the card has no question', () => {
    render(
      <DevJobCard
        card={card({ state: 'awaiting_budget', budget: null })}
        onBudgetDecision={() => undefined}
      />,
    );
    expect(screen.getByText('Waiting for your answer: budget')).toBeDefined();
    expect(screen.queryByRole('button', { name: /Extend/ })).toBeNull();
  });
});

describe('DevJobCard — a Python job (ADR-0159 A3.5, FRE-1827)', () => {
  const steps = [
    { name: 'fetch', passed: true, messages: [] },
    { name: 'import', passed: true, messages: [] },
    { name: 'entry_points', passed: true, messages: [] },
    { name: 'repo_tests', passed: true, messages: ['3 passed'] },
  ];

  it('says "program", not "page", while it checks', () => {
    render(<DevJobCard card={card({ kind: 'python', state: 'checking' })} />);
    expect(screen.getByText('Checking the program')).toBeDefined();
    expect(screen.queryByText('Checking the page')).toBeNull();
  });

  it('shows the repo link and the passed check, and no artifact card', () => {
    render(
      <DevJobCard
        card={card({
          kind: 'python',
          event: 'end',
          state: 'succeeded',
          ended: true,
          repo_url: 'https://github.com/example-org/prog',
          check_result: { passed: true, steps },
          main_moved: true,
        })}
      />,
    );
    expect(screen.getByRole('link', { name: 'Repo' }).getAttribute('href')).toBe(
      'https://github.com/example-org/prog',
    );
    expect(screen.getByText(/check passed/i)).toBeDefined();
    expect(screen.queryByTestId('artifact-card')).toBeNull();
  });

  it('names the failed step of a failed check', () => {
    render(
      <DevJobCard
        card={card({
          kind: 'python',
          event: 'end',
          state: 'failed_check',
          ended: true,
          failure_reason: 'check_failed',
          repo_url: 'https://github.com/example-org/prog',
          check_result: {
            passed: false,
            steps: [
              ...steps.slice(0, 3),
              { name: 'repo_tests', passed: false, messages: ['no tests ran'] },
            ],
          },
        })}
      />,
    );
    expect(screen.getByText(/did not pass the check/i).textContent).toMatch(/program/);
    expect(screen.getByText(/repo_tests: no tests ran/)).toBeDefined();
  });

  it.each([null, false])('says that main did not move when a python job has main_moved %s', (moved) => {
    render(
      <DevJobCard
        card={card({
          kind: 'python',
          event: 'end',
          state: 'succeeded',
          ended: true,
          repo_url: 'https://github.com/example-org/prog',
          check_result: { passed: true, steps },
          main_moved: moved,
        })}
      />,
    );
    expect(screen.getByText(/check passed/i)).toBeDefined();
    expect(screen.getByText(/main did not move/i)).toBeDefined();
  });

  it('says nothing about main when a python job moved it', () => {
    render(
      <DevJobCard
        card={card({
          kind: 'python',
          event: 'end',
          state: 'succeeded',
          ended: true,
          check_result: { passed: true, steps },
          main_moved: true,
        })}
      />,
    );
    expect(screen.queryByText(/main did not move/i)).toBeNull();
  });

  it('says nothing about main while a python job runs', () => {
    render(<DevJobCard card={card({ kind: 'python', state: 'running', main_moved: null })} />);
    expect(screen.queryByText(/main did not move/i)).toBeNull();
  });

  it('keeps a page job as it was: no line about main when main_moved is null', () => {
    render(
      <DevJobCard
        card={card({ event: 'end', state: 'succeeded', ended: true, result_artifact_id: 'a1' })}
      />,
    );
    expect(screen.queryByText(/main did not move/i)).toBeNull();
  });

  it('shows no passed-check line on a page job', () => {
    render(
      <DevJobCard
        card={card({
          event: 'end',
          state: 'succeeded',
          ended: true,
          check_result: { passed: true, steps },
          result_artifact_id: 'a1',
        })}
      />,
    );
    expect(screen.queryByText(/check passed/i)).toBeNull();
    expect(screen.getByTestId('artifact-card')).toBeDefined();
  });
});

describe('DevJobCard — both caps lack room (review note 2)', () => {
  const both = {
    step: 1,
    binding_cap: 'job' as const,
    needed_usd: '0.430000',
    extend_usd: '5.000000',
    job_amount_usd: '5.000000',
    month_amount_usd: '10.000000',
    answer_by: '2030-01-01T12:15:00+00:00',
  };

  it('names the job amount and the month amount', () => {
    render(
      <DevJobCard
        card={card({ state: 'awaiting_budget', budget: both })}
        onBudgetDecision={() => undefined}
      />,
    );
    const text = screen.getByTestId('dev-job-budget').textContent ?? '';
    expect(text).toMatch(/\$5\.00 to the job/);
    expect(text).toMatch(/\$10\.00 to the month/);
  });

  it('names the month amount alone when only the month lacks room', () => {
    render(
      <DevJobCard
        card={card({
          state: 'awaiting_budget',
          budget: { ...both, binding_cap: 'month', job_amount_usd: '0', month_amount_usd: '5.000000' },
        })}
        onBudgetDecision={() => undefined}
      />,
    );
    const text = screen.getByTestId('dev-job-budget').textContent ?? '';
    expect(text).toMatch(/\$5\.00 to the month/);
    expect(text).not.toMatch(/to the job/);
  });
});

describe('DevJobCard — an answer that did not arrive (review note 3)', () => {
  const budget = {
    step: 4,
    binding_cap: 'job' as const,
    needed_usd: '0.43',
    extend_usd: '5.00',
    answer_by: '2030-01-01T12:15:00+00:00',
  };
  const waiting = (extra: Partial<DevJobCardData> = {}) =>
    card({ state: 'awaiting_budget', budget, ...extra });

  it('enables the buttons again when no card answers within 10 seconds', () => {
    vi.useFakeTimers();
    try {
      const onDecision = vi.fn();
      render(<DevJobCard card={waiting()} onBudgetDecision={onDecision} />);
      fireEvent.click(screen.getByRole('button', { name: /Extend/ }));
      expect((screen.getByRole('button', { name: /Stop/ }) as HTMLButtonElement).disabled).toBe(true);
      act(() => {
        vi.advanceTimersByTime(9_000);
      });
      expect((screen.getByRole('button', { name: /Stop/ }) as HTMLButtonElement).disabled).toBe(true);
      act(() => {
        vi.advanceTimersByTime(1_500);
      });
      expect((screen.getByRole('button', { name: /Stop/ }) as HTMLButtonElement).disabled).toBe(false);
      fireEvent.click(screen.getByRole('button', { name: /Extend/ }));
      expect(onDecision).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('enables the buttons again when the card says the answer did not take', () => {
    const onDecision = vi.fn();
    const { rerender } = render(<DevJobCard card={waiting()} onBudgetDecision={onDecision} />);
    fireEvent.click(screen.getByRole('button', { name: /Extend/ }));
    rerender(
      <DevJobCard
        card={waiting({ budget_answer: { step: 4, result: 'busy' } })}
        onBudgetDecision={onDecision}
      />,
    );
    expect((screen.getByRole('button', { name: /Stop/ }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('keeps the buttons off when the card says the answer was accepted', () => {
    const { rerender } = render(<DevJobCard card={waiting()} onBudgetDecision={() => undefined} />);
    fireEvent.click(screen.getByRole('button', { name: /Extend/ }));
    rerender(
      <DevJobCard
        card={waiting({ budget_answer: { step: 4, result: 'accepted' } })}
        onBudgetDecision={() => undefined}
      />,
    );
    expect((screen.getByRole('button', { name: /Stop/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('enables the buttons again when the socket reconnects', () => {
    const onDecision = vi.fn();
    const { rerender } = render(<DevJobCard card={waiting()} onBudgetDecision={onDecision} />);
    fireEvent.click(screen.getByRole('button', { name: /Extend/ }));
    rerender(<DevJobCard card={waiting()} onBudgetDecision={onDecision} reconnecting />);
    rerender(<DevJobCard card={waiting()} onBudgetDecision={onDecision} reconnecting={false} />);
    expect((screen.getByRole('button', { name: /Stop/ }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('keeps the buttons off while the socket reconnects', () => {
    render(<DevJobCard card={waiting()} onBudgetDecision={() => undefined} reconnecting />);
    expect((screen.getByRole('button', { name: /Extend/ }) as HTMLButtonElement).disabled).toBe(true);
  });
});

describe('DevJobCard — the owner stops a job (ADR-0159 Amendment 2, FRE-1948)', () => {
  const JOB = '11111111-1111-1111-1111-111111111111';

  it('shows a Stop button on a running job and sends the job id, and nothing else', () => {
    const onStop = vi.fn();
    render(<DevJobCard card={card()} onStop={onStop} />);
    fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
    expect(onStop).toHaveBeenCalledTimes(1);
    expect(onStop).toHaveBeenCalledWith(JOB);
  });

  it('sends one request: the button stops working after the first click', () => {
    const onStop = vi.fn();
    render(<DevJobCard card={card()} onStop={onStop} />);
    fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
    fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it.each(['queued', 'checking', 'delivering', 'succeeded', 'failed', 'stopped_by_owner'] as const)(
    'shows no Stop button when the job is %s',
    (state) => {
      render(
        <DevJobCard
          card={card({ state, ended: ['succeeded', 'failed', 'stopped_by_owner'].includes(state) })}
          onStop={() => undefined}
        />,
      );
      expect(screen.queryByRole('button', { name: /stop job/i })).toBeNull();
    },
  );

  it('shows only the budget buttons while the job waits for a budget answer', () => {
    render(
      <DevJobCard
        card={card({
          state: 'awaiting_budget',
          budget: {
            step: 1,
            binding_cap: 'job',
            needed_usd: '0.43',
            extend_usd: '5.00',
            answer_by: '2030-01-01T12:15:00+00:00',
          },
        })}
        onBudgetDecision={() => undefined}
        onStop={() => undefined}
      />,
    );
    expect(screen.queryByRole('button', { name: /stop job/i })).toBeNull();
    expect(screen.getAllByRole('button', { name: /^Stop$/ })).toHaveLength(1);
  });

  it('shows no button when the page gives no handler', () => {
    render(<DevJobCard card={card()} />);
    expect(screen.queryByRole('button', { name: /stop job/i })).toBeNull();
  });

  it('keeps the button off while the socket reconnects', () => {
    const onStop = vi.fn();
    render(<DevJobCard card={card()} onStop={onStop} reconnecting />);
    fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
    expect(onStop).not.toHaveBeenCalled();
  });

  it('says that the job is stopping when the server accepted the request', () => {
    const { rerender } = render(<DevJobCard card={card()} onStop={() => undefined} />);
    fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
    rerender(
      <DevJobCard
        card={card({ stop_answer: { result: 'accepted' } })}
        onStop={() => undefined}
      />,
    );
    expect(screen.getByText(/stopping/i)).toBeDefined();
    expect((screen.getByRole('button', { name: /stop job/i }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('keeps saying "stopping" after the server accepted, when a later card has no stop result', () => {
    vi.useFakeTimers();
    try {
      const { rerender } = render(<DevJobCard card={card()} onStop={() => undefined} />);
      fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
      rerender(
        <DevJobCard card={card({ stop_answer: { result: 'accepted' } })} onStop={() => undefined} />,
      );
      // The next step event is a card without the result, and the reply timer runs out.
      rerender(<DevJobCard card={card({ step: 'tool shell' })} onStop={() => undefined} />);
      act(() => {
        vi.advanceTimersByTime(11_000);
      });
      expect(screen.getByText(/stopping/i)).toBeDefined();
      expect((screen.getByRole('button', { name: /stop job/i }) as HTMLButtonElement).disabled).toBe(
        true,
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it('gives a second job in the same chat a working Stop button', () => {
    const onStop = vi.fn();
    const { rerender } = render(
      <DevJobCard card={card({ stop_answer: { result: 'accepted' } })} onStop={onStop} />,
    );
    const second = '22222222-2222-2222-2222-222222222222';
    rerender(<DevJobCard card={card({ job_id: second })} onStop={onStop} />);
    expect(screen.queryByText(/stopping/i)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
    expect(onStop).toHaveBeenCalledWith(second);
  });

  it('treats a second stop as already under way', () => {
    render(
      <DevJobCard
        card={card({ stop_answer: { result: 'already_stopped' } })}
        onStop={() => undefined}
      />,
    );
    expect(screen.getByText(/stopping/i)).toBeDefined();
    expect((screen.getByRole('button', { name: /stop job/i }) as HTMLButtonElement).disabled).toBe(true);
  });

  it.each([
    ['not_started', /still starting/i],
    ['finishing', /finishing/i],
    ['busy', /did not take/i],
    ['no_supervisor', /did not take/i],
    ['error', /did not take/i],
  ])('says why a refused request changed nothing (%s) and turns the button on again', (result, text) => {
    const onStop = vi.fn();
    const { rerender } = render(<DevJobCard card={card()} onStop={onStop} />);
    fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
    rerender(<DevJobCard card={card({ stop_answer: { result } })} onStop={onStop} />);
    expect(screen.getByText(text)).toBeDefined();
    fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
    expect(onStop).toHaveBeenCalledTimes(2);
  });

  it('turns the button on again when no reply comes in time', () => {
    vi.useFakeTimers();
    try {
      const onStop = vi.fn();
      render(<DevJobCard card={card()} onStop={onStop} />);
      fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
      act(() => {
        vi.advanceTimersByTime(11_000);
      });
      fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
      expect(onStop).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows "Stopped by you" as the end state, not as a failure, with the saved branch', () => {
    render(
      <DevJobCard
        card={card({
          event: 'end',
          state: 'stopped_by_owner',
          ended: true,
          failure_reason: 'owner_stop',
          repo_url: 'https://github.com/example-org/page-abc',
          branch_url: 'https://github.com/example-org/page-abc/tree/job/1',
        })}
      />,
    );
    expect(screen.getByText('Stopped by you')).toBeDefined();
    expect(screen.queryByText(/owner_stop/)).toBeNull();
    expect(screen.getByRole('link', { name: /^branch$/i })).toBeDefined();
    expect(screen.getByText(/work so far is saved/i)).toBeDefined();
  });
});
