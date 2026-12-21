'use client';

interface ThinkingLineProps {
  /** The tail of the model's reasoning, already folded to one line by the stream hook. */
  text: string;
}

/**
 * The live thinking line (FRE-675): the model's reasoning as ONE line that scrolls past
 * while it thinks. The newest text stays in view at the right edge, and older text slides
 * off the left edge. It renders nothing when there is no thinking, so the hook decides
 * when it goes away (the first answer text, a tool call, the end of the turn).
 *
 * It is a live view, not content: it is hidden from screen readers and never stored.
 */
export function ThinkingLine({ text }: ThinkingLineProps) {
  if (!text) return null;
  return (
    <div
      data-testid="thinking-line"
      aria-hidden="true"
      className="mx-4 my-1 flex justify-end overflow-hidden whitespace-nowrap text-xs italic text-ink-muted"
      style={{
        // Older text fades out at the left edge as it slides off.
        maskImage: 'linear-gradient(to right, transparent, black 2.5rem)',
        WebkitMaskImage: 'linear-gradient(to right, transparent, black 2.5rem)',
      }}
    >
      <span className="flex-shrink-0">{text}</span>
    </div>
  );
}
