/**
 * FRE-1997 (stage 1): the waiting messages below the running answer.
 */

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { QueuedMessages } from '@/components/QueuedMessages';
import type { QueuedItem } from '@/lib/queued-messages';

const item = (id: string, state: 'waiting' | 'draft', text = `text ${id}`): QueuedItem => ({
  id,
  clientMsgId: `client-${id}`,
  text,
  attachments: [],
  state,
  createdAt: '',
});

const handlers = () => ({
  onEdit: vi.fn().mockResolvedValue(true),
  onDelete: vi.fn().mockResolvedValue(undefined),
  onSendDrafts: vi.fn().mockResolvedValue(true),
});

describe('QueuedMessages', () => {
  it('renders nothing when no message waits', () => {
    const { container } = render(<QueuedMessages items={[]} {...handlers()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('shows a waiting message as waiting, with Edit and Delete, and no Send button', () => {
    render(<QueuedMessages items={[item('a', 'waiting')]} {...handlers()} />);
    expect(screen.getByText('text a')).toBeInTheDocument();
    expect(screen.getByText(/waits for the answer to end/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Edit message' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Delete message' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Send/ })).toBeNull();
  });

  it('shows drafts as not sent, with one button that sends all of them', async () => {
    const h = handlers();
    render(<QueuedMessages items={[item('a', 'draft'), item('b', 'draft')]} {...h} />);
    expect(screen.getAllByText('Not sent')).toHaveLength(2);
    fireEvent.click(screen.getByRole('button', { name: 'Send 2 messages' }));
    await waitFor(() => expect(h.onSendDrafts).toHaveBeenCalledTimes(1));
  });

  it('sends the drafts once for a double tap', async () => {
    const h = handlers();
    h.onSendDrafts.mockReturnValue(new Promise(() => undefined));
    render(<QueuedMessages items={[item('a', 'draft')]} {...h} />);
    const button = screen.getByRole('button', { name: 'Send the message' });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(h.onSendDrafts).toHaveBeenCalledTimes(1);
  });

  it('deletes a message', () => {
    const h = handlers();
    render(<QueuedMessages items={[item('a', 'waiting')]} {...h} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete message' }));
    expect(h.onDelete).toHaveBeenCalledWith('a');
  });

  it('edits a message and closes the editor when the server accepts', async () => {
    const h = handlers();
    render(<QueuedMessages items={[item('a', 'waiting', 'old')]} {...h} />);
    fireEvent.click(screen.getByRole('button', { name: 'Edit message' }));
    fireEvent.change(screen.getByLabelText('Edit the waiting message'), { target: { value: ' new ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(h.onEdit).toHaveBeenCalledWith('a', 'new'));
    await waitFor(() => expect(screen.queryByLabelText('Edit the waiting message')).toBeNull());
  });

  it('keeps the editor open when the server refuses the edit', async () => {
    const h = handlers();
    h.onEdit.mockResolvedValue(false);
    render(<QueuedMessages items={[item('a', 'waiting')]} {...h} />);
    fireEvent.click(screen.getByRole('button', { name: 'Edit message' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(h.onEdit).toHaveBeenCalled());
    expect(screen.getByLabelText('Edit the waiting message')).toBeInTheDocument();
  });

  it('shows the notice of a refusal', () => {
    render(<QueuedMessages items={[]} notice="Too many messages are waiting." {...handlers()} />);
    expect(screen.getByRole('status')).toHaveTextContent('Too many messages');
  });
});
