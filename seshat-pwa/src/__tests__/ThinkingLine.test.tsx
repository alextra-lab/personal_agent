/**
 * FRE-675 — the thinking line renders as exactly one line, the newest text kept in view.
 */

import { render, screen } from '@testing-library/react';
import { describe, it, expect } from 'vitest';

import { ThinkingLine } from '@/components/ThinkingLine';

describe('ThinkingLine', () => {
  it('renders nothing when there is no thinking', () => {
    const { container } = render(<ThinkingLine text="" />);
    expect(container).toBeEmptyDOMElement();
  });

  it('renders the text in one element that cannot wrap', () => {
    render(<ThinkingLine text="weighing the options" />);

    const line = screen.getByTestId('thinking-line');
    expect(line).toHaveTextContent('weighing the options');
    // One line: no wrapping, overflow clipped, the end (newest text) pinned in view.
    expect(line.className).toContain('whitespace-nowrap');
    expect(line.className).toContain('overflow-hidden');
    expect(line.className).toContain('justify-end');
    expect(line.querySelectorAll('br')).toHaveLength(0);
  });

  it('keeps the newest text in the DOM when the text is long', () => {
    const long = `${'old '.repeat(200)}NEWEST`;
    render(<ThinkingLine text={long} />);

    expect(screen.getByTestId('thinking-line').textContent?.endsWith('NEWEST')).toBe(true);
  });

  it('is announced to no screen reader: it is a live view, not content', () => {
    render(<ThinkingLine text="hmm" />);
    expect(screen.getByTestId('thinking-line')).toHaveAttribute('aria-hidden', 'true');
  });
});
