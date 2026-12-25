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
