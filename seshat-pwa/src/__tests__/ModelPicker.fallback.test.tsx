/**
 * FRE-2048: a local model that answers through its hosted fallback shows an orange ringed dot and
 * the short text "Nextbit fallback". The state comes from the server (`in_fallback`), and the dot
 * goes back to green when the next config read says the model is local again.
 */

import { render, screen, fireEvent } from '@testing-library/react';
import { vi, describe, it, expect } from 'vitest';

import { ModelPicker } from '@/components/ModelPicker';
import type { DeploymentView } from '@/lib/types';

const LOCAL: DeploymentView = {
  key: 'muse-glimmer-1.5',
  id: 'unsloth/muse-glimmer-1.5-ud-iq4-xs',
  provider: 'slm_local',
  placement: 'local',
  kind: 'llm',
  status: 'preview',
  summary: 'Muse Glimmer 1.5 on the Mac',
  context_length: 131072,
  max_tokens: 16384,
  supports_vision: true,
  supports_pdf_document: false,
  input_cost_per_token: null,
  output_cost_per_token: null,
};

const IN_FALLBACK: DeploymentView = { ...LOCAL, in_fallback: true, fallback_provider: 'nextbit' };

const CLOUD: DeploymentView = {
  key: 'claude_sonnet',
  id: 'claude-sonnet-5',
  provider: 'anthropic',
  placement: 'cloud',
  kind: 'llm',
  status: 'active',
  summary: 'Claude Sonnet',
  context_length: 200000,
  max_tokens: 32768,
  supports_vision: true,
  supports_pdf_document: true,
  input_cost_per_token: 0.000003,
  output_cost_per_token: 0.000015,
  in_fallback: false,
};

function picker(candidates: DeploymentView[], selectedKey: string) {
  return (
    <ModelPicker candidates={candidates} selectedKey={selectedKey} hydrated={true} onSelect={vi.fn()} />
  );
}

describe('ModelPicker in fallback (FRE-2048)', () => {
  it('shows an orange ringed dot, not the green or amber one', () => {
    render(picker([IN_FALLBACK, CLOUD], LOCAL.key));
    const dot = screen.getByTestId('model-dot-fallback');
    expect(dot.className).toContain('bg-orange-500');
    expect(dot.className).toContain('ring-2');
    expect(dot.className).not.toContain('bg-emerald-400');
    expect(dot.className).not.toContain('bg-amber-400');
  });

  it('carries the text "Nextbit fallback" as the accessible label of the dot', () => {
    render(picker([IN_FALLBACK, CLOUD], LOCAL.key));
    expect(screen.getByRole('img', { name: 'Nextbit fallback' })).toBeInTheDocument();
  });

  it('shows the text in the open list, beside the key', () => {
    render(picker([IN_FALLBACK, CLOUD], LOCAL.key));
    fireEvent.click(screen.getByLabelText('Choose model'));
    expect(screen.getByText('Nextbit fallback')).toBeVisible();
  });

  it('keeps the model name as the label of the button', () => {
    render(picker([IN_FALLBACK, CLOUD], LOCAL.key));
    expect(screen.getByLabelText('Choose model')).toHaveTextContent('muse-glimmer-1.5');
  });

  it('leaves a model that is not in fallback green (local) and amber (cloud)', () => {
    const { container, rerender } = render(picker([LOCAL, CLOUD], LOCAL.key));
    expect(container.querySelector('.bg-emerald-400')).not.toBeNull();
    expect(screen.queryByTestId('model-dot-fallback')).toBeNull();
    rerender(picker([LOCAL, CLOUD], CLOUD.key));
    expect(container.querySelector('.bg-amber-400')).not.toBeNull();
    expect(container.querySelector('.bg-orange-500')).toBeNull();
  });

  it('turns green again when the next config read drops the mark, with no reload', () => {
    const { container, rerender } = render(picker([IN_FALLBACK, CLOUD], LOCAL.key));
    expect(screen.getByTestId('model-dot-fallback')).toBeInTheDocument();
    rerender(picker([LOCAL, CLOUD], LOCAL.key));
    expect(screen.queryByTestId('model-dot-fallback')).toBeNull();
    expect(container.querySelector('.bg-emerald-400')).not.toBeNull();
    expect(screen.queryByText('Nextbit fallback')).toBeNull();
  });

  it('never guesses: a local model with no mark from the server stays green', () => {
    const { container } = render(picker([LOCAL], LOCAL.key));
    expect(container.querySelector('.bg-orange-500')).toBeNull();
  });
});
