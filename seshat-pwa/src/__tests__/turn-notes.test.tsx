/**
 * FRE-1953 — the notes of a turn: parsing what the server stored, laying the turn out, and
 * what a message does with its notes (the copy button takes the answer only).
 */

import { render, screen } from '@testing-library/react';
import { describe, it, expect } from 'vitest';

import { TurnNotes } from '@/components/TurnNotes';
import { ChatMessage } from '@/components/ChatMessage';
import { layOutTurn, parseLiveNote, parseTurnNotes } from '@/lib/turn-notes';
import type { ChatMessage as ChatMessageType } from '@/lib/types';

describe('parseTurnNotes', () => {
  it('reads the stored notes in order', () => {
    expect(
      parseTurnNotes([
        { text: 'One.', tools_before: 0 },
        { text: 'Two.', tools_before: 2 },
      ]),
    ).toEqual([
      { text: 'One.', toolsBefore: 0 },
      { text: 'Two.', toolsBefore: 2 },
    ]);
  });

  it('drops malformed entries, and returns nothing for a value that is no list', () => {
    expect(parseTurnNotes(undefined)).toBeUndefined();
    expect(parseTurnNotes('x')).toBeUndefined();
    expect(parseTurnNotes([])).toBeUndefined();
    expect(parseTurnNotes([null, 7, { text: 3 }, { text: ' ' }, { text: 'Kept.', tools_before: -4 }])).toEqual([
      { text: 'Kept.', toolsBefore: 0 },
    ]);
  });

  it('takes the live tool count when the event carries none', () => {
    expect(parseLiveNote({ text: 'A.' }, 3)).toEqual({ text: 'A.', toolsBefore: 3 });
    expect(parseLiveNote({ text: 'A.', tools_before: 1.9 }, 3)).toEqual({ text: 'A.', toolsBefore: 1 });
  });
});

describe('layOutTurn', () => {
  const tools = [
    { name: 'a', status: 'completed' as const },
    { name: 'b', status: 'completed' as const },
    { name: 'c', status: 'running' as const },
  ];

  it('puts the tool steps between the notes that they follow', () => {
    const segments = layOutTurn(
      [
        { text: 'N1', toolsBefore: 0 },
        { text: 'N2', toolsBefore: 2 },
      ],
      tools,
    );

    expect(segments.map((s) => (s.kind === 'note' ? s.text : s.tools.map((t) => t.name).join('')))).toEqual([
      'N1',
      'ab',
      'N2',
      'c',
    ]);
  });

  it('keeps parallel calls of one round together', () => {
    const segments = layOutTurn([{ text: 'N1', toolsBefore: 0 }], tools);

    expect(segments).toHaveLength(2);
    expect(segments[1]).toMatchObject({ kind: 'tools' });
  });

  it('never goes past the tools that exist, and never reorders on a count that goes back', () => {
    const segments = layOutTurn(
      [
        { text: 'N1', toolsBefore: 9 },
        { text: 'N2', toolsBefore: 1 },
      ],
      tools,
    );

    expect(segments.map((s) => s.kind)).toEqual(['tools', 'note', 'note']);
  });
});

function message(overrides: Partial<ChatMessageType>): ChatMessageType {
  return {
    id: 'm1',
    role: 'assistant',
    content: 'The answer.',
    timestamp: new Date('2026-12-23T10:00:00.000Z'),
    ...overrides,
  };
}

describe('ChatMessage with notes', () => {
  it('shows the notes before the answer, with no fold', () => {
    const { container } = render(
      <ChatMessage message={message({ notes: [{ text: 'I will look.', toolsBefore: 0 }] })} />,
    );

    const note = screen.getByTestId('turn-note');
    const answer = screen.getByText('The answer.');
    expect(note.compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(container.querySelector('details')).toBeNull();
    expect(note.querySelector('[data-tone="note"]')).not.toBeNull();
  });

  it('renders no notes block for a message without notes', () => {
    render(<ChatMessage message={message({})} />);

    expect(screen.queryByTestId('turn-notes')).toBeNull();
  });

  it('copies the answer without the notes', () => {
    render(<ChatMessage message={message({ notes: [{ text: 'I will look.', toolsBefore: 0 }] })} />);

    // The copy control belongs to the answer text; the notes are not part of `content`.
    expect(screen.getByLabelText('Copy message')).toBeInTheDocument();
    const written: string[] = [];
    Object.assign(navigator, { clipboard: { writeText: (t: string) => { written.push(t); return Promise.resolve(); } } });
    screen.getByLabelText('Copy message').click();
    expect(written).toEqual(['The answer.']);
  });

  it('a turn with notes and no answer yet shows the notes and no empty answer block', () => {
    render(<ChatMessage message={message({ content: '', notes: [{ text: 'Checking.', toolsBefore: 0 }] })} />);

    expect(screen.getByText('Checking.')).toBeInTheDocument();
    expect(screen.queryByLabelText('Copy message')).toBeNull();
  });
});

describe('TurnNotes — a tool step that did not finish', () => {
  it('shows no success mark and says so to a screen reader', () => {
    render(
      <TurnNotes
        notes={[{ text: 'I will read the file.', toolsBefore: 0 }]}
        tools={[{ name: 'read_file', status: 'unknown' }]}
      />,
    );
    const step = screen.getByTestId('note-tool-step');
    expect(step.textContent).not.toContain('\u2713');
    expect(step.textContent).toContain('not finished');
  });
});
