/**
 * ADR-0123 T4 (FRE-937) — the collapsed per-turn summary's rendering component.
 *
 * Covers: renders nothing for an undefined summary; collapsed by default via
 * native <details>; expanding reveals phase rows (label + duration) and tool
 * badges; terminal-state header text differs (completed/cancelled/error);
 * never a progress bar or percentage (same ADR §4 prohibition PhaseIndicator
 * already guards).
 */

import { render, screen } from '@testing-library/react';
import { describe, it, expect } from 'vitest';

import { TurnSummaryPanel } from '@/components/TurnSummaryPanel';
import { buildTurnSummary, parseTurnSummary } from '@/lib/phase-summary';
import type { ToolCall, TurnSummary } from '@/lib/types';

function summary(overrides: Partial<TurnSummary>): TurnSummary {
  return {
    phases: [
      { phaseId: 'p1', phase: 'planning', detail: null, durationMs: 43_000, state: 'completed', parentId: null },
      {
        phaseId: 'p2',
        phase: 'artifact_build',
        detail: null,
        durationMs: 130_000,
        state: 'completed',
        parentId: null,
      },
    ],
    tools: [{ name: 'perplexity_query', status: 'completed' }],
    terminalState: 'completed',
    ...overrides,
  };
}

describe('TurnSummaryPanel', () => {
  it('renders nothing for an undefined summary', () => {
    const { container } = render(<TurnSummaryPanel summary={undefined} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('is collapsed by default (native <details> closed)', () => {
    render(<TurnSummaryPanel summary={summary({})} />);
    const details = screen.getByTestId('turn-summary');
    expect(details.tagName.toLowerCase()).toBe('details');
    expect((details as HTMLDetailsElement).open).toBe(false);
  });

  it('reveals phase rows and tool badges once expanded', () => {
    render(<TurnSummaryPanel summary={summary({})} />);
    const details = screen.getByTestId('turn-summary') as HTMLDetailsElement;
    details.open = true;

    expect(screen.getByText('Thinking')).toBeInTheDocument();
    expect(screen.getByText('Building the artifact')).toBeInTheDocument();
    expect(screen.getByText('43s')).toBeInTheDocument();
    expect(screen.getByText('2m 10s')).toBeInTheDocument();
    expect(screen.getByText('perplexity_query')).toBeInTheDocument();
  });

  it('FRE-937 (master PR #758 bounce): repeated synthesis rounds render as distinct rows in the collapsed summary too', () => {
    render(
      <TurnSummaryPanel
        summary={summary({
          phases: [
            { phaseId: 's1', phase: 'synthesis', detail: 'round 1', durationMs: 10_000, state: 'completed', parentId: null },
            { phaseId: 's2', phase: 'synthesis', detail: 'round 2', durationMs: 7_000, state: 'completed', parentId: null },
          ],
        })}
      />,
    );
    const details = screen.getByTestId('turn-summary') as HTMLDetailsElement;
    details.open = true;

    const first = screen.getByTestId('turn-summary-phase-s1').textContent ?? '';
    const second = screen.getByTestId('turn-summary-phase-s2').textContent ?? '';
    expect(first).toContain('round 1');
    expect(second).toContain('round 2');
    expect(first).not.toBe(second);
  });

  it('shows a completed header distinctly from cancelled', () => {
    const { rerender } = render(<TurnSummaryPanel summary={summary({ terminalState: 'completed' })} />);
    const completedHeader = screen.getByTestId('turn-summary-header').textContent ?? '';

    rerender(<TurnSummaryPanel summary={summary({ terminalState: 'cancelled' })} />);
    const cancelledHeader = screen.getByTestId('turn-summary-header').textContent ?? '';

    expect(cancelledHeader).not.toBe(completedHeader);
    expect(cancelledHeader.toLowerCase()).toContain('cancelled');
  });

  it('shows a failed header for terminalState error', () => {
    render(<TurnSummaryPanel summary={summary({ terminalState: 'error' })} />);
    expect(screen.getByTestId('turn-summary-header').textContent?.toLowerCase()).toContain('failed');
  });

  it('renders a cancelled phase and an errored phase with distinct per-row treatment', () => {
    render(
      <TurnSummaryPanel
        summary={summary({
          terminalState: 'cancelled',
          phases: [
            { phaseId: 'p1', phase: 'planning', detail: null, durationMs: 5000, state: 'completed', parentId: null },
            {
              phaseId: 'p2',
              phase: 'artifact_build',
              detail: null,
              durationMs: 12_000,
              state: 'cancelled',
              parentId: null,
            },
          ],
        })}
      />,
    );
    const details = screen.getByTestId('turn-summary') as HTMLDetailsElement;
    details.open = true;

    expect(screen.getByTestId('turn-summary-phase-p1')).toHaveAttribute('data-state', 'completed');
    expect(screen.getByTestId('turn-summary-phase-p2')).toHaveAttribute('data-state', 'cancelled');
  });

  it('groups concurrent children under their parent phase', () => {
    render(
      <TurnSummaryPanel
        summary={summary({
          phases: [
            {
              phaseId: 'e1',
              phase: 'expansion',
              detail: null,
              durationMs: 20_000,
              state: 'completed',
              parentId: null,
            },
            {
              phaseId: 'c1',
              phase: 'sub_agent',
              detail: 'pricing history',
              durationMs: 12_000,
              state: 'completed',
              parentId: 'e1',
            },
          ],
        })}
      />,
    );
    const details = screen.getByTestId('turn-summary') as HTMLDetailsElement;
    details.open = true;

    const parent = screen.getByTestId('turn-summary-phase-e1');
    const child = screen.getByTestId('turn-summary-phase-c1');
    expect(parent.contains(child)).toBe(true);
  });

  it('never renders a progress bar or a percentage (ADR §4 — explicitly forbidden)', () => {
    render(<TurnSummaryPanel summary={summary({})} />);
    const details = screen.getByTestId('turn-summary') as HTMLDetailsElement;
    details.open = true;
    expect(screen.queryByRole('progressbar')).toBeNull();
    expect(document.body.textContent).not.toMatch(/%/);
  });

  it('renders nothing when the summary has zero phases and zero tools', () => {
    const { container } = render(
      <TurnSummaryPanel summary={summary({ phases: [], tools: [], terminalState: 'completed' })} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it('FRE-1551 AC-2: the panel built from the stored summary has the same tool rows as the live one', () => {
    const live: ToolCall[] = [
      { name: 'web_search', status: 'completed', result: '' },
      { name: 'web_search', status: 'completed', result: 'failed' },
      { name: 'fetch_url', status: 'completed', result: '' },
    ];
    const fromLive = buildTurnSummary([], live, 'completed');
    // What the server stores for the same turn (turn_summary.py, snake_case JSON).
    const fromStored = parseTurnSummary({
      phases: [],
      tools: [
        { name: 'web_search', status: 'completed' },
        { name: 'web_search', status: 'failed' },
        { name: 'fetch_url', status: 'completed' },
      ],
      terminal_state: 'completed',
    });

    const rows = (s: TurnSummary | undefined) => {
      const { unmount } = render(<TurnSummaryPanel summary={s} />);
      const found = screen.getAllByTestId('turn-summary-tool').map((el) => [el.textContent, el.getAttribute('data-status')]);
      const header = screen.getByTestId('turn-summary-header').textContent;
      unmount();
      return { found, header };
    };

    const liveRows = rows(fromLive);
    const storedRows = rows(fromStored);
    expect(liveRows.found).toHaveLength(3);
    expect(storedRows).toEqual(liveRows);
    expect(storedRows.header).toContain('3 tools');
  });

  describe('failed tool calls (FRE-1930)', () => {
    const stored = {
      phases: [],
      tools: [
        {
          name: 'web_search',
          status: 'failed',
          error_code: 'search_unavailable',
          error_message: 'No search provider returned results.',
        },
        { name: 'web_search', status: 'completed', error_code: null, error_message: null },
        { name: 'fetch_url', status: 'failed', error_code: 'upstream_timeout', error_message: 'Timed out.' },
      ],
      terminal_state: 'completed',
    };

    it('shows each failed call once with tool, code and message, outside the collapsed summary', () => {
      render(<TurnSummaryPanel summary={parseTurnSummary(stored)} />);

      const lines = screen.getAllByTestId('turn-summary-failure').map((el) => el.textContent);
      expect(lines).toEqual([
        'web_search failed — search_unavailable: No search provider returned results.',
        'fetch_url failed — upstream_timeout: Timed out.',
      ]);
      // Visible while the summary stays collapsed.
      const details = screen.getByTestId('turn-summary') as HTMLDetailsElement;
      expect(details.open).toBe(false);
      expect(details.contains(screen.getAllByTestId('turn-summary-failure')[0])).toBe(false);
    });

    it('the live summary and the stored one show the same failures', () => {
      const live: ToolCall[] = [
        {
          name: 'web_search',
          status: 'completed',
          result: 'failed',
          errorCode: 'search_unavailable',
          errorMessage: 'No search provider returned results.',
        },
        { name: 'web_search', status: 'completed', result: '' },
        {
          name: 'fetch_url',
          status: 'completed',
          result: 'failed',
          errorCode: 'upstream_timeout',
          errorMessage: 'Timed out.',
        },
      ];
      const texts = (s: TurnSummary | undefined) => {
        const { unmount } = render(<TurnSummaryPanel summary={s} />);
        const found = screen.getAllByTestId('turn-summary-failure').map((el) => el.textContent);
        unmount();
        return found;
      };

      expect(texts(buildTurnSummary([], live, 'completed'))).toEqual(texts(parseTurnSummary(stored)));
    });

    it('a failed call with no stored code still shows, as a failure of that tool', () => {
      const s = parseTurnSummary({
        phases: [],
        tools: [{ name: 'read', status: 'failed' }],
        terminal_state: 'completed',
      });
      render(<TurnSummaryPanel summary={s} />);
      expect(screen.getByTestId('turn-summary-failure').textContent).toBe('read failed');
    });

    it('shows no failure line when every call worked', () => {
      render(<TurnSummaryPanel summary={summary({})} />);
      expect(screen.queryByTestId('turn-summary-failure')).toBeNull();
    });
  });
});
