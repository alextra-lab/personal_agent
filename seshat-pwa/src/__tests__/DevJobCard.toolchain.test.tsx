/**
 * Tests for DevJobCard, stage 1 of the Rust and Go jobs (FRE-1963, ADR-0159 Amendment 2, B1, B3.2):
 * every kind but `page` is a toolchain kind, and the card says in plain words that the check
 * runs and ends by itself.
 */

import { fireEvent, render, screen } from '@testing-library/react';
import { vi, describe, it, expect } from 'vitest';

vi.mock('@/components/ArtifactCard', () => ({
  ArtifactCard: ({ artifactId }: { artifactId: string }) => (
    <div data-testid="artifact-card">{artifactId}</div>
  ),
}));

import { DevJobCard } from '@/components/DevJobCard';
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

const TOOLCHAIN_KINDS = ['python', 'rust', 'go'] as const;

describe('DevJobCard — a toolchain kind is every kind but page', () => {
  it.each(TOOLCHAIN_KINDS)('calls the check of a %s job a check of the program', (kind) => {
    render(<DevJobCard card={card({ kind, state: 'checking' })} />);
    expect(screen.getByText('Checking the program')).toBeDefined();
  });

  it('keeps the page wording for a page and for a card with no kind', () => {
    const { unmount } = render(<DevJobCard card={card({ kind: 'page', state: 'checking' })} />);
    expect(screen.getByText('Checking the page')).toBeDefined();
    unmount();
    render(<DevJobCard card={card({ state: 'checking' })} />);
    expect(screen.getByText('Checking the page')).toBeDefined();
  });

  it.each(TOOLCHAIN_KINDS)('says that the program of a %s job did not pass the check', (kind) => {
    render(
      <DevJobCard
        card={card({
          kind,
          state: 'failed_check',
          ended: true,
          failure_reason: 'check_failed',
          check_result: { passed: false, steps: [{ name: 'test', passed: false, messages: ['one test failed'] }] },
        })}
      />,
    );
    expect(screen.getByText('The program did not pass the check.')).toBeDefined();
  });

  it.each(TOOLCHAIN_KINDS)('says that main did not move for a %s job unless it moved', (kind) => {
    render(<DevJobCard card={card({ kind, state: 'failed', ended: true, main_moved: null })} />);
    expect(screen.getByText(/main did not move/i)).toBeDefined();
  });

  it.each(['rust', 'go'] as const)('lists the passed steps of a %s job', (kind) => {
    render(
      <DevJobCard
        card={card({
          kind,
          state: 'succeeded',
          ended: true,
          main_moved: true,
          check_result: {
            passed: true,
            steps: [
              { name: 'build', passed: true },
              { name: 'test', passed: true },
            ],
          },
        })}
      />,
    );
    expect(screen.getByText(/Check passed: build, test\./)).toBeDefined();
  });
});

describe('DevJobCard — the check cannot be stopped, and the card says so', () => {
  it.each([undefined, 'page', 'python', 'rust', 'go'] as const)(
    'says in the checking state of kind %s that the check ends by itself',
    (kind) => {
      render(<DevJobCard card={card({ kind, state: 'checking' })} onStop={() => undefined} />);
      expect(screen.getByText(/the check runs and ends by itself/i)).toBeDefined();
      expect(screen.queryByRole('button', { name: /stop job/i })).toBeNull();
    },
  );

  it('says nothing of the sort while the agent runs', () => {
    render(<DevJobCard card={card({ state: 'running' })} onStop={() => undefined} />);
    expect(screen.queryByText(/ends by itself/i)).toBeNull();
  });

  it('answers a tap on Stop after the agent has stopped with the same plain words', () => {
    const onStop = vi.fn();
    const { rerender } = render(<DevJobCard card={card()} onStop={onStop} />);
    fireEvent.click(screen.getByRole('button', { name: /stop job/i }));
    rerender(<DevJobCard card={card({ stop_answer: { result: 'finishing' } })} onStop={onStop} />);
    expect(screen.getByText(/saves the work and runs the check/i)).toBeDefined();
    expect(screen.getByText(/ends by itself/i)).toBeDefined();
    expect(screen.getByText(/cannot be stopped/i)).toBeDefined();
  });
});
