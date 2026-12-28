/**
 * The facts check: types, the API client and the small pure helpers (FRE-2011, FRE-2010).
 *
 * The server checks an answer in the background. It picks up to three statements, searches the web for each,
 * and stores one item per statement. This app shows the result as a help for the person, never as a verdict.
 *
 * CONTRACT. The shapes below follow the server PR of FRE-2011 (branch `fre-2011-facts-server`, which holds the
 * exact JSON of every route):
 *
 * - `GET /api/facts?session_id=` answers `{ enabled, lookup, limits, checks }`. With the switch off it answers
 *   200 with `enabled: false`: the app shows nothing.
 * - `GET /api/facts/open` answers `{ enabled, lookup, limits, total_open, sessions: [{ session_id, open_count, checks }] }`.
 * - `POST /api/facts/items/{id}/decision` takes `{ decision, correction }` and answers `{ item }`.
 * - `POST /api/facts/check` takes `{ session_id, message_id, text }` and answers 202 `{ check }` at once. The
 *   result comes later: as the `fact_check` event of the session stream, and in the next `GET`.
 * - `GET /api/facts?session_id=` also carries `unchecked: { count, max_usd }` (the answers without a finished check
 *   and the most that checking them can cost) and `run` (the progress of "Check this conversation", or null).
 * - `POST /api/facts/conversation` takes `{ session_id }`, starts the run and answers 202 `{ run, unchecked }`.
 * - `GET` and `POST /api/facts/settings` carry `{ lookup: 'on' | 'on_demand' | 'off' }`.
 * - `message_id` is the `trace_id` of the assistant turn. `start` and `end` are UTF-16 units of the stored text.
 * - The `fact_check` event carries the whole check of one answer. The newest event of a `message_id` wins.
 *
 * Errors: 404 with a string detail; 403, 409 and 422 with `{ code, message }`; a validation 422 with a list.
 * Nothing is kept in the browser: every request is `no-store`.
 *
 * All text that comes from the server (statement, quote, found value, source title) is rendered as text.
 * Links go through {@link safeHref}.
 */

import { SESHAT_API, authHeaders } from './agui-client';

export type FactVerdict = 'confirmed' | 'wrong' | 'unclear' | 'values_differ' | 'no_source';
export type FactDecision = 'open' | 'corrected' | 'kept' | 'unimportant';
export type CheckState = 'running' | 'done' | 'failed';
export type Origin = 'auto' | 'ask';
export type Relevance = 'core' | 'act' | 'detail';
/** On: every answer. on_demand: only "Check this". off: never. */
export type Lookup = 'on' | 'on_demand' | 'off';

export const VERDICTS: readonly FactVerdict[] = ['confirmed', 'wrong', 'unclear', 'values_differ', 'no_source'];
export const DECISIONS: readonly FactDecision[] = ['open', 'corrected', 'kept', 'unimportant'];
export const LOOKUPS: readonly Lookup[] = ['on', 'on_demand', 'off'];

/** The longest text that "Check this" sends. The server takes 8 to 600; the ticket says 300. */
export const MAX_SELECTION = 300;
/** The shortest text that the server accepts. */
export const MIN_SELECTION = 8;
/** The longest correction that the server accepts. */
export const MAX_CORRECTION = 1000;

export interface FactSource {
  title: string;
  url: string;
  site: string;
}

export interface FactItem {
  id: string;
  statement: string;
  /** The words of the statement in the stored answer. */
  quote: string;
  /** Start and end of the quote in the stored text (UTF-16 units). Null when it was not found exactly once. */
  start: number | null;
  end: number | null;
  verdict: FactVerdict;
  /** The value or the deciding sentence that the sources give. At most 200 characters. */
  found: string | null;
  sources: FactSource[];
  decision: FactDecision;
  decided_at: string | null;
  /** The text of the correction, when the decision is `corrected`. Falls back to `found`. */
  correction: string | null;
  /** True for the main statement (the one that answers the question). */
  main: boolean;
  /** How much the statement matters (FRE-2031): the main point, a thing to act on, or a detail. Null when unknown. */
  relevance: Relevance | null;
  /** The round (of three statements) that checked it. Null for an item of before the rounds. */
  round: number | null;
  /** `ask` for an item of "Check this". */
  origin: Origin;
}

export interface FactCheck {
  id: string;
  /** The trace id of the assistant turn that was checked. */
  message_id: string;
  state: CheckState;
  /** A code when the check ended early, for example `daily_limit`. Empty otherwise. */
  reason: string;
  created_at: string | null;
  finished_at?: string | null;
  items: FactItem[];
  /** Statements that wait for a round (FRE-2031). 0 when the list is done or the check is old. */
  pending: number;
  /** The count of the statements that the list found. 0 for a check of before the rounds. */
  listed: number;
  /** The rounds that ended. */
  rounds: number;
}

/** The answers of a conversation without a finished check. `maxUsd` is the server's highest possible cost. */
export interface Unchecked {
  count: number;
  maxUsd: number;
}

/** The progress of "Check this conversation". `stopped` is the code of the reason that ended it early. */
export interface RunProgress {
  total: number;
  done: number;
  stopped: string | null;
  active: boolean;
}

export interface SessionFacts {
  /** False when the server switch is off. */
  enabled: boolean;
  lookup: Lookup | null;
  checks: FactCheck[];
  /** The text for the pause (a limit of the day), or null. */
  paused: string | null;
  /** Null when the server does not say (an older server). */
  unchecked: Unchecked | null;
  run: RunProgress | null;
}

export interface OpenFacts {
  enabled: boolean;
  /** The sum of the open items that are red (wrong or values_differ) over all conversations. */
  total: number;
  /** The red count of each conversation. */
  counts: Record<string, number>;
  /** The conversations with their checks (open items only). */
  sessions: { session_id: string; open_count: number; checks: FactCheck[] }[];
}

// ---------------------------------------------------------------------------
// Parsing: the answer of the server is never trusted
// ---------------------------------------------------------------------------

function str(v: unknown): string {
  return typeof v === 'string' ? v : '';
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return v !== null && typeof v === 'object' && !Array.isArray(v);
}

function index(v: unknown): number | null {
  return typeof v === 'number' && Number.isInteger(v) && v >= 0 ? v : null;
}

function parseLookup(v: unknown): Lookup | null {
  return LOOKUPS.find((l) => l === v) ?? null;
}

/** One item, or null when its shape is wrong. */
export function parseItem(raw: unknown): FactItem | null {
  if (!isRecord(raw)) return null;
  const id = str(raw.id);
  const verdict = VERDICTS.find((v) => v === raw.verdict);
  if (id === '' || verdict === undefined) return null;
  const decision = DECISIONS.find((d) => d === raw.decision) ?? 'open';
  const sources: FactSource[] = [];
  if (Array.isArray(raw.sources)) {
    for (const s of raw.sources) {
      if (!isRecord(s)) continue;
      const url = str(s.url);
      if (url === '') continue;
      sources.push({ title: str(s.title), url, site: str(s.site) });
    }
  }
  const found = typeof raw.found === 'string' && raw.found !== '' ? raw.found : null;
  const correction = typeof raw.correction === 'string' && raw.correction !== '' ? raw.correction : null;
  return {
    id,
    statement: str(raw.statement),
    quote: str(raw.quote),
    start: index(raw.start),
    end: index(raw.end),
    verdict,
    found,
    sources,
    decision,
    decided_at: typeof raw.decided_at === 'string' ? raw.decided_at : null,
    correction,
    main: raw.main === true,
    relevance: (['core', 'act', 'detail'] as const).find((r) => r === raw.relevance) ?? null,
    round: typeof raw.round === 'number' && Number.isInteger(raw.round) && raw.round > 0 ? raw.round : null,
    origin: raw.origin === 'ask' ? 'ask' : 'auto',
  };
}

/** One check (one answer), or null when its shape is wrong. Also the value of the `fact_check` event. */
export function parseCheck(raw: unknown): FactCheck | null {
  if (!isRecord(raw)) return null;
  const id = str(raw.id);
  const messageId = str(raw.message_id);
  const state = (['running', 'done', 'failed'] as const).find((s) => s === raw.state);
  if (id === '' || messageId === '' || state === undefined) return null;
  const items: FactItem[] = [];
  if (Array.isArray(raw.items)) {
    for (const i of raw.items) {
      const item = parseItem(i);
      if (item !== null) items.push(item);
    }
  }
  return {
    id,
    message_id: messageId,
    state,
    reason: str(raw.reason),
    created_at: typeof raw.created_at === 'string' ? raw.created_at : null,
    finished_at: typeof raw.finished_at === 'string' ? raw.finished_at : null,
    items,
    pending: count(raw.pending),
    listed: count(raw.listed),
    rounds: count(raw.rounds),
  };
}

function parseChecks(raw: unknown): FactCheck[] {
  const checks: FactCheck[] = [];
  if (Array.isArray(raw)) {
    for (const c of raw) {
      const check = parseCheck(c);
      if (check !== null) checks.push(check);
    }
  }
  return checks;
}

/** The text for the code of a pause (`limits.paused`). */
export function pauseText(code: string): string {
  if (code === 'daily_limit') return 'The limit of the day for facts checks is reached. The checks resume tomorrow.';
  return 'The facts checks are paused.';
}

function pausedOf(raw: Record<string, unknown>): string | null {
  const limits = raw.limits;
  if (isRecord(limits) && typeof limits.paused === 'string' && limits.paused !== '') return pauseText(limits.paused);
  return null;
}

function count(v: unknown): number {
  return typeof v === 'number' && Number.isInteger(v) && v >= 0 ? v : 0;
}

function parseUnchecked(raw: unknown): Unchecked | null {
  if (!isRecord(raw)) return null;
  const usd = typeof raw.max_usd === 'number' && raw.max_usd >= 0 ? raw.max_usd : 0;
  return { count: count(raw.count), maxUsd: usd };
}

function parseRun(raw: unknown): RunProgress | null {
  if (!isRecord(raw)) return null;
  const stopped = typeof raw.stopped === 'string' && raw.stopped !== '' ? raw.stopped : null;
  return { total: count(raw.total), done: count(raw.done), stopped, active: raw.active === true };
}

export function parseSessionFacts(raw: unknown): SessionFacts {
  if (!isRecord(raw)) return { enabled: false, lookup: null, checks: [], paused: null, unchecked: null, run: null };
  return {
    enabled: raw.enabled === true,
    lookup: parseLookup(raw.lookup),
    checks: parseChecks(raw.checks),
    paused: pausedOf(raw),
    unchecked: parseUnchecked(raw.unchecked),
    run: parseRun(raw.run),
  };
}

export function parseOpenFacts(raw: unknown): OpenFacts {
  const empty: OpenFacts = { enabled: false, total: 0, counts: {}, sessions: [] };
  if (!isRecord(raw)) return empty;
  const sessions: OpenFacts['sessions'] = [];
  const counts: Record<string, number> = {};
  if (Array.isArray(raw.sessions)) {
    for (const s of raw.sessions) {
      if (!isRecord(s)) continue;
      const sessionId = str(s.session_id);
      if (sessionId === '') continue;
      const open = typeof s.open_count === 'number' && s.open_count > 0 ? s.open_count : 0;
      sessions.push({ session_id: sessionId, open_count: open, checks: parseChecks(s.checks) });
      if (open > 0) counts[sessionId] = open;
    }
  }
  const total = typeof raw.total_open === 'number' ? raw.total_open : Object.values(counts).reduce((a, b) => a + b, 0);
  return { enabled: raw.enabled === true, total, counts, sessions };
}

// ---------------------------------------------------------------------------
// API client
// ---------------------------------------------------------------------------

/** Raised on a non-2xx answer. `code` is the code of the server when it sends one. */
export class FactsApiError extends Error {
  readonly status: number;
  readonly code: string | null;

  constructor(status: number, message: string, code: string | null = null) {
    super(message);
    this.name = 'FactsApiError';
    this.status = status;
    this.code = code;
  }
}

/** What the person reads for a code of the server. */
const CODE_TEXT: Record<string, string> = {
  lookup_off: 'The facts check is off. Turn it on in the settings.',
  no_lookup_outline: 'A conversation that uses an outline is never looked up on the internet.',
  daily_limit: 'The limit of the day for facts checks is reached. Try again tomorrow.',
  search_limit: 'This answer has used all its searches already.',
  running: 'A check of this answer is still running. Try again in a moment.',
  text_not_in_answer:
    'This text was not found in the answer as it was written. Select plain words inside one paragraph.',
  correction_needed: 'Write the correction first.',
  ask_limit: 'The limit of checks on demand for this answer is reached.',
  private_check_failed: 'The privacy check did not answer, so nothing was searched. Try again later.',
  private_text: 'This looks private, so it is not searched on the internet.',
};

async function failure(resp: Response): Promise<FactsApiError> {
  let message = `The server answered ${resp.status}.`;
  let code: string | null = null;
  try {
    const body = (await resp.json()) as { detail?: unknown };
    const d = body.detail;
    if (typeof d === 'string') message = d;
    else if (isRecord(d)) {
      if (typeof d.message === 'string') message = d.message;
      if (typeof d.code === 'string') code = d.code;
    } else if (Array.isArray(d)) message = 'The server could not take this request.';
  } catch {
    // not JSON: keep the generic text
  }
  return new FactsApiError(resp.status, code !== null && code in CODE_TEXT ? CODE_TEXT[code] : message, code);
}

async function request(path: string, init: RequestInit = {}): Promise<unknown> {
  const resp = await fetch(`${SESHAT_API}/api/facts${path}`, {
    ...init,
    headers: { ...authHeaders(), ...(init.body ? { 'Content-Type': 'application/json' } : {}) },
    cache: 'no-store',
  });
  if (!resp.ok) throw await failure(resp);
  return resp.json();
}

/** The checks of one conversation. `enabled` is false when the server switch is off. */
export async function getSessionFacts(sessionId: string): Promise<SessionFacts> {
  return parseSessionFacts(await request(`?session_id=${encodeURIComponent(sessionId)}`));
}

/** The open items of all conversations of the user. `enabled` is false when the server switch is off. */
export async function getOpenFacts(): Promise<OpenFacts> {
  return parseOpenFacts(await request('/open'));
}

function itemOf(raw: unknown): FactItem {
  const item = parseItem(isRecord(raw) && isRecord(raw.item) ? raw.item : raw);
  if (item === null) throw new FactsApiError(502, 'The server answer has an unknown shape.');
  return item;
}

/**
 * Writes the decision of one item. `open` is Undo. `corrected` needs the text of the correction.
 * Answers the item as it is now.
 */
export async function decideItem(
  itemId: string,
  decision: FactDecision,
  correction?: string,
): Promise<FactItem> {
  const raw = await request(`/items/${encodeURIComponent(itemId)}/decision`, {
    method: 'POST',
    body: JSON.stringify({ decision, correction: correction ?? null }),
  });
  return itemOf(raw);
}

/**
 * "Check this": starts the check of a text that the person selected in an answer. The server answers at
 * once with the running check. A text that looks private is refused with 409 `private_text` until the
 * person confirms (`confirmPrivate`). The items arrive later, in the event and in {@link getSessionFacts}.
 */
export async function startCheck(
  sessionId: string,
  messageId: string,
  text: string,
  confirmPrivate = false,
): Promise<FactCheck> {
  // `confirm_private` goes only after the person said "Search anyway" for a text that looks private (409).
  const raw = await request('/check', {
    method: 'POST',
    body: JSON.stringify({
      session_id: sessionId,
      message_id: messageId,
      text,
      ...(confirmPrivate ? { confirm_private: true } : {}),
    }),
  });
  const check = parseCheck(isRecord(raw) ? raw.check : null);
  if (check === null) throw new FactsApiError(502, 'The server answer has an unknown shape.');
  return check;
}

/**
 * "Check this conversation": the server queues the answers without a finished check, newest first, and answers
 * at once with the progress. A second call during a run starts nothing and answers the same run.
 */
export async function startConversationCheck(
  sessionId: string,
): Promise<{ run: RunProgress | null; unchecked: Unchecked | null }> {
  const raw = await request('/conversation', { method: 'POST', body: JSON.stringify({ session_id: sessionId }) });
  if (!isRecord(raw)) throw new FactsApiError(502, 'The server answer has an unknown shape.');
  return { run: parseRun(raw.run), unchecked: parseUnchecked(raw.unchecked) };
}

/** The line that tells why a run stopped before its end, or null when it did not. */
export function runStopText(code: string | null): string | null {
  if (code === null) return null;
  if (code === 'daily_limit') return 'The limit of the day for facts checks is reached.';
  if (code === 'not_allowed') return 'The facts check was turned off.';
  return 'The run stopped, because a service did not answer.';
}

/** The setting of the user. `enabled` is false when the server switch is off. */
export async function getLookup(): Promise<{ enabled: boolean; lookup: Lookup | null }> {
  const raw = await request('/settings');
  if (!isRecord(raw)) return { enabled: false, lookup: null };
  return { enabled: raw.enabled === true, lookup: parseLookup(raw.lookup) };
}

export async function setLookup(lookup: Lookup): Promise<Lookup> {
  const raw = await request('/settings', { method: 'POST', body: JSON.stringify({ lookup }) });
  return (isRecord(raw) ? parseLookup(raw.lookup) : null) ?? lookup;
}

// ---------------------------------------------------------------------------
// Pure helpers
// ---------------------------------------------------------------------------

/** Links go to http and https only. Anything else (javascript:, data:, a relative path) is not a link. */
export function safeHref(url: string): string | null {
  try {
    const u = new URL(url);
    return u.protocol === 'http:' || u.protocol === 'https:' ? u.href : null;
  } catch {
    return null;
  }
}

/** An item that wants a decision from the person: a wrong fact or one with different values, still open. */
export function needsReview(item: FactItem): boolean {
  return item.decision === 'open' && (item.verdict === 'wrong' || item.verdict === 'values_differ');
}

export type IconState =
  /** Grey: no check ran in this conversation yet. */
  | { kind: 'idle' }
  | { kind: 'running' }
  | { kind: 'open'; count: number }
  | { kind: 'confirmed' }
  /** The main statement is neither confirmed nor wrong. */
  | { kind: 'unclear' }
  /** The answer holds no statement to verify. */
  | { kind: 'nothing' }
  /** The last check ended early (a limit, a service that was down). */
  | { kind: 'failed' };

/** The last check that ended, or undefined when none ran. */
export function lastCheck(checks: readonly FactCheck[]): FactCheck | undefined {
  return [...checks].reverse().find((c) => c.state !== 'running');
}

/**
 * The state of the header icon of a conversation. The icon is always there while the server switch is on (owner,
 * 2026-12-28): grey when no check ran, else the status of the last one.
 *
 * Red with the number of open items; else a turning ring while a check runs; else the result of the last check.
 * Red wins over the ring: an open item needs the person now. The server sends `icon` and `open_count` too, which
 * the app does not need, because decisions of the person change the items first.
 */
export function iconState(checks: readonly FactCheck[]): IconState {
  const open = checks.reduce((n, c) => n + c.items.filter(needsReview).length, 0);
  if (open > 0) return { kind: 'open', count: open };
  if (checks.some((c) => c.state === 'running')) return { kind: 'running' };
  const last = lastCheck(checks);
  if (last === undefined) return { kind: 'idle' };
  if (last.items.length > 0) return { kind: mainItem(last).verdict === 'confirmed' ? 'confirmed' : 'unclear' };
  return { kind: last.state === 'done' ? 'nothing' : 'failed' };
}

/** The status in words, for the facts view and for a screen reader. */
export const STATUS_TEXT: Record<Exclude<IconState['kind'], 'open'>, string> = {
  idle: 'No facts check yet',
  running: 'Facts check is running',
  confirmed: 'Main facts confirmed',
  unclear: 'Facts checked, the main one is not clear',
  nothing: 'Checked, no fact to verify',
  failed: 'The last check did not finish',
};

/** When a check ended, in milliseconds, or null when the server does not say. */
export function checkedAt(check: FactCheck | undefined): number | null {
  const at = Date.parse(check?.finished_at ?? check?.created_at ?? '');
  return Number.isNaN(at) ? null : at;
}

/** The main statement: the flagged one, else the first. Call only with at least one item. */
export function mainItem(check: FactCheck): FactItem {
  return check.items.find((i) => i.main) ?? check.items[0];
}

/**
 * The line under an answer, or null when there are no items. A check that runs again for "Check this" keeps
 * its old items, so the line stays while it runs.
 */
export function summaryLine(check: FactCheck): string | null {
  const n = check.items.length;
  // During the rounds, and after a stop in the middle (FRE-2031): "3 of 9 facts", short, one line on a phone.
  if (check.pending > 0 && (check.state === 'running' || check.state === 'failed')) {
    const progress = `${n} of ${n + check.pending} facts`;
    const waiting = check.items.filter(needsReview).length;
    if (waiting > 0) return `${progress} · ${waiting} to review`;
    return check.state === 'failed' ? `${progress} · stopped` : progress;
  }
  if (n === 0) return null;
  const facts = `${n} ${n === 1 ? 'fact' : 'facts'}`;
  const open = check.items.filter(needsReview).length;
  if (open > 0) return `${facts} · ${open} to review`;
  const confirmed = check.items.filter((i) => i.verdict === 'confirmed').length;
  if (confirmed === n) return `${facts} · ${n === 1 ? 'confirmed' : 'all confirmed'}`;
  // An item that the person decided is not "unclear" any more: then the plain line stays.
  const unclear = check.items.filter((i) => i.verdict === 'unclear' || i.verdict === 'no_source').length;
  if (unclear + confirmed < n) return `${facts} · none to review`;
  return `${facts}${confirmed > 0 ? ` · ${confirmed} confirmed` : ''} · ${unclear} unclear`;
}

/** The time of a check, as short as it can be: "21:27" today, "3 Dec" before. */
export function shortTime(at: number, now: number = Date.now()): string {
  const d = new Date(at);
  if (d.toDateString() === new Date(now).toDateString()) {
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  }
  return `${d.getDate()} ${d.toLocaleString('en-GB', { month: 'short' })}`;
}

/** The check of one assistant turn. */
export function checkForMessage(checks: readonly FactCheck[], traceId: string | undefined): FactCheck | undefined {
  if (traceId === undefined || traceId === '') return undefined;
  return checks.find((c) => c.message_id === traceId);
}

/** The newest event of a message wins: the check replaces the one of the same answer, or is added. */
export function upsertCheck(checks: readonly FactCheck[], check: FactCheck): FactCheck[] {
  const at = checks.findIndex((c) => c.message_id === check.message_id);
  if (at === -1) return [...checks, check];
  return checks.map((c, i) => (i === at ? check : c));
}
