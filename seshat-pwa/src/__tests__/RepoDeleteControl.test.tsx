/**
 * Tests for the delete control of a job's repo (FRE-1976, ADR-0159 D8.3).
 *
 * AC-2: a deletion needs a second tap, and the text names the repo.
 * AC-5: when the server refuses, the control shows the reason and the owner can try again.
 */

import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach } from 'vitest';

const deleteDevJobRepo = vi.fn();
vi.mock('@/lib/agui-client', async () => {
  const actual = await vi.importActual<typeof import('@/lib/agui-client')>('@/lib/agui-client');
  return { ...actual, deleteDevJobRepo: (...args: unknown[]) => deleteDevJobRepo(...args) };
});

import { DevJobRepoError } from '@/lib/agui-client';
import { RepoDeleteControl } from '@/components/RepoDeleteControl';

const REPO = 'page-click-counter-1234abcd';
const DONE = {
  result: 'deleted',
  repo: REPO,
  repo_deleted_at: '2026-12-24T09:30:00Z',
  message: `Deleted the repo ${REPO}.`,
};

beforeEach(() => deleteDevJobRepo.mockReset());

describe('RepoDeleteControl', () => {
  it('shows one button first and sends nothing', () => {
    render(<RepoDeleteControl jobId="j-1" repo={REPO} onDeleted={vi.fn()} />);
    expect(screen.getByRole('button', { name: 'Delete repo' })).toBeInTheDocument();
    expect(screen.queryByText(/Delete the repo/)).not.toBeInTheDocument();
    expect(deleteDevJobRepo).not.toHaveBeenCalled();
  });

  it('asks again on the first tap, names the repo, and sends nothing yet', () => {
    render(<RepoDeleteControl jobId="j-1" repo={REPO} onDeleted={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete repo' }));
    expect(screen.getByText(`Delete the repo ${REPO}?`)).toBeInTheDocument();
    expect(deleteDevJobRepo).not.toHaveBeenCalled();
  });

  it('says what stays and what GitHub can restore, as the GitHub docs state it', () => {
    render(<RepoDeleteControl jobId="j-1" repo={REPO} onDeleted={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete repo' }));
    const text = screen.getByTestId('repo-delete-confirm').textContent ?? '';
    expect(text).toContain('90 days');
    expect(text).toContain('owner of the GitHub organization');
    expect(text).toContain('Seshat cannot restore it');
    expect(text).toContain('The job, its cost and its history stay');
    expect(text).toContain('A published page stays');
  });

  it('keeps the repo and sends nothing when the owner taps Keep', () => {
    render(<RepoDeleteControl jobId="j-1" repo={REPO} onDeleted={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete repo' }));
    fireEvent.click(screen.getByRole('button', { name: 'Keep repo' }));
    expect(screen.getByRole('button', { name: 'Delete repo' })).toBeInTheDocument();
    expect(deleteDevJobRepo).not.toHaveBeenCalled();
  });

  it('sends the delete once for the job, on the second tap, and reports the result', async () => {
    deleteDevJobRepo.mockResolvedValue(DONE);
    const onDeleted = vi.fn();
    render(<RepoDeleteControl jobId="j-1" repo={REPO} onDeleted={onDeleted} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete repo' }));
    const confirm = screen.getByRole('button', { name: 'Delete the repo' });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    await waitFor(() => expect(onDeleted).toHaveBeenCalledWith(DONE));
    expect(deleteDevJobRepo).toHaveBeenCalledTimes(1);
    expect(deleteDevJobRepo).toHaveBeenCalledWith('j-1');
  });

  it('shows the server reason and lets the owner try again when the delete is refused', async () => {
    const reason = 'GitHub refused the deletion. The organization may block it. Nothing changed.';
    deleteDevJobRepo.mockRejectedValueOnce(new DevJobRepoError(502, reason));
    const onDeleted = vi.fn();
    render(<RepoDeleteControl jobId="j-1" repo={REPO} onDeleted={onDeleted} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete repo' }));
    fireEvent.click(screen.getByRole('button', { name: 'Delete the repo' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(reason);
    expect(onDeleted).not.toHaveBeenCalled();
    deleteDevJobRepo.mockResolvedValueOnce(DONE);
    fireEvent.click(screen.getByRole('button', { name: 'Delete the repo' }));
    await waitFor(() => expect(onDeleted).toHaveBeenCalledWith(DONE));
  });

  it('shows a text for a failure that has no server text', async () => {
    deleteDevJobRepo.mockRejectedValueOnce(new TypeError('network down'));
    render(<RepoDeleteControl jobId="j-1" repo={REPO} onDeleted={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete repo' }));
    fireEvent.click(screen.getByRole('button', { name: 'Delete the repo' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not delete the repo');
  });
});
