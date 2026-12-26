/** FRE-2011: the card of one fact. Server text is text; links are http(s) only; the choices follow the verdict. */

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { FactCard } from '@/components/FactCard';
import { item } from './facts-fake-server';

const EVIL = '<img src=x onerror="window.__pwned=1">';

describe('FactCard', () => {
  it('shows Seshat wrote and Sources say, the sources as links, and the two choices of a wrong fact', () => {
    render(<FactCard item={item('a', { quote: '10 years', found: '20 years' })} onDecide={vi.fn()} />);
    expect(screen.getByText('Seshat wrote')).toBeInTheDocument();
    expect(screen.getByText('Sources say')).toBeInTheDocument();
    expect(screen.getByText('10 years')).toBeInTheDocument();
    expect(screen.getByText('20 years')).toBeInTheDocument();
    const link = screen.getByRole('link', { name: 'Source of a' });
    expect(link).toHaveAttribute('href', 'https://example.org/a');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(link).toHaveAttribute('target', '_blank');
    expect(screen.getByRole('button', { name: 'Correct it' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Keep as it is' })).toBeInTheDocument();
  });

  it('renders markup in a statement, quote, found value and source title as text, and runs nothing', () => {
    const { container } = render(
      <FactCard
        item={item('a', {
          statement: EVIL,
          quote: EVIL,
          found: EVIL,
          sources: [{ title: EVIL, url: 'https://example.org/x', site: EVIL }],
        })}
        onDecide={vi.fn()}
      />,
    );
    expect(container.querySelector('img')).toBeNull();
    expect(screen.getAllByText(EVIL, { exact: false }).length).toBeGreaterThanOrEqual(4);
    expect((window as unknown as { __pwned?: number }).__pwned).toBeUndefined();
  });

  it('makes no link of an address that is not http or https', () => {
    render(
      <FactCard
        item={item('a', {
          sources: [
            { title: 'Evil script', url: 'javascript:alert(1)', site: '' },
            { title: 'Data page', url: 'data:text/html,<b>x</b>', site: '' },
            { title: 'Fine page', url: 'https://example.org/ok', site: '' },
          ],
        })}
        onDecide={vi.fn()}
      />,
    );
    expect(screen.getAllByRole('link')).toHaveLength(1);
    expect(screen.getByText('Evil script').closest('a')).toBeNull();
    expect(screen.getByText('Data page').closest('a')).toBeNull();
  });

  it('Correct it opens a field with the found value; Save sends it; Keep as it is sends kept', async () => {
    const onDecide = vi.fn().mockResolvedValue(undefined);
    render(<FactCard item={item('a', { found: '20 years' })} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole('button', { name: 'Correct it' }));
    expect(screen.getByRole('textbox')).toHaveValue('20 years');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onDecide).toHaveBeenCalledWith(expect.objectContaining({ id: 'a' }), 'corrected', '20 years'));
    await waitFor(() => expect(screen.queryByRole('textbox')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: 'Keep as it is' }));
    await waitFor(() => expect(onDecide).toHaveBeenLastCalledWith(expect.objectContaining({ id: 'a' }), 'kept', undefined));
  });

  it('shows "Sources give different values" with one choice, Fine, for values_differ', () => {
    render(<FactCard item={item('a', { verdict: 'values_differ', found: '150 to 300' })} onDecide={vi.fn()} />);
    expect(screen.getByText('Sources give different values')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Fine' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Correct it' })).toBeNull();
  });

  it('shows no choice for a confirmed fact', () => {
    render(<FactCard item={item('a', { verdict: 'confirmed' })} onDecide={vi.fn()} />);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('shows the result and Undo once decided, and Undo writes open', async () => {
    const onDecide = vi.fn().mockResolvedValue(undefined);
    render(<FactCard item={item('a', { decision: 'corrected', correction: '20 years' })} onDecide={onDecide} />);
    expect(screen.getByText('Corrected: 20 years')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(onDecide).toHaveBeenCalledWith(expect.objectContaining({ id: 'a' }), 'open', undefined));
  });

  it('shows the reason when a decision fails', async () => {
    const onDecide = vi.fn().mockRejectedValue(new Error('The server refused.'));
    render(<FactCard item={item('a')} onDecide={onDecide} />);
    fireEvent.click(screen.getByRole('button', { name: 'Keep as it is' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The server refused.');
  });
});
