/**
 * FRE-1953 — notes: the texts the model writes before a tool call.
 *
 * The server stores them on the assistant message (`notes`) and sends each one live as a
 * `TEXT_NOTE` event. Both carry the number of tool calls that the turn had started before the
 * note, which places the note among the tool steps.
 */

import type { TurnNote } from './types';

/** The least a tool step needs to be drawn between two notes. */
export interface NoteToolStep {
  name: string;
  status: 'running' | 'completed' | 'failed' | 'unknown';
}

/** One part of a turn, in the order that it is shown. */
export type TrailSegment =
  | { kind: 'note'; text: string }
  | { kind: 'tools'; tools: NoteToolStep[] };

const toolsBeforeOf = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) && value >= 0 ? Math.floor(value) : null;

/**
 * Read one live `TEXT_NOTE` payload.
 *
 * @param data - The event's `data`, as received.
 * @param toolsStarted - The tool calls this page has seen start. Used when the event does not
 *   carry a usable count.
 * @returns The note, or `null` for a payload with no text.
 */
export function parseLiveNote(data: unknown, toolsStarted: number): TurnNote | null {
  if (data === null || typeof data !== 'object') return null;
  const { text, tools_before: toolsBefore } = data as Record<string, unknown>;
  if (typeof text !== 'string' || text.trim() === '') return null;
  return { text, toolsBefore: toolsBeforeOf(toolsBefore) ?? toolsStarted };
}

/**
 * Read the notes that the server stored on a message.
 *
 * Defensive: the value comes from the network. A malformed entry is dropped, never thrown on.
 *
 * @param raw - The message's `notes` field, as received.
 * @returns The notes in order, or `undefined` when there are none.
 */
export function parseTurnNotes(raw: unknown): TurnNote[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const notes: TurnNote[] = [];
  for (const entry of raw) {
    const note = parseLiveNote(entry, 0);
    if (note !== null) notes.push(note);
  }
  return notes.length > 0 ? notes : undefined;
}

/**
 * Lay a turn out in the order that it happened: tool steps up to a note, the note, and so on.
 * A count past the tools that exist is clamped, and a count that goes back never reorders.
 *
 * @param notes - The turn's notes, in order.
 * @param tools - The turn's tool steps, in start order.
 * @returns The segments, notes and the runs of tool steps between them.
 */
export function layOutTurn(notes: readonly TurnNote[], tools: readonly NoteToolStep[]): TrailSegment[] {
  const segments: TrailSegment[] = [];
  let next = 0;
  for (const note of notes) {
    const upTo = Math.min(Math.max(note.toolsBefore, next), tools.length);
    if (upTo > next) segments.push({ kind: 'tools', tools: tools.slice(next, upTo) });
    next = upTo;
    segments.push({ kind: 'note', text: note.text });
  }
  if (next < tools.length) segments.push({ kind: 'tools', tools: tools.slice(next) });
  return segments;
}
