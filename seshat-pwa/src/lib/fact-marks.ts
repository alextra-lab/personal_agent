/**
 * Marks in the rendered answer (FRE-2011).
 *
 * The server gives `start` and `end` of a statement in the STORED text (Markdown). The page shows the RENDERED
 * text, and the renderer changes positions (it removes `**`, turns `[a](b)` into a link, and so on). So the
 * offsets are only a check, never a position in the page:
 *
 * 1. {@link buildMarks} keeps an item only when `content.slice(start, end)` equals the quote.
 * 2. {@link rehypeFactMarks} runs on the rendered tree (a rehype plugin, so React owns the result and no DOM is
 *    changed after the render). It marks a quote only when it occurs exactly once in the rendered text and lies
 *    inside one text node that is not part of a link, code, a formula or a footnote. Otherwise it marks
 *    nothing, and the item stays in the list.
 *
 * The statement is inserted as text nodes only, never as HTML.
 */

import type { FactItem } from './facts';
import { needsReview } from './facts';

/** What to mark in the rendered answer. */
export interface MarkSpec {
  id: string;
  quote: string;
  /** `open`: underline the statement. `corrected`: cross it out and show `replacement` beside it. */
  kind: 'open' | 'corrected';
  replacement?: string;
}

// A minimal hast shape: this file does not depend on a type package that is only a transitive dependency.
interface HNode {
  type: string;
  tagName?: string;
  properties?: Record<string, unknown>;
  children?: HNode[];
  value?: string;
}

/** Elements whose text is never marked: links, code, citations, formulas, footnotes. */
const SKIP_TAGS = new Set(['a', 'code', 'pre', 'sup', 'sub', 'svg', 'math', 'script', 'style', 'button', 'textarea']);
const INLINE_TAGS = new Set(['a', 'em', 'strong', 'del', 's', 'u', 'b', 'i', 'span', 'mark', 'abbr', 'small', 'code', 'sup', 'sub', 'kbd']);
/** Between two blocks, so that no quote can match across them. */
const BREAK = '\u0000';

function classList(node: HNode): string[] {
  const c = node.properties?.className;
  if (Array.isArray(c)) return c.map(String);
  if (typeof c === 'string') return c.split(/\s+/);
  return [];
}

function isSkipped(node: HNode): boolean {
  if (node.tagName !== undefined && SKIP_TAGS.has(node.tagName)) return true;
  if (node.properties?.dataFootnotes !== undefined || node.properties?.dataFootnoteRef !== undefined) return true;
  const classes = classList(node);
  return classes.includes('katex') || classes.includes('katex-display') || classes.includes('footnotes');
}

interface Segment {
  node: HNode;
  parent: HNode;
  text: string;
  /** Start of this node in the flat text. */
  offset: number;
  eligible: boolean;
}

/** The words of a text without the marks of Markdown: `**a**` is `a`, `[a](url)` is `a`. */
function plain(text: string): string {
  return text.replace(/\[([^\]]*)\]\([^)]*\)/g, '$1').replace(/[*_`~]/g, '');
}

/**
 * The marks that fit the stored text. `start` and `end` are UTF-16 units of the stored text, which holds the
 * Markdown marks, and JavaScript counts the same units. The slice must hold the quote, with or without the
 * marks of Markdown. An item with no safe position gets no mark.
 */
export function buildMarks(content: string, items: readonly FactItem[]): MarkSpec[] {
  const marks: MarkSpec[] = [];
  for (const item of items) {
    if (item.quote === '' || item.start === null || item.end === null) continue;
    const slice = content.slice(item.start, item.end);
    if (slice !== item.quote && plain(slice) !== plain(item.quote)) continue;
    // The page shows the words without the marks: search for those.
    const quote = plain(item.quote);
    if (quote === '') continue;
    if (item.decision === 'corrected') {
      const replacement = item.correction ?? item.found;
      if (replacement !== null) marks.push({ id: item.id, quote, kind: 'corrected', replacement });
    } else if (needsReview(item)) {
      marks.push({ id: item.id, quote, kind: 'open' });
    }
  }
  return marks;
}

function text(value: string): HNode {
  return { type: 'text', value };
}

function element(tagName: string, className: string, children: HNode[], extra: Record<string, unknown> = {}): HNode {
  return { type: 'element', tagName, properties: { className: [className], ...extra }, children };
}

function wrap(mark: MarkSpec, quote: string): HNode {
  if (mark.kind === 'open') {
    return element('mark', 'fact-mark', [text(quote)], { dataFactId: mark.id });
  }
  return element(
    'span',
    'fact-corrected',
    [
      element('s', 'fact-old', [text(quote)]),
      text(' '),
      element('strong', 'fact-new', [text(mark.replacement ?? '')]),
    ],
    { dataFactId: mark.id },
  );
}

/**
 * The rehype plugin. Use it as `[rehypeFactMarks, { marks }]`, after the other rehype plugins.
 * With no marks it returns at once and changes nothing.
 */
export function rehypeFactMarks(options: { marks: readonly MarkSpec[] }): (tree: HNode) => void {
  return (tree) => {
    if (options.marks.length === 0) return;

    // 1. The flat text of the page, with the place of every text node.
    const segments: Segment[] = [];
    let flat = '';
    const walk = (node: HNode, skipped: boolean): void => {
      for (const child of node.children ?? []) {
        if (child.type === 'text') {
          const value = child.value ?? '';
          segments.push({ node: child, parent: node, text: value, offset: flat.length, eligible: !skipped });
          flat += value;
        } else if (child.type === 'element') {
          const block = !INLINE_TAGS.has(child.tagName ?? '');
          if (block) flat += BREAK;
          walk(child, skipped || isSkipped(child));
          if (block) flat += BREAK;
        }
      }
    };
    walk(tree, false);

    // 2. The place of each quote: exactly one occurrence, inside one eligible text node, and no overlap.
    const found: { mark: MarkSpec; segment: Segment; at: number }[] = [];
    const taken: [number, number][] = [];
    for (const mark of options.marks) {
      if (mark.quote === '' || mark.quote.includes(BREAK)) continue;
      const first = flat.indexOf(mark.quote);
      if (first === -1 || flat.indexOf(mark.quote, first + 1) !== -1) continue;
      const segment = segments.find((s) => s.offset <= first && first < s.offset + s.text.length);
      if (segment === undefined || !segment.eligible) continue;
      if (first + mark.quote.length > segment.offset + segment.text.length) continue;
      if (taken.some(([a, b]) => first < b && a < first + mark.quote.length)) continue;
      taken.push([first, first + mark.quote.length]);
      found.push({ mark, segment, at: first - segment.offset });
    }

    // 3. Split each text node around its marks.
    const bySegment = new Map<Segment, typeof found>();
    for (const f of found) bySegment.set(f.segment, [...(bySegment.get(f.segment) ?? []), f]);
    for (const [segment, list] of bySegment) {
      list.sort((a, b) => a.at - b.at);
      const pieces: HNode[] = [];
      let cursor = 0;
      for (const f of list) {
        if (f.at > cursor) pieces.push(text(segment.text.slice(cursor, f.at)));
        pieces.push(wrap(f.mark, f.mark.quote));
        cursor = f.at + f.mark.quote.length;
      }
      if (cursor < segment.text.length) pieces.push(text(segment.text.slice(cursor)));
      const siblings = segment.parent.children ?? [];
      siblings.splice(siblings.indexOf(segment.node), 1, ...pieces);
    }
  };
}
