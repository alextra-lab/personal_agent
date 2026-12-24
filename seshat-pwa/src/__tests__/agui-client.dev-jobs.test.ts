/**
 * Tests for the dev-job repo helpers (FRE-1976, ADR-0159 D8.3).
 *
 * The endpoints are in src/personal_agent/service/dev_jobs_router.py. The delete names the job and
 * nothing else: the server finds the repo from the job row. A failure carries the server's text.
 */

import { vi, describe, it, expect, afterEach } from 'vitest';

import { DevJobRepoError, deleteDevJobRepo, listDevJobs } from '@/lib/agui-client';

function mockFetchOnce(status: number, body: unknown = null) {
  const fn = vi.fn().mockResolvedValue({
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn().mockImplementation(async () => {
      if (body === null) throw new SyntaxError('no body');
      return body;
    }),
  });
  vi.stubGlobal('fetch', fn);
  return fn;
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('listDevJobs', () => {
  it('GETs the list and returns the items', async () => {
    const items = [{ job_id: 'j-1', repo: 'page-a-b-12345678' }];
    const fn = mockFetchOnce(200, { items });
    expect(await listDevJobs()).toEqual(items);
    const [url, opts] = fn.mock.calls[0];
    expect(String(url)).toMatch(/\/api\/v1\/dev-jobs$/);
    expect(opts.method ?? 'GET').toBe('GET');
  });

  it('throws with the status when the list fails', async () => {
    mockFetchOnce(503, { detail: 'The coding agent is not running on this deployment.' });
    await expect(listDevJobs()).rejects.toThrow('The coding agent is not running');
  });
});

describe('deleteDevJobRepo', () => {
  it('sends DELETE for the job with no body, so the client names no repo', async () => {
    const done = {
      result: 'deleted',
      repo: 'page-a-b-12345678',
      repo_deleted_at: '2026-12-24T09:30:00Z',
      message: 'Deleted the repo page-a-b-12345678.',
    };
    const fn = mockFetchOnce(200, done);
    expect(await deleteDevJobRepo('j-1')).toEqual(done);
    const [url, opts] = fn.mock.calls[0];
    expect(String(url)).toMatch(/\/api\/v1\/dev-jobs\/j-1\/repo$/);
    expect(opts.method).toBe('DELETE');
    expect(opts.body).toBeUndefined();
  });

  it('encodes the job id', async () => {
    const fn = mockFetchOnce(200, {});
    await deleteDevJobRepo('a/b');
    expect(String(fn.mock.calls[0][0])).toContain('/dev-jobs/a%2Fb/repo');
  });

  it.each([
    [409, 'A job that uses this repo has not ended. Try again when it ends.'],
    [502, 'GitHub refused the deletion. The organization may block it. Nothing changed. GitHub repo deletion failed with HTTP 403'],
    [404, 'No repo of yours matches this job.'],
  ])('throws a DevJobRepoError with the server text on %i', async (status, detail) => {
    mockFetchOnce(status, { detail });
    const error = await deleteDevJobRepo('j-1').catch((e: unknown) => e);
    expect(error).toBeInstanceOf(DevJobRepoError);
    expect((error as DevJobRepoError).status).toBe(status);
    expect((error as DevJobRepoError).message).toBe(detail);
  });

  it('names the status when the body has no text', async () => {
    mockFetchOnce(500);
    await expect(deleteDevJobRepo('j-1')).rejects.toThrow('500');
  });
});
