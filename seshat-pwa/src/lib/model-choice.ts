/**
 * Helpers for the model choice on an approval card (ADR-0159 Amendment 1, Q2; FRE-1824).
 *
 * The gateway sends the models, their labels and their catalog prices in the
 * `tool_approval_request` envelope. The PWA holds no list of its own.
 */

import type { ModelChoice, ModelChoiceOption } from '@/lib/types';

function isOption(value: unknown): value is ModelChoiceOption {
  if (value === null || typeof value !== 'object') return false;
  const v = value as Record<string, unknown>;
  return (
    typeof v.id === 'string' &&
    v.id.length > 0 &&
    typeof v.label === 'string' &&
    typeof v.input_usd_per_mtok === 'string' &&
    typeof v.output_usd_per_mtok === 'string'
  );
}

/**
 * Check the shape of the `model_choice` field of an approval request.
 *
 * A bad value gives `undefined`, so the card shows with no selector and the answer names no
 * model. The gateway then applies the default. A malformed field never throws in the render.
 *
 * @param value - The `model_choice` field of the envelope.
 * @returns The choice, or undefined when the value is absent or is not a choice.
 */
export function parseModelChoice(value: unknown): ModelChoice | undefined {
  if (value === null || typeof value !== 'object') return undefined;
  const v = value as Record<string, unknown>;
  if (!Array.isArray(v.options) || v.options.length === 0) return undefined;
  if (!v.options.every(isOption)) return undefined;
  const options = v.options as ModelChoiceOption[];
  if (typeof v.default !== 'string' || !options.some((o) => o.id === v.default)) return undefined;
  return { options, default: v.default };
}

/**
 * The price line of one model: the catalog price per million tokens, in USD.
 *
 * @param option - The model.
 * @returns For example `$2.12 in / $6.49 out per M tokens`.
 */
export function formatModelPrice(option: ModelChoiceOption): string {
  return `$${option.input_usd_per_mtok} in / $${option.output_usd_per_mtok} out per M tokens`;
}
