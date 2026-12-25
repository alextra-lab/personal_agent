/**
 * ADR-0123 T3 (FRE-936) — the live phase surface's rendering component.
 *
 * Covers: renders nothing when idle; the 4 terminal-state treatments;
 * concurrent children indented under their parent; an orphan child (parent
 * dropped by best-effort emission) still renders; escalating candour past
 * the threshold; ticking elapsed (AC-5 integration); and never a
 * progress bar / percentage (ADR §4 — explicitly forbidden).
 */

import { fireEvent, render, screen } from '@testing-library/react';
import { act } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

import { PhaseIndicator } from '@/components/PhaseIndicator';
import type { PhaseNode } from '@/lib/types';

function node(overrides: Partial<PhaseNode>): PhaseNode {
  return {
    phaseId: 'p1',
    phase: 'planning',
    detail: null,
    startedAt: '2026-07-25T10:00:00.000Z',
    state: 'running',
    parentId: null,
    endedAt: null,
    ...overrides,
  };
}

/** FRE-1996: the rows of finished steps stand in the list, which is closed until the owner opens it. */
function openList(): void {
  fireEvent.click(screen.getByRole('button', { name: /steps? done/ }));
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2026-07-25T10:00:05.000Z')); // +5s
});

afterEach(() => {
  vi.useRealTimers();
});

describe('PhaseIndicator', () => {
  it('renders nothing for an empty phase list', () => {
    const { container } = render(<PhaseIndicator phases={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('renders a running phase with a live elapsed counter', () => {
    render(<PhaseIndicator phases={[node({ state: 'running' })]} />);
    const row = screen.getByTestId('phase-p1');
    expect(row).toHaveAttribute('data-state', 'running');
    expect(row.textContent).toMatch(/5s/);
  });

  it('renders a completed phase with a checkmark treatment', () => {
    render(
      <PhaseIndicator
        phases={[node({ state: 'completed', endedAt: new Date('2026-07-25T10:00:03.000Z').getTime() })]}
      />,
    );
    openList();
    const row = screen.getByTestId('phase-p1');
    expect(row).toHaveAttribute('data-state', 'completed');
    expect(row.textContent).toMatch(/3s/);
  });

  it('renders a cancelled phase distinctly, not as a running spinner', () => {
    render(
      <PhaseIndicator
        phases={[node({ state: 'cancelled', endedAt: new Date('2026-07-25T10:00:02.000Z').getTime() })]}
      />,
    );
    const row = screen.getByTestId('phase-p1');
    expect(row).toHaveAttribute('data-state', 'cancelled');
    expect(row.textContent?.toLowerCase()).toContain('cancelled');
  });

  it('renders an error phase distinctly, not as a completed checkmark', () => {
    render(
      <PhaseIndicator
        phases={[node({ state: 'error', endedAt: new Date('2026-07-25T10:00:02.000Z').getTime() })]}
      />,
    );
    const row = screen.getByTestId('phase-p1');
    expect(row).toHaveAttribute('data-state', 'error');
    expect(row.textContent?.toLowerCase()).toContain('failed');
  });

  it('never renders a progress bar or a percentage (ADR §4 — explicitly forbidden)', () => {
    render(
      <PhaseIndicator
        phases={[node({ state: 'running', startedAt: '2026-07-25T09:58:00.000Z' })]}
      />,
    );
    expect(screen.queryByRole('progressbar')).toBeNull();
    expect(document.body.textContent).not.toMatch(/%/);
  });

  it('groups concurrent children under their parent, each independently stated', () => {
    const phases: PhaseNode[] = [
      node({ phaseId: 'e1', phase: 'expansion', state: 'running', detail: '2 sub-agents' }),
      node({ phaseId: 'c1', phase: 'sub_agent', parentId: 'e1', state: 'completed', detail: 'pricing history', endedAt: Date.now() }),
      node({ phaseId: 'c2', phase: 'sub_agent', parentId: 'e1', state: 'running', detail: 'competitor set' }),
    ];
    render(<PhaseIndicator phases={phases} />);
    openList();

    const parent = screen.getByTestId('phase-e1');
    const child1 = screen.getByTestId('phase-c1');
    const child2 = screen.getByTestId('phase-c2');

    expect(parent).toHaveAttribute('data-state', 'running');
    expect(child1).toHaveAttribute('data-state', 'completed');
    expect(child2).toHaveAttribute('data-state', 'running');
    // Children render nested inside their parent's subtree.
    expect(parent.contains(child1)).toBe(true);
    expect(parent.contains(child2)).toBe(true);
  });

  it('renders an orphan child (parent never arrived — dropped by best-effort emission) as top-level rather than silently disappearing', () => {
    render(
      <PhaseIndicator
        phases={[node({ phaseId: 'c1', phase: 'sub_agent', parentId: 'missing-parent', state: 'running' })]}
      />,
    );
    expect(screen.getByTestId('phase-c1')).toBeInTheDocument();
  });

  it('FRE-937 (master PR #758 bounce): repeated synthesis phases within one turn render distinct, legible rows, not the same generic label N times', () => {
    const phases: PhaseNode[] = [
      node({ phaseId: 's1', phase: 'synthesis', detail: 'round 1', state: 'completed', endedAt: new Date('2026-07-25T10:00:10.000Z').getTime() }),
      node({ phaseId: 's2', phase: 'synthesis', detail: 'round 2', state: 'running' }),
    ];
    render(<PhaseIndicator phases={phases} />);
    openList();

    const first = screen.getByTestId('phase-s1').textContent ?? '';
    const second = screen.getByTestId('phase-s2').textContent ?? '';
    expect(first).toContain('round 1');
    expect(second).toContain('round 2');
    expect(first).not.toBe(second);
  });

  it('adds escalating-candour static text once a running phase exceeds the threshold', () => {
    const { rerender } = render(
      <PhaseIndicator phases={[node({ state: 'running', startedAt: '2026-07-25T10:00:00.000Z' })]} />,
    );
    // At +5s (below the 60s threshold): no candour text yet.
    expect(screen.getByTestId('phase-p1').textContent).not.toMatch(/take/i);

    act(() => {
      vi.setSystemTime(new Date('2026-07-25T10:02:10.000Z')); // +130s
    });
    rerender(<PhaseIndicator phases={[node({ state: 'running', startedAt: '2026-07-25T10:00:00.000Z' })]} />);
    // The component's own ticking interval also fires; advance it explicitly.
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(screen.getByTestId('phase-p1').textContent).toMatch(/take/i);
  });

  it('AC-5: the displayed elapsed value advances at two sampled instants ≥30s apart, without a remount', () => {
    render(<PhaseIndicator phases={[node({ state: 'running', startedAt: '2026-07-25T10:00:00.000Z' })]} />);

    const readSeconds = (): number => {
      const match = screen.getByTestId('phase-p1').textContent?.match(/(\d+)s/);
      return match ? Number(match[1]) : NaN;
    };

    const first = readSeconds(); // ~5s
    act(() => {
      vi.setSystemTime(new Date('2026-07-25T10:00:40.000Z')); // +40s from start
      vi.advanceTimersByTime(1000); // let the ticking interval fire
    });
    const second = readSeconds();

    expect(second).toBeGreaterThan(first);
    expect(second - first).toBeGreaterThanOrEqual(30);
  });
});

describe('PhaseIndicator, a turn with many steps (FRE-1996)', () => {
  const done = (id: string, detail: string) =>
    node({ phaseId: id, phase: 'synthesis', detail, state: 'completed', endedAt: new Date('2026-07-25T10:00:03.000Z').getTime() });

  it('closed: shows the running step and the count of finished steps, and no row of a finished step', () => {
    render(<PhaseIndicator phases={[done('a', 'round 1'), done('b', 'round 2'), node({ phaseId: 'c', phase: 'synthesis', detail: 'round 3' })]} />);
    expect(screen.getByTestId('phase-c')).toHaveAttribute('data-state', 'running');
    expect(screen.getByRole('button', { name: '2 steps done' })).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('phase-a')).toBeNull();
    expect(screen.queryByTestId('phase-b')).toBeNull();
  });

  it('says "1 step done" in the singular', () => {
    render(<PhaseIndicator phases={[done('a', 'round 1')]} />);
    expect(screen.getByRole('button', { name: '1 step done' })).toBeInTheDocument();
  });

  it('a tap opens the list, and a second tap closes it; the control states it', () => {
    render(<PhaseIndicator phases={[done('a', 'round 1'), node({ phaseId: 'c', phase: 'synthesis', detail: 'round 3' })]} />);
    const toggle = screen.getByRole('button', { name: /steps? done/ });

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByTestId('phase-a')).toBeInTheDocument();
    expect(screen.getByTestId('phase-list')).toBeInTheDocument();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('phase-a')).toBeNull();
    expect(screen.queryByTestId('phase-list')).toBeNull();
  });

  it('several helpers at the same time: one line with their number and the time', () => {
    const phases: PhaseNode[] = [
      node({ phaseId: 'e', phase: 'expansion', detail: '3 helpers' }),
      node({ phaseId: 'h1', phase: 'sub_agent', parentId: 'e', detail: 'Survey of harbor records' }),
      node({ phaseId: 'h2', phase: 'sub_agent', parentId: 'e', detail: 'Tally of lantern prices' }),
      node({ phaseId: 'h3', phase: 'sub_agent', parentId: 'e', detail: 'Map of ferry routes' }),
    ];
    render(<PhaseIndicator phases={phases} />);
    const line = screen.getByTestId('phase-helpers');
    expect(line.textContent).toMatch(/3 helpers work/);
    expect(line.textContent).toMatch(/5s/);
    expect(screen.queryByTestId('phase-h1')).toBeNull();
    // No finished step yet: nothing to open.
    expect(screen.queryByRole('button', { name: /steps? done/ })).toBeNull();
  });

  it('a failed or cancelled step shows without opening the list', () => {
    const at = new Date('2026-07-25T10:00:02.000Z').getTime();
    render(
      <PhaseIndicator
        phases={[
          done('a', 'round 1'),
          node({ phaseId: 'bad', phase: 'artifact_build', state: 'error', endedAt: at }),
          node({ phaseId: 'stop', phase: 'sub_agent', detail: 'Map of ferry routes', state: 'cancelled', endedAt: at }),
        ]}
      />,
    );
    expect(screen.getByTestId('phase-bad')).toHaveAttribute('data-state', 'error');
    expect(screen.getByTestId('phase-stop')).toHaveAttribute('data-state', 'cancelled');
    expect(screen.getByRole('button', { name: '1 step done' })).toHaveAttribute('aria-expanded', 'false');
  });

  it('"Waiting for your choice" as the running step shows in the closed form', () => {
    render(<PhaseIndicator phases={[done('a', 'round 1'), node({ phaseId: 'w', phase: 'waiting_for_choice' })]} />);
    expect(screen.getByTestId('phase-w').textContent).toContain('Waiting for your choice');
  });

  it('the list starts closed for each turn', () => {
    const turn = [done('a', 'round 1'), node({ phaseId: 'c', phase: 'synthesis', detail: 'round 3' })];
    const { rerender } = render(<PhaseIndicator phases={turn} />);
    openList();
    expect(screen.getByTestId('phase-list')).toBeInTheDocument();

    // A new turn clears the phases, then new ones arrive.
    rerender(<PhaseIndicator phases={[]} />);
    rerender(<PhaseIndicator phases={turn} />);
    expect(screen.queryByTestId('phase-list')).toBeNull();
    expect(screen.getByRole('button', { name: /steps? done/ })).toHaveAttribute('aria-expanded', 'false');
  });
});
