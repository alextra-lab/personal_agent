/**
 * useKeyboardInset — how many pixels of the layout viewport the on-screen keyboard covers (FRE-2004).
 *
 * On iPhone the keyboard does not shrink the layout viewport. It shrinks `visualViewport`. A sheet that is
 * fixed to the bottom then sits under the keyboard. This hook gives the covered height, so that the
 * action bar of the sheet can stay above the keyboard. It is 0 where `visualViewport` does not exist.
 */

'use client';

import { useEffect, useState } from 'react';

/** The height of the layout viewport that the keyboard covers, in CSS pixels. */
export function keyboardInset(): number {
  const viewport = window.visualViewport;
  if (!viewport) return 0;
  return Math.max(0, Math.round(window.innerHeight - viewport.height - viewport.offsetTop));
}

export function useKeyboardInset(): number {
  const [inset, setInset] = useState(0);
  useEffect(() => {
    const viewport = window.visualViewport;
    if (!viewport) return;
    const update = () => setInset(keyboardInset());
    update();
    viewport.addEventListener('resize', update);
    viewport.addEventListener('scroll', update);
    return () => {
      viewport.removeEventListener('resize', update);
      viewport.removeEventListener('scroll', update);
    };
  }, []);
  return inset;
}
