/**
 * FRE-1966 (ADR-0159 Amendment 2, B8, criterion 2): the approval card and the job card name the
 * kind of the job in plain words.
 */

import { render, screen } from '@testing-library/react';
import { vi, describe, it, expect } from 'vitest';

vi.mock('@/components/ArtifactCard', () => ({
  ArtifactCard: ({ artifactId }: { artifactId: string }) => (
    <div data-testid="artifact-card">{artifactId}</div>
  ),
}));

import { ApprovalModal } from '@/components/ApprovalModal';
import { DevJobCard } from '@/components/DevJobCard';
import { jobKindLabel, jobKindPhrase } from '@/lib/devJobKinds';
import type { DevJobCardData, ToolApprovalRequestData } from '@/lib/types';

function card(overrides: Partial<DevJobCardData> = {}): DevJobCardData {
  return {
    event: 'state',
    job_id: '22222222-2222-2222-2222-222222222222',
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

function request(tool: string, args: Record<string, unknown>): ToolApprovalRequestData {
  return {
    request_id: 'req-1966',
    trace_id: 'trace-1966',
    tool,
    args,
    risk_level: 'high',
    reason: 'Starts a development agent job.',
    expires_at: new Date(Date.now() + 60_000).toISOString(),
    worker: null,
    session_option: false,
  };
}

function renderApproval(data: ToolApprovalRequestData) {
  render(<ApprovalModal data={data} onApprove={vi.fn()} onApproveSession={vi.fn()} onDeny={vi.fn()} />);
}

describe('the kind in plain words', () => {
  it.each([
    ['page', 'an interactive page', 'Page'],
    ['python', 'a Python program', 'Python program'],
    ['rust', 'a Rust program', 'Rust program'],
    ['go', 'a Go program', 'Go program'],
  ])('names %s', (kind, phrase, label) => {
    expect(jobKindPhrase(kind)).toBe(phrase);
    expect(jobKindLabel(kind)).toBe(label);
  });

  it.each([undefined, null, 3, '', 'constructor', 'toString', 'cobol'])(
    'says nothing for %s',
    (kind) => {
      expect(jobKindPhrase(kind)).toBeNull();
      expect(jobKindLabel(kind)).toBeNull();
    },
  );
});

describe('the approval card of a dev job', () => {
  it.each([
    ['rust', 'This job builds a Rust program.'],
    ['python', 'This job builds a Python program.'],
    ['page', 'This job builds an interactive page.'],
  ])('says in words what a %s job builds', (kind, sentence) => {
    renderApproval(request('start_dev_job', { task: 'Build it.', mode: 'build', kind }));
    expect(screen.getByTestId('approval-job-kind').textContent).toBe(sentence);
  });

  it('shows the kind in the exact arguments as well', () => {
    renderApproval(request('start_dev_job', { task: 'Build it.', mode: 'build', kind: 'rust' }));
    expect(screen.getByLabelText('Tool arguments').textContent).toContain('"kind": "rust"');
  });

  it('adds no sentence to the card of another tool, or of a call with no kind', () => {
    renderApproval(request('bash', { kind: 'rust' }));
    expect(screen.queryByTestId('approval-job-kind')).toBeNull();
  });

  it('adds no sentence when the kind is not one that Seshat knows', () => {
    renderApproval(request('start_dev_job', { task: 'x', mode: 'build', kind: 'cobol' }));
    expect(screen.queryByTestId('approval-job-kind')).toBeNull();
  });
});

describe('the job card', () => {
  it.each([
    ['rust', 'Rust program'],
    ['python', 'Python program'],
    ['page', 'Page'],
  ] as const)('names the kind of a %s job', (kind, label) => {
    render(<DevJobCard card={card({ kind })} />);
    expect(screen.getByTestId('dev-job-kind').textContent).toBe(label);
  });

  it('names no kind on an older card that has none', () => {
    render(<DevJobCard card={card()} />);
    expect(screen.queryByTestId('dev-job-kind')).toBeNull();
  });
});
