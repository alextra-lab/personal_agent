/**
 * What a dev-job kind is called in plain words (ADR-0159 Amendment 2, B8, FRE-1966).
 *
 * The approval card and the job card both name the kind, so the owner sees what the job builds:
 * a page, a Python program or a Rust program. An unknown kind gives `null`, and the card says
 * nothing about it.
 */

/** The kind as the approval card says it: `This job builds ...`. */
const KIND_PHRASE: Readonly<Record<string, string>> = {
  page: 'an interactive page',
  python: 'a Python program',
  rust: 'a Rust program',
  go: 'a Go program',
};

/** The kind as the job card shows it, next to the state. */
const KIND_LABEL: Readonly<Record<string, string>> = {
  page: 'Page',
  python: 'Python program',
  rust: 'Rust program',
  go: 'Go program',
};

function lookup(table: Readonly<Record<string, string>>, kind: unknown): string | null {
  if (typeof kind !== 'string') return null;
  return Object.prototype.hasOwnProperty.call(table, kind) ? table[kind] : null;
}

/** The phrase for a sentence ("a Rust program"), or `null` for a kind that is not known. */
export function jobKindPhrase(kind: unknown): string | null {
  return lookup(KIND_PHRASE, kind);
}

/** The short label for the job card ("Rust program"), or `null` for a kind that is not known. */
export function jobKindLabel(kind: unknown): string | null {
  return lookup(KIND_LABEL, kind);
}
