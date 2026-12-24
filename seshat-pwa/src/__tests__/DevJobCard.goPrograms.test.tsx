/**
 * Tests for the two programs of a finished Go job on the job card (FRE-1968, ADR-0159 Amendment 2, B8).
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

import { DevJobCard } from '@/components/DevJobCard';
import {
  programNoteText,
  programStartText,
  programSystemLabel,
} from '@/lib/devJobPrograms';
import { jobKindLabel, jobKindPhrase } from '@/lib/devJobKinds';
import type { DevJobCardData, DevJobProgram } from '@/lib/types';

const JOB = '22222222-2222-2222-2222-222222222222';
const LINUX: DevJobProgram = {
  system: 'linux-x86_64',
  file_name: 'hello-linux-x86_64',
  size_bytes: 2_300_000,
  sha256: 'ab'.repeat(32),
  libc_floor: null,
};
const MAC: DevJobProgram = {
  system: 'darwin-arm64',
  file_name: 'hello-darwin-arm64',
  size_bytes: 2_400_000,
  sha256: 'cd'.repeat(32),
  libc_floor: null,
};

function card(overrides: Partial<DevJobCardData> = {}): DevJobCardData {
  return {
    event: 'end',
    job_id: JOB,
    mode: 'build',
    kind: 'go',
    state: 'succeeded',
    ended: true,
    step: null,
    spend_usd: '0.250000',
    cap_usd: '2.360000',
    failure_reason: null,
    check_result: { passed: true, steps: [{ name: 'build', passed: true, messages: [] }] },
    repo: 'script-hello-1234abcd',
    repo_deleted_at: null,
    repo_url: 'https://github.com/example-org/script-hello-1234abcd',
    branch_url: null,
    result_artifact_id: null,
    main_moved: true,
    programs: [LINUX, MAC],
    program_note: null,
    ...overrides,
  };
}

beforeEach(() => {
  fetchDevJobProgram.mockReset();
});

describe('the words of a Go job', () => {
  it('names the kind', () => {
    expect(jobKindPhrase('go')).toBe('a Go program');
    expect(jobKindLabel('go')).toBe('Go program');
  });

  it('names both systems', () => {
    expect(programSystemLabel('linux-x86_64')).toContain('Linux');
    expect(programSystemLabel('darwin-arm64')).toBe('macOS, Apple silicon (M1 or newer)');
  });

  it('says how to start a Linux program in one sentence with no macOS words', () => {
    const text = programStartText('hello-linux-x86_64', 'linux-x86_64');
    expect(text).toBe('To start it: chmod +x hello-linux-x86_64, then ./hello-linux-x86_64');
    expect(text).not.toMatch(/macOS|Open Anyway/);
    expect(programStartText('x')).toBe('To start it: chmod +x x, then ./x');
  });

  it('says the steps of Apple for the first start of a Mac program', () => {
    const text = programStartText('hello-darwin-arm64', 'darwin-arm64');
    expect(text).toContain('chmod +x hello-darwin-arm64, then ./hello-darwin-arm64');
    expect(text).toContain('macOS blocks the first start');
    expect(text).toContain('System Settings, Privacy & Security');
    expect(text).toContain('Open Anyway');
    // The button is not there before the first blocked start, and macOS then asks for a secret.
    expect(text).toContain('only after that block');
    expect(text).toContain('password or Touch ID');
    // Two short sentences after the first line, not a manual.
    expect(text.split('. ').length).toBeLessThanOrEqual(4);
  });

  it('names the module in the note of a Go job that built no program', () => {
    expect(programNoteText('no_program', 'go')).toContain('name of the module');
    expect(programNoteText('no_program', 'rust')).toContain('name of the package');
    expect(programNoteText('no_program')).toContain('name of the package');
    expect(programNoteText('not_darwin_arm64', 'go')).toContain('macOS on Apple silicon');
  });
});

describe('the job card of a Go job that succeeded', () => {
  it('shows one download for each system, each with its own start text', () => {
    render(<DevJobCard card={card()} />);
    const blocks = screen.getAllByTestId('dev-job-program');
    expect(blocks).toHaveLength(2);
    expect(blocks[0]).toHaveTextContent('Program for Linux, x86-64');
    expect(blocks[0]).toHaveTextContent('hello-linux-x86_64');
    expect(blocks[0]).not.toHaveTextContent('Open Anyway');
    expect(blocks[0]).not.toHaveTextContent('glibc');
    expect(blocks[1]).toHaveTextContent('Program for macOS, Apple silicon');
    expect(blocks[1]).toHaveTextContent('hello-darwin-arm64');
    expect(blocks[1]).toHaveTextContent('Open Anyway');
    expect(blocks[1]).toHaveTextContent('SHA-256 ' + MAC.sha256);
    expect(screen.getByRole('button', { name: 'Download hello-darwin-arm64' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Download hello-linux-x86_64' })).toBeInTheDocument();
  });

  it('downloads the Mac file by its own system', async () => {
    fetchDevJobProgram.mockResolvedValue(new Blob(['x']));
    URL.createObjectURL = vi.fn(() => 'blob:x');
    URL.revokeObjectURL = vi.fn();
    render(<DevJobCard card={card()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Download hello-darwin-arm64' }));
    await waitFor(() => expect(fetchDevJobProgram).toHaveBeenCalledWith(JOB, 'darwin-arm64'));
  });

  it('shows the kind next to the state', () => {
    render(<DevJobCard card={card()} />);
    expect(screen.getByText('Go program')).toBeInTheDocument();
  });

  it('says why there is no download for a Go library', () => {
    render(<DevJobCard card={card({ programs: [], program_note: 'no_program' })} />);
    expect(screen.getByTestId('dev-job-program-note')).toHaveTextContent('name of the module');
    expect(screen.queryByTestId('dev-job-program')).not.toBeInTheDocument();
  });
});
