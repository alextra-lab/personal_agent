/**
 * Tests for the program download on the job card (FRE-1975, ADR-0159 D8.3, status update of 2026-12-24).
 */

import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach } from 'vitest';

vi.mock('@/components/ArtifactCard', () => ({
  ArtifactCard: ({ artifactId }: { artifactId: string }) => (
    <div data-testid="artifact-card">{artifactId}</div>
  ),
}));

const fetchDevJobProgram = vi.fn();
vi.mock('@/lib/agui-client', async () => {
  const actual = await vi.importActual<typeof import('@/lib/agui-client')>('@/lib/agui-client');
  return { ...actual, fetchDevJobProgram: (...args: unknown[]) => fetchDevJobProgram(...args) };
});

import { DevJobRepoError } from '@/lib/agui-client';
import { DevJobCard } from '@/components/DevJobCard';
import { RepoDeleteControl } from '@/components/RepoDeleteControl';
import { parseDevJobCard } from '@/lib/dev-job';
import type { DevJobCardData, DevJobProgram, DevJobState } from '@/lib/types';

const JOB = '11111111-1111-1111-1111-111111111111';
const HASH = 'ab'.repeat(32);
const PROGRAM: DevJobProgram = {
  system: 'linux-x86_64',
  file_name: 'prog-linux-x86_64',
  size_bytes: 1_500_000,
  sha256: HASH,
  libc_floor: '2.34',
};

function card(overrides: Partial<DevJobCardData> = {}): DevJobCardData {
  return {
    event: 'end',
    job_id: JOB,
    mode: 'build',
    kind: 'rust',
    state: 'succeeded',
    ended: true,
    step: null,
    spend_usd: '0.250000',
    cap_usd: '2.360000',
    failure_reason: null,
    check_result: { passed: true, steps: [{ name: 'build', passed: true, messages: [] }] },
    repo: 'lib-prog-1234abcd',
    repo_deleted_at: null,
    repo_url: 'https://github.com/example-org/lib-prog-1234abcd',
    branch_url: null,
    result_artifact_id: null,
    main_moved: true,
    programs: [PROGRAM],
    program_note: null,
    ...overrides,
  };
}

beforeEach(() => {
  fetchDevJobProgram.mockReset();
  URL.createObjectURL = vi.fn(() => 'blob:fake');
  URL.revokeObjectURL = vi.fn();
});

describe('DevJobCard — the program download', () => {
  it('shows the system, the file, its size, its hash, what it needs and how to start it', () => {
    render(<DevJobCard card={card()} />);
    const box = screen.getByTestId('dev-job-program');
    expect(box).toHaveTextContent('Linux, x86-64');
    expect(box).toHaveTextContent('prog-linux-x86_64');
    expect(box).toHaveTextContent('1.4 MB');
    expect(box).toHaveTextContent('Needs glibc 2.34 or newer.');
    expect(screen.getByTestId('dev-job-program-hash')).toHaveTextContent(`SHA-256 ${HASH}`);
    expect(screen.getByTestId('dev-job-program-start')).toHaveTextContent(
      'chmod +x prog-linux-x86_64, then ./prog-linux-x86_64',
    );
    expect(screen.getByRole('button', { name: 'Download prog-linux-x86_64' })).toBeInTheDocument();
  });

  it('says nothing about glibc when the file names no version', () => {
    render(<DevJobCard card={card({ programs: [{ ...PROGRAM, libc_floor: null }] })} />);
    expect(screen.getByTestId('dev-job-program')).not.toHaveTextContent('glibc');
  });

  it('names a system that it does not know by its code and still offers the file', () => {
    render(<DevJobCard card={card({ programs: [{ ...PROGRAM, system: 'macos-arm64' }] })} />);
    expect(screen.getByTestId('dev-job-program')).toHaveTextContent('macos-arm64');
    expect(screen.getByRole('button', { name: /Download/ })).toBeInTheDocument();
  });

  it('shows one download for each system when a job holds more than one program', () => {
    const second: DevJobProgram = { ...PROGRAM, system: 'macos-arm64', file_name: 'prog-macos-arm64' };
    render(<DevJobCard card={card({ programs: [PROGRAM, second] })} />);
    expect(screen.getAllByTestId('dev-job-program')).toHaveLength(2);
  });

  it('has no link to the file: the owner fetches it with the request headers', () => {
    render(<DevJobCard card={card()} />);
    for (const link of screen.queryAllByRole('link')) {
      expect(link.getAttribute('href') ?? '').not.toContain('/programs/');
    }
    expect(screen.getByRole('button', { name: /Download/ }).closest('a')).toBeNull();
  });

  it('downloads the file under its own name when the owner taps the button', async () => {
    fetchDevJobProgram.mockResolvedValue(new Blob(['ELF']));
    const clicked: string[] = [];
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(function (this: HTMLAnchorElement) {
        clicked.push(this.download);
      });
    render(<DevJobCard card={card()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Download prog-linux-x86_64' }));
    await waitFor(() => expect(clicked).toEqual(['prog-linux-x86_64']));
    expect(fetchDevJobProgram).toHaveBeenCalledWith(JOB, 'linux-x86_64');
    click.mockRestore();
  });

  it('shows the server text when the download is refused', async () => {
    fetchDevJobProgram.mockRejectedValue(new DevJobRepoError(404, 'No such program.'));
    render(<DevJobCard card={card()} />);
    fireEvent.click(screen.getByRole('button', { name: /Download/ }));
    expect(await screen.findByRole('alert')).toHaveTextContent('No such program.');
  });

  it.each([
    'failed',
    'failed_check',
    'cap_reached',
    'cost_unknown',
    'timed_out',
    'cancelled',
    'stopped_by_owner',
    'running',
    'checking',
  ] as DevJobState[])('shows no download while or after the job is %s', (state) => {
    // Even when a card carries a program, a job that did not succeed shows none.
    render(<DevJobCard card={card({ state, ended: state !== 'running' && state !== 'checking' })} />);
    expect(screen.queryByTestId('dev-job-program')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Download/ })).not.toBeInTheDocument();
  });

  it('shows no download once the owner deleted the repo', () => {
    render(<DevJobCard card={card({ repo_deleted_at: '2026-12-24T09:30:00Z', repo_url: null })} />);
    expect(screen.queryByTestId('dev-job-program')).not.toBeInTheDocument();
  });

  it('shows no download on an old card that has no programs field', () => {
    const old = card();
    delete (old as { programs?: unknown }).programs;
    render(<DevJobCard card={old} />);
    expect(screen.queryByTestId('dev-job-program')).not.toBeInTheDocument();
    expect(screen.getByText('Done')).toBeInTheDocument();
  });

  it('shows a page job and a Python job as before', () => {
    for (const kind of ['page', 'python'] as const) {
      const { unmount } = render(<DevJobCard card={card({ kind, programs: [], program_note: null })} />);
      expect(screen.queryByTestId('dev-job-program')).not.toBeInTheDocument();
      expect(screen.queryByTestId('dev-job-program-note')).not.toBeInTheDocument();
      unmount();
    }
  });

  it.each([
    ['no_program', 'no program that has the name of the package'],
    ['too_large', 'larger than 64 MB'],
    ['not_a_program', 'Seshat can use'],
    ['not_linux_x86_64', 'not for Linux x86-64'],
    ['unavailable', 'could not be saved'],
  ])('says why a job that succeeded has no download: %s', (code, text) => {
    render(<DevJobCard card={card({ programs: [], program_note: code })} />);
    expect(screen.getByTestId('dev-job-program-note')).toHaveTextContent(text);
    expect(screen.queryByTestId('dev-job-program')).not.toBeInTheDocument();
  });

  it('says nothing for a note that it does not know', () => {
    render(<DevJobCard card={card({ programs: [], program_note: 'something-new' })} />);
    expect(screen.queryByTestId('dev-job-program-note')).not.toBeInTheDocument();
  });
});

describe('parseDevJobCard — the programs', () => {
  const wire = (extra: Record<string, unknown>): Record<string, unknown> => ({
    event: 'end',
    job_id: JOB,
    mode: 'build',
    kind: 'rust',
    state: 'succeeded',
    ended: true,
    step: null,
    spend_usd: '0.1',
    cap_usd: '2',
    failure_reason: null,
    repo_url: null,
    result_artifact_id: null,
    main_moved: true,
    check_result: null,
    ...extra,
  });

  it('keeps the programs and the note of the card', () => {
    const parsed = parseDevJobCard(wire({ programs: [PROGRAM], program_note: null }));
    expect(parsed?.programs).toEqual([PROGRAM]);
    const noted = parseDevJobCard(wire({ programs: [], program_note: 'too_large' }));
    expect(noted?.program_note).toBe('too_large');
  });

  it('gives an empty list for a card with no field, and drops an entry that lacks a field', () => {
    expect(parseDevJobCard(wire({}))?.programs).toEqual([]);
    const bad = parseDevJobCard(
      wire({ programs: [{ system: 'linux-x86_64' }, 'x', null, PROGRAM, { ...PROGRAM, sha256: 5 }] }),
    );
    expect(bad?.programs).toEqual([PROGRAM]);
    expect(parseDevJobCard(wire({ programs: 'nope' }))?.programs).toEqual([]);
  });
});

describe('RepoDeleteControl — the text', () => {
  it('says that a program file that the job built is deleted too', () => {
    render(<RepoDeleteControl jobId={JOB} repo="lib-prog-1234abcd" onDeleted={() => undefined} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete repo' }));
    const text = screen.getByTestId('repo-delete-confirm').textContent ?? '';
    expect(text).toContain('A program file that the job built is deleted too');
    expect(text).toContain('you cannot download it again');
  });
});
