/**
 * FRE-2011: the marks in a rendered answer. The renderer changes positions, so a mark is placed by its quote,
 * and only when the quote occurs exactly once outside links, code, formulas and footnotes.
 */

import { render } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

vi.mock('mermaid', () => ({ default: { initialize: vi.fn(), render: vi.fn().mockResolvedValue({ svg: '<svg></svg>' }) } }));

import { MarkdownContent } from '@/components/MarkdownContent';
import { buildMarks } from '@/lib/fact-marks';
import type { MarkSpec } from '@/lib/fact-marks';
import { item } from './facts-fake-server';

const open = (quote: string, id = 'm1'): MarkSpec => ({ id, quote, kind: 'open' });

function marked(content: string, marks: MarkSpec[]) {
  const { container } = render(<MarkdownContent content={content} marks={marks} />);
  return { container, marks: Array.from(container.querySelectorAll('mark.fact-mark')) };
}

describe('marks in the rendered answer', () => {
  it('marks a quote that occurs once, and keeps the text of the paragraph whole', () => {
    const { container, marks } = marked('The permit was for 10 years only.', [open('10 years')]);
    expect(marks).toHaveLength(1);
    expect(marks[0].textContent).toBe('10 years');
    expect(container.querySelector('p')!.textContent).toBe('The permit was for 10 years only.');
  });

  it('finds the quote when the renderer moved its position (bold before it)', () => {
    const { marks } = marked('**Note:** it was open for 10 years only.', [open('10 years')]);
    expect(marks).toHaveLength(1);
  });

  it('marks nothing when the quote occurs twice in the rendered text', () => {
    const { marks } = marked('10 years here.\n\nAnd 10 years there.', [open('10 years')]);
    expect(marks).toHaveLength(0);
  });

  it('marks nothing when the quote is in a link, in code or in a code block', () => {
    expect(marked('See [10 years](https://example.org/a) now.', [open('10 years')]).marks).toHaveLength(0);
    expect(marked('Use `10 years` as a value.', [open('10 years')]).marks).toHaveLength(0);
    expect(marked('```\n10 years\n```', [open('10 years')]).marks).toHaveLength(0);
  });

  it('never breaks a link: the link stays whole and clickable when the same words are outside it too', () => {
    const { container, marks } = marked('It lasted 10 years [source 1](https://example.org/a).', [open('10 years')]);
    expect(marks).toHaveLength(1);
    const link = container.querySelector('a')!;
    expect(link.getAttribute('href')).toBe('https://example.org/a');
    expect(link.textContent).toBe('source 1');
  });

  it('does not mark inside a footnote reference or a formula', () => {
    expect(marked('A claim.[^1]\n\n[^1]: 10 years of work.', [open('10 years')]).marks).toHaveLength(0);
    expect(marked('Value $$10 years$$ here.', [open('10 years')]).marks).toHaveLength(0);
  });

  it('does not match across blocks or across inline elements', () => {
    expect(marked('ends with 10\n\nyears starts', [open('10 years')]).marks).toHaveLength(0);
    expect(marked('for 10 **years** only', [open('10 years')]).marks).toHaveLength(0);
  });

  it('marks two different quotes, and skips the second when they overlap', () => {
    expect(marked('It had 10 years and 300 workers.', [open('10 years', 'a'), open('300 workers', 'b')]).marks).toHaveLength(2);
    expect(marked('It had 10 years and more.', [open('10 years', 'a'), open('10 years and', 'b')]).marks).toHaveLength(1);
  });

  it('crosses out a corrected value and shows the new one beside it', () => {
    const { container } = render(
      <MarkdownContent
        content="The permit was for 10 years only."
        marks={[{ id: 'm1', quote: '10 years', kind: 'corrected', replacement: '20 years' }]}
      />,
    );
    expect(container.querySelector('s.fact-old')!.textContent).toBe('10 years');
    expect(container.querySelector('strong.fact-new')!.textContent).toBe('20 years');
    expect(container.querySelector('p')!.textContent).toBe('The permit was for 10 years 20 years only.');
  });

  it('inserts the text of the server as text, never as HTML', () => {
    const evil = '<img src=x onerror="window.__pwned=1">';
    const { container } = render(
      <MarkdownContent
        content="The value is 10 years only."
        marks={[{ id: 'm1', quote: '10 years', kind: 'corrected', replacement: evil }]}
      />,
    );
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('strong.fact-new')!.textContent).toBe(evil);
  });

  it('renders with no marks as before', () => {
    const { container } = render(<MarkdownContent content="Plain 10 years text." marks={[]} />);
    expect(container.querySelector('mark')).toBeNull();
    expect(container.querySelector('p')!.textContent).toBe('Plain 10 years text.');
  });
});

describe('buildMarks', () => {
  const content = 'The permit was for 10 years only.';
  const start = content.indexOf('10 years');

  it('keeps an open item whose start and end hold the quote in the stored text', () => {
    const marks = buildMarks(content, [item('a', { quote: '10 years', start, end: start + 8 })]);
    expect(marks).toEqual([{ id: 'a', quote: '10 years', kind: 'open' }]);
  });
  it('counts UTF-16 units, as the server does: an emoji before the quote takes two', () => {
    const text = '\u{1F600} The permit was for 10 years only.';
    const at = text.indexOf('10 years');
    expect(at).toBe(22); // the emoji takes two units
    expect(buildMarks(text, [item('a', { quote: '10 years', start: at, end: at + 8 })])).toHaveLength(1);
  });
  it('accepts a span that covers the marks of Markdown, and searches the words without them', () => {
    const text = 'The permit was for **10 years** only.';
    const start = text.indexOf('**10');
    const end = text.indexOf(' only');
    expect(buildMarks(text, [item('a', { quote: '10 years', start, end })])).toEqual([
      { id: 'a', quote: '10 years', kind: 'open' },
    ]);
    expect(buildMarks(text, [item('a', { quote: '**10 years**', start, end })])).toEqual([
      { id: 'a', quote: '10 years', kind: 'open' },
    ]);
  });
  it('drops an item whose offsets do not hold the quote, or with no offsets', () => {
    expect(buildMarks(content, [item('a', { quote: '10 years', start: 0, end: 8 })])).toEqual([]);
    expect(buildMarks(content, [item('a', { quote: '10 years', start: null, end: null })])).toEqual([]);
  });
  it('marks a corrected item with its correction, and nothing for kept, fine, unclear or confirmed', () => {
    const base = { quote: '10 years', start, end: start + 8 };
    expect(buildMarks(content, [item('a', { ...base, decision: 'corrected', correction: '20 years' })])).toEqual([
      { id: 'a', quote: '10 years', kind: 'corrected', replacement: '20 years' },
    ]);
    expect(buildMarks(content, [item('a', { ...base, decision: 'kept' })])).toEqual([]);
    expect(buildMarks(content, [item('a', { ...base, verdict: 'values_differ', decision: 'unimportant' })])).toEqual([]);
    expect(buildMarks(content, [item('a', { ...base, verdict: 'unclear' })])).toEqual([]);
    expect(buildMarks(content, [item('a', { ...base, verdict: 'confirmed' })])).toEqual([]);
  });
});
