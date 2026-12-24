/**
 * The words of the program download on the job card (ADR-0159 D8.3, status update of 2026-12-24, FRE-1975).
 *
 * The server sends a system code, a file name, a size and a glibc floor. These helpers turn them
 * into the short sentences that the card shows. An unknown system shows its code, so a system
 * that a later server adds still gets a download button. A Go job offers two programs (FRE-1968):
 * Linux x86-64 and macOS on Apple silicon.
 */

/** The system as the card says it. */
const SYSTEM_LABEL: Readonly<Record<string, string>> = {
  'linux-x86_64': 'Linux, x86-64 (64-bit Intel or AMD)',
  'darwin-arm64': 'macOS, Apple silicon (M1 or newer)',
};

/** Why a job that succeeded has no download. */
const NOTE_TEXT: Readonly<Record<string, string>> = {
  no_program: 'The check built no program that has the name of the package, so there is no download.',
  too_large: 'The program is larger than 64 MB, so there is no download. The code is in the repo.',
  not_a_program:
    'The check did not produce a program file that Seshat can use, so there is no download.',
  not_linux_x86_64: 'The program is not for Linux x86-64, so there is no download.',
  not_darwin_arm64: 'The program is not for macOS on Apple silicon, so there is no download.',
  unavailable: 'The program could not be saved, so there is no download. The code is in the repo.',
};

/** The sentence for `no_program` of a Go job: its program is named after the module, not a package. */
const GO_NO_PROGRAM =
  'The check built no program that has the name of the module, so there is no download.';

/** The name of the system, for example "Linux, x86-64 (64-bit Intel or AMD)". */
export function programSystemLabel(system: string): string {
  return Object.prototype.hasOwnProperty.call(SYSTEM_LABEL, system) ? SYSTEM_LABEL[system] : system;
}

/** What the program needs from the system, or null when the file names no glibc version. */
export function programNeeds(libcFloor: string | null): string | null {
  return libcFloor === null ? null : `Needs glibc ${libcFloor} or newer.`;
}

/**
 * How to start the file. A download has no execute bit. On a Mac the first start is blocked,
 * because the program has no Apple developer signature: the steps are those of Apple's page
 * "Safely open apps on your Mac" (System Settings, Privacy & Security, Open Anyway). The button
 * appears only after the first blocked start, and macOS then asks for a password or Touch ID.
 */
export function programStartText(fileName: string, system = ''): string {
  const start = `To start it: chmod +x ${fileName}, then ./${fileName}`;
  if (system !== 'darwin-arm64') return start;
  return (
    `${start}. macOS blocks the first start. Then click Open Anyway in System Settings, Privacy & Security ` +
    '(it appears only after that block), start it again, and enter your password or Touch ID.'
  );
}

/**
 * The sentence for a program note, or null for a code that is not known. `kind` picks the words of
 * `no_program`: a Go program is named after its module.
 */
export function programNoteText(note: string | null | undefined, kind?: string): string | null {
  if (typeof note !== 'string') return null;
  if (note === 'no_program' && kind === 'go') return GO_NO_PROGRAM;
  return Object.prototype.hasOwnProperty.call(NOTE_TEXT, note) ? NOTE_TEXT[note] : null;
}

/** The size in MB with one decimal ("1.4 MB"), or in KB under 1 MB. */
export function programSize(bytes: number): string {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
