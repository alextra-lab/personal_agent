/**
 * FRE-1997 (stage 1): the composer keeps a Send button beside Stop while a turn runs.
 */

import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/agui-client', () => ({
  SESHAT_API: 'http://localhost:9000',
  authHeaders: () => ({}),
  presignUpload: vi.fn(),
  uploadToR2: vi.fn(),
  completeUpload: vi.fn(),
}));

import { ChatInput } from '@/components/ChatInput';

const props = {
  onSend: vi.fn(),
  onStop: vi.fn(),
  onQueue: vi.fn(),
  candidates: [],
  selectedModelKey: null,
  modelHydrated: false,
  onModelChange: vi.fn(),
};

const placeholder = 'Message Seshat...';

beforeEach(() => {
  props.onSend.mockClear();
  props.onStop.mockClear();
  props.onQueue.mockClear();
});

describe('ChatInput while a turn runs', () => {
  it('shows Stop and a Send button together', () => {
    render(<ChatInput {...props} isStreaming />);
    expect(screen.getByRole('button', { name: 'Stop generating' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Queue message' })).toBeInTheDocument();
  });

  it('sends the typed message to the queue and not to an ordinary send', () => {
    render(<ChatInput {...props} isStreaming />);
    fireEvent.change(screen.getByPlaceholderText(placeholder), { target: { value: '  one more thing ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Queue message' }));
    expect(props.onQueue).toHaveBeenCalledWith('one more thing', []);
    expect(props.onSend).not.toHaveBeenCalled();
  });

  it('keeps Send disabled while nothing is typed', () => {
    render(<ChatInput {...props} isStreaming />);
    expect(screen.getByRole('button', { name: 'Queue message' })).toBeDisabled();
  });

  it('clears the composer after a send, so a second tap sends nothing', () => {
    render(<ChatInput {...props} isStreaming />);
    const box = screen.getByPlaceholderText(placeholder) as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: 'once' } });
    const send = screen.getByRole('button', { name: 'Queue message' });
    fireEvent.click(send);
    fireEvent.click(send);
    expect(props.onQueue).toHaveBeenCalledTimes(1);
    expect(box.value).toBe('');
  });

  it('shows no queue Send when the feature is off (no onQueue): Stop alone, as before', () => {
    render(<ChatInput {...props} onQueue={undefined} isStreaming />);
    expect(screen.queryByRole('button', { name: 'Queue message' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Stop generating' })).toBeInTheDocument();
  });

  it('sends as an ordinary message when no turn runs', () => {
    render(<ChatInput {...props} />);
    fireEvent.change(screen.getByPlaceholderText(placeholder), { target: { value: 'hello' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    expect(props.onSend).toHaveBeenCalledWith('hello', []);
    expect(props.onQueue).not.toHaveBeenCalled();
  });

  it('queues nothing while a card or an approval blocks the composer', () => {
    render(<ChatInput {...props} isStreaming disabled />);
    fireEvent.change(screen.getByPlaceholderText(placeholder), { target: { value: 'not an answer' } });
    expect(screen.getByRole('button', { name: 'Queue message' })).toBeDisabled();
    fireEvent.keyDown(screen.getByPlaceholderText(placeholder), { key: 'Enter', ctrlKey: true });
    expect(props.onQueue).not.toHaveBeenCalled();
  });
});

describe('Stop and Queue do not look alike (FRE-1997)', () => {
  it('gives Stop an outline in red and Send the look of Send, both 44 px, in separate boxes', () => {
    render(<ChatInput {...props} isStreaming />);
    const stop = screen.getByRole('button', { name: 'Stop generating' });
    const queue = screen.getByRole('button', { name: 'Queue message' });
    expect(stop.className).toMatch(/border-red-600/);
    expect(stop.className).toMatch(/bg-transparent/);
    expect(queue.className).not.toMatch(/red/);
    for (const button of [stop, queue]) {
      expect(button.className).toMatch(/\bw-11\b/);
      expect(button.className).toMatch(/\bh-11\b/);
    }
    // 16 px (gap-4) between the two.
    expect(stop.parentElement).toBe(queue.parentElement);
    expect(stop.parentElement?.className).toMatch(/\bgap-4\b/);
  });

  it('keeps the old look of Stop when the queue is off', () => {
    render(<ChatInput {...props} onQueue={undefined} isStreaming />);
    expect(screen.getByRole('button', { name: 'Stop generating' }).className).toMatch(/bg-ink/);
  });

  it('calls Stop and not the queue when Stop is tapped', () => {
    render(<ChatInput {...props} isStreaming />);
    fireEvent.change(screen.getByPlaceholderText(placeholder), { target: { value: 'typed' } });
    fireEvent.click(screen.getByRole('button', { name: 'Stop generating' }));
    expect(props.onStop).toHaveBeenCalledTimes(1);
    expect(props.onQueue).not.toHaveBeenCalled();
  });
});

describe('a message that could not be queued comes back (FRE-1997)', () => {
  const box = () => screen.getByPlaceholderText(placeholder) as HTMLTextAreaElement;

  it('puts the text back in the empty composer', () => {
    const { rerender } = render(<ChatInput {...props} isStreaming />);
    rerender(<ChatInput {...props} isStreaming restore={{ id: 1, text: 'my long thought', attachments: [] }} />);
    expect(box().value).toBe('my long thought');
  });

  it('puts the old text in front of what the owner typed meanwhile', () => {
    const { rerender } = render(<ChatInput {...props} isStreaming />);
    fireEvent.change(box(), { target: { value: 'typed since' } });
    rerender(<ChatInput {...props} isStreaming restore={{ id: 1, text: 'old text', attachments: [] }} />);
    expect(box().value).toBe('old text\n\ntyped since');
  });

  it('puts the uploads back as complete chips, and sends them with the next send', () => {
    const attachment = { artifact_id: 'a1', content_type: 'text/plain', title: 'notes.txt' };
    const { rerender } = render(<ChatInput {...props} isStreaming />);
    rerender(<ChatInput {...props} isStreaming restore={{ id: 1, text: 'with file', attachments: [attachment] }} />);
    expect(screen.getByText('notes.txt')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Queue message' }));
    expect(props.onQueue).toHaveBeenCalledWith('with file', [attachment]);
  });

  it('restores once for one id, and again for a new id', () => {
    const { rerender } = render(<ChatInput {...props} isStreaming />);
    const r1 = { id: 1, text: 'one', attachments: [] };
    rerender(<ChatInput {...props} isStreaming restore={r1} />);
    fireEvent.change(box(), { target: { value: '' } });
    rerender(<ChatInput {...props} isStreaming restore={{ ...r1 }} />); // same id: no second restore
    expect(box().value).toBe('');
    rerender(<ChatInput {...props} isStreaming restore={{ id: 2, text: 'two', attachments: [] }} />);
    expect(box().value).toBe('two');
  });
});
