import type { DeploymentView } from '@/lib/types';

/**
 * The short text of a model that answers through its hosted fallback (FRE-2048), for example
 * "Nextbit fallback". `null` when the model is not in fallback. The state comes from the server
 * (`DeploymentView.in_fallback`): the app never guesses it.
 */
export function fallbackLabel(candidate: DeploymentView | undefined): string | null {
  if (!candidate?.in_fallback) return null;
  const provider = candidate.fallback_provider ?? 'hosted';
  return `${provider.charAt(0).toUpperCase()}${provider.slice(1)} fallback`;
}

/**
 * The dot in front of a model: green for a model that runs locally, amber for a hosted one,
 * orange with a ring for a local model that answers through its hosted fallback. Amber and
 * orange are close, so the orange dot is bigger, stronger and ringed, and it carries its text
 * as an accessible label.
 */
export function ModelDot({ candidate }: { candidate: DeploymentView | undefined }) {
  const label = fallbackLabel(candidate);
  if (label) {
    return (
      <span
        role="img"
        aria-label={label}
        data-testid="model-dot-fallback"
        className="w-2 h-2 rounded-full flex-shrink-0 bg-orange-500 ring-2 ring-orange-300 dark:ring-orange-400/60"
      />
    );
  }
  return (
    <span
      className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${
        candidate?.placement === 'local' ? 'bg-emerald-400' : 'bg-amber-400'
      }`}
    />
  );
}
