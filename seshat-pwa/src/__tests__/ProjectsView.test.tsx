/**
 * Tests for the Projects view (FRE-1976, ADR-0159 D8.3): the owner's jobs that have a repo.
 */

import { render, screen, fireEvent, within, waitFor } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach } from 'vitest';

const listDevJobs = vi.fn();
const deleteDevJobRepo = vi.fn();
vi.mock('@/lib/agui-client', async () => {
  const actual = await vi.importActual<typeof import('@/lib/agui-client')>('@/lib/agui-client');
  return {
    ...actual,
    listDevJobs: (...args: unknown[]) => listDevJobs(...args),
    deleteDevJobRepo: (...args: unknown[]) => deleteDevJobRepo(...args),
  };
});

import { ProjectsView } from '@/components/ProjectsView';

const REPO = 'page-click-counter-1234abcd';

function item(overrides: Record<string, unknown> = {}) {
  return {
    job_id: 'j-1',
    kind: 'page',
    mode: 'build',
    state: 'succeeded',
    repo: REPO,
    repo_url: `https://github.com/example-org/${REPO}`,
    created_at: '2026-12-20T10:00:00Z',
    ended_at: '2026-12-20T10:20:00Z',
    repo_deleted_at: null,
    spend_usd: '0.420000',
    can_delete: true,
    ...overrides,
  };
}

beforeEach(() => {
  listDevJobs.mockReset();
  deleteDevJobRepo.mockReset();
});

describe('ProjectsView', () => {
  it('lists name, kind, date, end state and a link to the repo', async () => {
    listDevJobs.mockResolvedValue([item(), item({ job_id: 'j-2', kind: 'rust', state: 'failed_check', repo: 'app-x-y-87654321', repo_url: 'https://github.com/example-org/app-x-y-87654321' })]);
    render(<ProjectsView />);
    const rows = await screen.findAllByRole('listitem');
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText(REPO)).toBeInTheDocument();
    expect(within(rows[0]).getByText('Page')).toBeInTheDocument();
    expect(within(rows[0]).getByText('Done')).toBeInTheDocument();
    expect(within(rows[0]).getByRole('link', { name: 'Repo' })).toHaveAttribute(
      'href',
      `https://github.com/example-org/${REPO}`,
    );
    expect(within(rows[1]).getByText('Rust program')).toBeInTheDocument();
    expect(within(rows[1]).getByText('Check failed')).toBeInTheDocument();
  });

  it('says so when there is no project', async () => {
    listDevJobs.mockResolvedValue([]);
    render(<ProjectsView />);
    expect(await screen.findByText('No projects yet.')).toBeInTheDocument();
  });

  it('shows the error text when the list fails', async () => {
    listDevJobs.mockRejectedValue(new Error('The coding agent is not running on this deployment.'));
    render(<ProjectsView />);
    expect(await screen.findByRole('alert')).toHaveTextContent('not running');
  });

  it('shows "Deleted by you" with no link and no button for a deleted repo', async () => {
    listDevJobs.mockResolvedValue([
      item({ repo_url: null, repo_deleted_at: '2026-12-24T09:30:00Z', can_delete: false }),
    ]);
    render(<ProjectsView />);
    const row = await screen.findByRole('listitem');
    expect(within(row).getByText(/Deleted by you/)).toBeInTheDocument();
    expect(within(row).queryByRole('link')).not.toBeInTheDocument();
    expect(within(row).queryByRole('button')).not.toBeInTheDocument();
  });

  it('offers no delete for a job that cannot be deleted now', async () => {
    listDevJobs.mockResolvedValue([item({ state: 'running', can_delete: false })]);
    render(<ProjectsView />);
    const row = await screen.findByRole('listitem');
    expect(within(row).queryByRole('button', { name: 'Delete repo' })).not.toBeInTheDocument();
  });

  it('asks twice, then marks every row of the same repo as deleted', async () => {
    listDevJobs.mockResolvedValue([
      item({ job_id: 'j-fix', mode: 'fix' }),
      item({ job_id: 'j-1' }),
      item({ job_id: 'j-3', repo: 'app-x-y-87654321', repo_url: 'https://github.com/example-org/app-x-y-87654321' }),
    ]);
    deleteDevJobRepo.mockResolvedValue({
      result: 'deleted',
      repo: REPO,
      repo_deleted_at: '2026-12-24T09:30:00Z',
      message: `Deleted the repo ${REPO}.`,
    });
    render(<ProjectsView />);
    const rows = await screen.findAllByRole('listitem');
    fireEvent.click(within(rows[1]).getByRole('button', { name: 'Delete repo' }));
    expect(deleteDevJobRepo).not.toHaveBeenCalled();
    expect(within(rows[1]).getByText(`Delete the repo ${REPO}?`)).toBeInTheDocument();
    fireEvent.click(within(rows[1]).getByRole('button', { name: 'Delete the repo' }));
    await waitFor(() => expect(deleteDevJobRepo).toHaveBeenCalledWith('j-1'));
    await waitFor(() => expect(within(rows[0]).getByText(/Deleted by you/)).toBeInTheDocument());
    expect(within(rows[1]).getByText(/Deleted by you/)).toBeInTheDocument();
    expect(within(rows[0]).queryByRole('link')).not.toBeInTheDocument();
    // The other repo is not touched.
    expect(within(rows[2]).getByRole('link', { name: 'Repo' })).toBeInTheDocument();
    expect(within(rows[2]).getByRole('button', { name: 'Delete repo' })).toBeInTheDocument();
  });

  it('says that GitHub no longer had the repo, when the server says so', async () => {
    listDevJobs.mockResolvedValue([item()]);
    deleteDevJobRepo.mockResolvedValue({
      result: 'already_gone',
      repo: REPO,
      repo_deleted_at: '2026-12-24T09:30:00Z',
      message: `GitHub no longer had the repo ${REPO}. It is marked as deleted.`,
    });
    render(<ProjectsView />);
    const row = await screen.findByRole('listitem');
    fireEvent.click(within(row).getByRole('button', { name: 'Delete repo' }));
    fireEvent.click(within(row).getByRole('button', { name: 'Delete the repo' }));
    expect(await within(row).findByText(/GitHub no longer had the repo/)).toBeInTheDocument();
  });
});
