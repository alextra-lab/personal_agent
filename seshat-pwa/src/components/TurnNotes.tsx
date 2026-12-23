'use client';

import type { TurnNote } from '@/lib/types';
import { layOutTurn, type NoteToolStep, type TrailSegment } from '@/lib/turn-notes';
import { MarkdownContent } from './MarkdownContent';

interface TurnNotesProps {
  /** The notes of the turn, in order. */
  notes: readonly TurnNote[];
  /** The tool steps of the turn, in start order. A note says how many came before it. */
  tools: readonly NoteToolStep[];
}

const STEP_STATUS_TEXT: Record<NoteToolStep['status'], string> = {
  running: 'running',
  completed: 'done',
  failed: 'failed',
  unknown: 'not finished',
};

function ToolStep({ tool }: { tool: NoteToolStep }) {
  return (
    <span data-testid="note-tool-step" data-status={tool.status} className="inline-flex items-center gap-1">
      {tool.status === 'running' ? (
        <span aria-hidden="true" className="w-1.5 h-1.5 rounded-full bg-amber-500 dark:bg-amber-400 animate-pulse" />
      ) : tool.status === 'failed' ? (
        <span aria-hidden="true" className="text-red-600 dark:text-red-400">&#10005;</span>
      ) : tool.status === 'unknown' ? (
        <span aria-hidden="true">&ndash;</span>
      ) : (
        <span aria-hidden="true" className="text-emerald-700 dark:text-emerald-400">&#10003;</span>
      )}
      <span data-testid="note-tool-name" className={`font-mono ${tool.status === 'failed' ? 'text-red-600 dark:text-red-400' : ''}`}>
        {tool.name}
      </span>
      <span className="sr-only">{STEP_STATUS_TEXT[tool.status]}</span>
    </span>
  );
}

function Segment({ segment }: { segment: TrailSegment }) {
  if (segment.kind === 'note') {
    return (
      <div data-testid="turn-note">
        <MarkdownContent content={segment.text} tone="note" />
      </div>
    );
  }
  return (
    <div
      data-testid="note-tool-steps"
      className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-ink-muted"
    >
      {segment.tools.map((tool, i) => (
        // A turn can call one tool several times, so the name is not a key.
        <ToolStep key={i} tool={tool} />
      ))}
    </div>
  );
}

/**
 * The part of a turn that comes before its answer (FRE-1953): the notes the model wrote before
 * its tool calls, in their place between the tool steps. A note is normal readable text, a
 * little quieter than the answer. Nothing folds. It renders nothing for a turn without notes.
 */
export function TurnNotes({ notes, tools }: TurnNotesProps) {
  if (notes.length === 0) return null;
  const segments = layOutTurn(notes, tools);
  return (
    <div data-testid="turn-notes" className="mb-3 flex flex-col gap-1.5">
      {segments.map((segment, i) => (
        <Segment key={i} segment={segment} />
      ))}
    </div>
  );
}
