/**
 * Tests of the outline list and of the drawer link (FRE-2004, stage 2). Invented data only.
 */

import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { OutlinesNavLink } from '@/components/OutlinesNavLink';
import { OutlinesView, countsLine } from '@/components/OutlinesView';
import type { OutlineSummary } from '@/lib/outlines';
import { entry, installFakeServer } from './outline-fake-server';

const SUMMARY: OutlineSummary = {
  id: '11111111-1111-4111-8111-111111111111',
  title: 'My life',
  visibility: 'private',
  mine: true,
  created_at: '2026-01-01T10:00:00Z',
  updated_at: '2026-01-02T10:00:00Z',
  entries: 12,
  open_questions: 2,
  open_contradictions: 1,
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('OutlinesView', () => {
  it('lists the outlines with their counts, and marks the one that is shared with the person', async () => {
    const server = installFakeServer([entry(1)]);
    server.summaries = [SUMMARY, { ...SUMMARY, id: '22222222-2222-4222-8222-222222222222', title: 'A shared one', mine: false, entries: 1, open_questions: 0, open_contradictions: 0 }];
    render(<OutlinesView />);
    const rows = await screen.findAllByRole('listitem');
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText('My life')).toBeInTheDocument();
    expect(within(rows[0]).getByText('12 entries · 2 open questions · 1 contradiction')).toBeInTheDocument();
    expect(within(rows[0]).getByRole('link')).toHaveAttribute('href', `/outlines/${SUMMARY.id}`);
    expect(within(rows[1]).getByText('Shared with you')).toBeInTheDocument();
    expect(within(rows[1]).getByText('1 entry')).toBeInTheDocument();
  });

  it('counts in the singular and leaves out a zero', () => {
    expect(countsLine({ ...SUMMARY, entries: 1, open_questions: 1, open_contradictions: 0 })).toBe('1 entry · 1 open question');
  });

  it('says that outlines are off, and offers no form, when the server switch is off', async () => {
    const server = installFakeServer([]);
    server.enabled = false;
    render(<OutlinesView />);
    expect(await screen.findByText('Outlines are not switched on.')).toBeInTheDocument();
    expect(screen.queryByLabelText('Title of a new outline')).not.toBeInTheDocument();
  });

  it('shows an empty list with the form, and makes an outline', async () => {
    const server = installFakeServer([]);
    render(<OutlinesView />);
    expect(await screen.findByText(/No outline yet/)).toBeInTheDocument();
    const add = screen.getByRole('button', { name: 'Add' });
    expect(add).toBeDisabled();
    fireEvent.change(screen.getByLabelText('Title of a new outline'), { target: { value: ' My life ' } });
    fireEvent.click(add);
    await waitFor(() => expect(server.calls.some((c) => c.method === 'POST')).toBe(true));
    expect(server.calls.find((c) => c.method === 'POST')!.body).toEqual({ title: 'My life', visibility: 'private' });
  });

  it('shows an error when the list cannot load', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response('no', { status: 500 }))));
    render(<OutlinesView />);
    expect(await screen.findByRole('alert')).toHaveTextContent('The server answered 500.');
  });
});

describe('OutlinesNavLink', () => {
  it('shows the link when outlines are on', async () => {
    installFakeServer([]);
    render(<OutlinesNavLink />);
    expect(await screen.findByRole('link', { name: /Outlines/ })).toHaveAttribute('href', '/outlines');
  });

  it('shows nothing when outlines are off or the answer fails', async () => {
    const server = installFakeServer([]);
    server.enabled = false;
    const { container, rerender } = render(<OutlinesNavLink />);
    await waitFor(() => expect(server.calls).toHaveLength(1));
    expect(container).toBeEmptyDOMElement();
    vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('down'))));
    rerender(<OutlinesNavLink key="again" />);
    await Promise.resolve();
    expect(container).toBeEmptyDOMElement();
  });
});
