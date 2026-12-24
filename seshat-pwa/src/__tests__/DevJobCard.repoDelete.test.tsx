/**
 * Tests for the delete of a job's repo on the job card (FRE-1976, ADR-0159 D8.3).
 */

import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach } from 'vitest';

vi.mock('@/components/ArtifactCard', () => ({
  ArtifactCard: ({ artifactId }: { artifactId: string }) => (
    <div data-testid="artifact-card">{artifactId}</div>
  ),
}));

const deleteDevJobRepo = vi.fn();
vi.mock('@/lib/agui-client', async () => {
  const actual = await vi.importActual<typeof import('@/lib/agui-client')>('@/lib/agui-client');
  return { ...actual, deleteDevJobRepo: (...args: unknown[]) => deleteDevJobRepo(...args) };
});

import { DevJobRepoError } from '@/lib/agui-client';
import { DevJobCard } from '@/components/DevJobCard';
import { parseDevJobCard } from '@/lib/dev-job';
import type { DevJobCardData } from '@/lib/types';

const REPO = 'page-click-counter-1234abcd';

function card(overrides: Partial<DevJobCardData> = {}): DevJobCardData {
  return {
    event: 'end',
    job_id: '11111111-1111-1111-1111-111111111111',
    mode: 'build',
    kind: 'page',
    state: 'succeeded',
    ended: true,
    step: null,
    spend_usd: '0.250000',
    cap_usd: '2.360000',
    failure_reason: null,
    check_result: null,
    repo: REPO,
    repo_deleted_at: null,
    repo_url: `https://github.com/example-org/${REPO}`,
    branch_url: `https://github.com/example-org/${REPO}/tree/job/x`,
    result_artifact_id: 'art-1',
    main_moved: true,
    ...overrides,
  };
}

beforeEach(() => deleteDevJobRepo.mockReset());

describe('DevJobCard — delete the repo', () => {
  it('offers the delete on an ended job that has a repo', () => {
    render(<DevJobCard card={card()} />);
    expect(screen.getByRole('button', { name: 'Delete repo' })).toBeInTheDocument();
  });

  it.each(['running', 'checking', 'queued'] as const)('offers no delete while the job is %s', (state) => {
    render(<DevJobCard card={card({ state, ended: false, repo_url: null, branch_url: null })} />);
    expect(screen.queryByRole('button', { name: 'Delete repo' })).not.toBeInTheDocument();
  });

  it('offers no delete when the card holds no repo name', () => {
    render(<DevJobCard card={card({ repo: undefined })} />);
    expect(screen.queryByRole('button', { name: 'Delete repo' })).not.toBeInTheDocument();
  });

  it('shows "Deleted by you" with the date and no link once the repo is deleted', () => {
    render(
      <DevJobCard
        card={card({ repo_deleted_at: '2026-12-24T09:30:00Z', repo_url: null, branch_url: null })}
      />,
    );
    expect(screen.getByText(/Deleted by you/)).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Repo' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Branch' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Delete repo' })).not.toBeInTheDocument();
    // The job, its cost and its page stay on the card.
    expect(screen.getByText('Done')).toBeInTheDocument();
    expect(screen.getByTestId('dev-job-spend')).toHaveTextContent('$0.25');
    expect(screen.getByTestId('artifact-card')).toBeInTheDocument();
  });

  it('asks twice, then shows "Deleted by you" and drops the links', async () => {
    deleteDevJobRepo.mockResolvedValue({
      result: 'deleted',
      repo: REPO,
      repo_deleted_at: '2026-12-24T09:30:00Z',
      message: `Deleted the repo ${REPO}.`,
    });
    render(<DevJobCard card={card()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete repo' }));
    expect(screen.getByText(`Delete the repo ${REPO}?`)).toBeInTheDocument();
    expect(deleteDevJobRepo).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Delete the repo' }));
    await waitFor(() => expect(screen.getByText(/Deleted by you/)).toBeInTheDocument());
    expect(deleteDevJobRepo).toHaveBeenCalledWith('11111111-1111-1111-1111-111111111111');
    expect(screen.queryByRole('link', { name: 'Repo' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Branch' })).not.toBeInTheDocument();
  });

  it('keeps the links and shows the reason when the delete is refused', async () => {
    deleteDevJobRepo.mockRejectedValueOnce(
      new DevJobRepoError(409, 'A job that uses this repo has not ended.'),
    );
    render(<DevJobCard card={card()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete repo' }));
    fireEvent.click(screen.getByRole('button', { name: 'Delete the repo' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('has not ended');
    expect(deleteDevJobRepo).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('link', { name: 'Repo' })).toBeInTheDocument();
    expect(screen.queryByText(/Deleted by you/)).not.toBeInTheDocument();
  });
});

describe('parseDevJobCard — the repo fields', () => {
  const base = {
    event: 'end',
    job_id: 'j',
    mode: 'build',
    state: 'succeeded',
    ended: true,
    step: null,
    spend_usd: '1',
    cap_usd: null,
    failure_reason: null,
    check_result: null,
    repo_url: null,
    result_artifact_id: null,
    main_moved: true,
  };

  it('reads the repo name and the deleted-on date', () => {
    const parsed = parseDevJobCard({ ...base, repo: REPO, repo_deleted_at: '2026-12-24T09:30:00Z' });
    expect(parsed?.repo).toBe(REPO);
    expect(parsed?.repo_deleted_at).toBe('2026-12-24T09:30:00Z');
  });

  it('takes a card from before the fields, and a bad value as none', () => {
    expect(parseDevJobCard(base)?.repo).toBeNull();
    expect(parseDevJobCard(base)?.repo_deleted_at).toBeNull();
    expect(parseDevJobCard({ ...base, repo: 5, repo_deleted_at: {} })?.repo).toBeNull();
    expect(parseDevJobCard({ ...base, repo_deleted_at: 7 })?.repo_deleted_at).toBeNull();
  });
});
