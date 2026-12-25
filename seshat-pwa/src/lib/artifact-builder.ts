/**
 * The line that names the model(s) that built a page (FRE-1999).
 *
 * `built_by` is the ordered list of catalog keys from the gateway: the builder first, then a model
 * that changed and published the page later. An old page has an empty list and shows nothing.
 */

/**
 * Describe who built a page.
 *
 * @param builtBy - The ordered catalog keys, or undefined for a gateway that sends none.
 * @returns A short line, or null when no model is known.
 */
export function builtByLabel(builtBy: readonly string[] | undefined): string | null {
  if (!builtBy || builtBy.length === 0) return null;
  const [first, second, ...rest] = builtBy;
  let label = `Built by ${first}`;
  if (second !== undefined) label += `, changed by ${second}`;
  for (const model of rest) label += `, then by ${model}`;
  return label;
}
