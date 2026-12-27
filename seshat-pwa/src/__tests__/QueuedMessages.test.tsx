/**
 * FRE-1997 (stage 1): the waiting messages below the running answer.
 */

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { QueuedMessages } from '@/components/QueuedMessages';
import type { QueuedItem } from '@/lib/queued-messages';

const item = (
  id: string,
  state: 'waiting' | 'draft' | 'delivered',
  text = `text ${id}`,
  mode: 'running_turn' | 'after_turn' = 'after_turn',
): QueuedItem => ({
  id,
  clientMsgId: `client-${id}`,
  text,
  attachments: [],
  state,
  mode,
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

  describe('stage 2: a message for the running turn', () => {
    it('says that Seshat reads a waiting message at its next step, and offers to move it after the answer', async () => {
      const h = { ...handlers(), onSetMode: vi.fn().mockResolvedValue(true) };
      render(<QueuedMessages items={[item('a', 'waiting', 'text a', 'running_turn')]} midturnEnabled {...h} />);
      expect(screen.getByText('Seshat reads it at its next step')).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Send after this answer' }));
      await waitFor(() => expect(h.onSetMode).toHaveBeenCalledWith('a', 'after_turn'));
    });

    it('offers the way back for a message that waits for the end of the answer', async () => {
      const h = { ...handlers(), onSetMode: vi.fn().mockResolvedValue(true) };
      render(<QueuedMessages items={[item('a', 'waiting')]} midturnEnabled {...h} />);
      expect(screen.getByText(/waits for the answer to end/i)).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Send during this answer' }));
      await waitFor(() => expect(h.onSetMode).toHaveBeenCalledWith('a', 'running_turn'));
    });

    it('shows no mode choice when stage 2 is off, and none for a message with a file', () => {
      const h = { ...handlers(), onSetMode: vi.fn() };
      const { rerender } = render(<QueuedMessages items={[item('a', 'waiting')]} {...h} />);
      expect(screen.queryByRole('button', { name: /this answer/ })).toBeNull();
      const withFile = { ...item('b', 'waiting', 'text b', 'running_turn'), attachments: [{ artifact_id: 'f', content_type: 'x', title: 'f.txt' }] };
      rerender(<QueuedMessages items={[withFile]} midturnEnabled {...h} />);
      expect(screen.queryByRole('button', { name: /this answer/ })).toBeNull();
      expect(screen.getByText(/waits for the answer to end/i)).toBeInTheDocument();
    });

    it('puts the message after the answer while the editor is open, and gives it back on save', async () => {
      const h = { ...handlers(), onSetMode: vi.fn().mockResolvedValue(true) };
      render(<QueuedMessages items={[item('a', 'waiting', 'text a', 'running_turn')]} midturnEnabled {...h} />);
      fireEvent.click(screen.getByRole('button', { name: 'Edit message' }));
      await waitFor(() => expect(h.onSetMode).toHaveBeenCalledWith('a', 'after_turn'));
      const box = await screen.findByLabelText('Edit the waiting message');
      fireEvent.change(box, { target: { value: 'text a2' } });
      fireEvent.click(screen.getByRole('button', { name: 'Save' }));
      // One call carries the text and the way back: the server never holds half of the change.
      await waitFor(() => expect(h.onEdit).toHaveBeenCalledWith('a', 'text a2', 'running_turn'));
    });

    it('gives the message back to the running turn when the editor is cancelled', async () => {
      const h = { ...handlers(), onSetMode: vi.fn().mockResolvedValue(true) };
      render(<QueuedMessages items={[item('a', 'waiting', 'text a', 'running_turn')]} midturnEnabled {...h} />);
      fireEvent.click(screen.getByRole('button', { name: 'Edit message' }));
      await screen.findByLabelText('Edit the waiting message');
      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
      await waitFor(() => expect(h.onSetMode).toHaveBeenLastCalledWith('a', 'running_turn'));
    });

    it('gives the first message back when a second editor opens', async () => {
      const h = { ...handlers(), onSetMode: vi.fn().mockResolvedValue(true) };
      const items = [item('a', 'waiting', 'text a', 'running_turn'), item('b', 'waiting', 'text b', 'running_turn')];
      render(<QueuedMessages items={items} midturnEnabled {...h} />);
      const edits = screen.getAllByRole('button', { name: 'Edit message' });
      fireEvent.click(edits[0]!);
      await screen.findByLabelText('Edit the waiting message');
      fireEvent.click(screen.getAllByRole('button', { name: 'Edit message' })[0]!);
      await waitFor(() => expect(h.onSetMode).toHaveBeenCalledWith('b', 'after_turn'));
      expect(h.onSetMode).toHaveBeenCalledWith('a', 'running_turn');
    });

    it('keeps the typed text on the screen when the message leaves the list during the edit', async () => {
      const h = { ...handlers(), onSetMode: vi.fn().mockResolvedValue(true) };
      const { rerender } = render(<QueuedMessages items={[item('a', 'waiting', 'text a', 'running_turn')]} midturnEnabled {...h} />);
      fireEvent.click(screen.getByRole('button', { name: 'Edit message' }));
      const box = await screen.findByLabelText('Edit the waiting message');
      fireEvent.change(box, { target: { value: 'typed words' } });
      rerender(<QueuedMessages items={[]} midturnEnabled {...h} />);
      expect(await screen.findByText('typed words')).toBeInTheDocument();
    });

    it('opens no editor when the turn took the message first', async () => {
      const h = { ...handlers(), onSetMode: vi.fn().mockResolvedValue(false) };
      render(<QueuedMessages items={[item('a', 'waiting', 'text a', 'running_turn')]} midturnEnabled {...h} />);
      fireEvent.click(screen.getByRole('button', { name: 'Edit message' }));
      await waitFor(() => expect(h.onSetMode).toHaveBeenCalled());
      expect(screen.queryByLabelText('Edit the waiting message')).toBeNull();
    });

    it('keeps the typed text on the screen when the save is refused', async () => {
      const h = { ...handlers(), onSetMode: vi.fn().mockResolvedValue(true) };
      h.onEdit.mockResolvedValue(false);
      const { rerender } = render(<QueuedMessages items={[item('a', 'waiting', 'text a', 'running_turn')]} midturnEnabled {...h} />);
      fireEvent.click(screen.getByRole('button', { name: 'Edit message' }));
      const box = await screen.findByLabelText('Edit the waiting message');
      fireEvent.change(box, { target: { value: 'my long edit' } });
      fireEvent.click(screen.getByRole('button', { name: 'Save' }));
      // The list now holds nothing for this message: the turn took it and the conversation shows it.
      await waitFor(() => expect(h.onEdit).toHaveBeenCalled());
      rerender(<QueuedMessages items={[]} midturnEnabled {...h} />);
      expect(await screen.findByText('my long edit')).toBeInTheDocument();
    });

    it('shows a message that the turn took as sent, with no way to change it', () => {
      render(<QueuedMessages items={[item('a', 'delivered', 'text a', 'running_turn')]} midturnEnabled {...handlers()} />);
      expect(screen.getByText('Sent to Seshat')).toBeInTheDocument();
      expect(screen.getByText('text a')).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Edit message' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'Delete message' })).toBeNull();
    });
  });
});
