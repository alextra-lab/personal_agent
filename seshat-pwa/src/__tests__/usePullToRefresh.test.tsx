/**
 * FRE-2025: the pull down at the top of a list.
 *
 * jsdom has no touch scroll, so these tests send touch events by hand and read what the hook does with
 * them: whether it refreshes, and whether it takes the move from the browser (`preventDefault`).
 */

import { render, fireEvent, act } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach, type Mock } from 'vitest';
import { useRef } from 'react';

import { usePullToRefresh } from '@/hooks/usePullToRefresh';

let onRefresh: Mock<() => Promise<unknown>>;
let disabled = false;

function Harness() {
  const container = useRef<HTMLDivElement>(null);
  const sign = useRef<HTMLDivElement>(null);
  usePullToRefresh({ containerRef: container, indicatorRef: sign, onRefresh: () => onRefresh(), disabled });
  return (
    <div ref={container} data-testid="list">
      <p data-testid="text">text</p>
      <section data-testid="outline-card">
        <span data-testid="in-card">item</span>
      </section>
      <div role="dialog">
        <span data-testid="in-dialog">x</span>
      </div>
      <textarea data-testid="field" />
      <div ref={sign} data-testid="sign" />
    </div>
  );
}

function setup() {
  const view = render(<Harness />);
  const list = view.getByTestId('list');
  return { view, list };
}

/** One finger: down at (x, y), moves by the steps, and up. Returns the move events. */
function finger(target: Element, steps: [number, number][], end = true): TouchEvent[] {
  const moves: TouchEvent[] = [];
  fireEvent.touchStart(target, { touches: [{ clientX: 100, clientY: 100 }] });
  for (const [x, y] of steps) {
    const ev = new Event('touchmove', { bubbles: true, cancelable: true }) as unknown as TouchEvent;
    Object.defineProperty(ev, 'touches', { value: [{ clientX: x, clientY: y }] });
    act(() => {
      target.dispatchEvent(ev);
    });
    moves.push(ev);
  }
  if (end) fireEvent.touchEnd(target);
  return moves;
}

beforeEach(() => {
  onRefresh = vi.fn<() => Promise<unknown>>().mockResolvedValue(undefined);
  disabled = false;
});
afterEach(() => vi.useRealTimers());

describe('pull to refresh', () => {
  it('a pull of more than 70 px from the very top refreshes one time, and takes the move from the browser', async () => {
    const { view } = setup();
    const moves = finger(view.getByTestId('text'), [[100, 120], [100, 150], [100, 185]]);
    await act(async () => {});
    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(moves.every((m) => m.defaultPrevented)).toBe(true);
  });

  it('a shorter pull does nothing', async () => {
    const { view } = setup();
    finger(view.getByTestId('text'), [[100, 130], [100, 160]]);
    await act(async () => {});
    expect(onRefresh).not.toHaveBeenCalled();
  });

  it('a pull from the middle of the list does nothing, and no move is taken', async () => {
    const { view, list } = setup();
    list.scrollTop = 300;
    const moves = finger(view.getByTestId('text'), [[100, 150], [100, 200], [100, 230]]);
    await act(async () => {});
    expect(onRefresh).not.toHaveBeenCalled();
    expect(moves.some((m) => m.defaultPrevented)).toBe(false);
  });

  it('a scroll that arrives at the top with speed never refreshes', async () => {
    const { view, list } = setup();
    fireEvent.scroll(list); // the list rolled a moment ago
    finger(view.getByTestId('text'), [[100, 150], [100, 200], [100, 230]]);
    await act(async () => {});
    expect(onRefresh).not.toHaveBeenCalled();
  });

  it('a touch that goes up, or sideways, is an ordinary touch: nothing is taken', async () => {
    const { view } = setup();
    const up = finger(view.getByTestId('text'), [[100, 80], [100, 40]]);
    const sideways = finger(view.getByTestId('text'), [[140, 105], [200, 110], [260, 120]]);
    await act(async () => {});
    expect([...up, ...sideways].some((m) => m.defaultPrevented)).toBe(false);
    expect(onRefresh).not.toHaveBeenCalled();
  });

  it.each([
    ['the outline card', 'in-card'],
    ['a dialog', 'in-dialog'],
    ['a field', 'field'],
  ])('does not start in %s', async (_name, id) => {
    const { view } = setup();
    const moves = finger(view.getByTestId(id), [[100, 150], [100, 200], [100, 230]]);
    await act(async () => {});
    expect(onRefresh).not.toHaveBeenCalled();
    expect(moves.some((m) => m.defaultPrevented)).toBe(false);
  });

  it('does nothing while it is disabled', async () => {
    disabled = true;
    const { view } = setup();
    finger(view.getByTestId('text'), [[100, 150], [100, 200], [100, 230]]);
    await act(async () => {});
    expect(onRefresh).not.toHaveBeenCalled();
  });

  it('while a refresh runs, a second pull does nothing', async () => {
    let finish!: () => void;
    onRefresh = vi.fn<() => Promise<unknown>>(() => new Promise<void>((resolve) => (finish = resolve)));
    const { view } = setup();
    finger(view.getByTestId('text'), [[100, 150], [100, 200], [100, 230]]);
    await act(async () => {});
    finger(view.getByTestId('text'), [[100, 150], [100, 200], [100, 230]]);
    await act(async () => {});
    expect(onRefresh).toHaveBeenCalledTimes(1);
    await act(async () => finish());
    finger(view.getByTestId('text'), [[100, 150], [100, 200], [100, 230]]);
    await act(async () => {});
    expect(onRefresh).toHaveBeenCalledTimes(2);
  });

  it('a touch with two fingers does nothing', async () => {
    const { view } = setup();
    fireEvent.touchStart(view.getByTestId('text'), {
      touches: [{ clientX: 100, clientY: 100 }, { clientX: 150, clientY: 100 }],
    });
    fireEvent.touchEnd(view.getByTestId('text'));
    expect(onRefresh).not.toHaveBeenCalled();
  });
});
