/**
 * The facts check: types, the API client and the small pure helpers (FRE-2011, FRE-2010).
 *
 * The server checks an answer in the background. It picks up to three statements, searches the web for each,
 * and stores one item per statement. This app shows the result as a help for the person, never as a verdict.
 *
 * CONTRACT. The shapes below are the app side of the contract in the ticket FRE-2011. The ticket names the
 * fields of the tables (`fact_checks`, `fact_items`) and the four routes. It does not spell the JSON. Every
 * assumption of this file is listed here, so that a mismatch with the server is a change in this file only:
 *
 * - `GET /api/facts?session_id=` answers `{ enabled?, paused?, checks: FactCheck[] }`.
 * - `GET /api/facts/open` answers `{ items: OpenFactItem[], sessions: { session_id, open }[] }`.
 * - `POST /api/facts/items/{id}/decision` takes `{ decision, correction? }` and answers the item.
 * - `POST /api/facts/check` takes `{ session_id, message_id, text }` and answers the item.
 * - `GET` and `PUT /api/facts/settings` carry `{ lookup: 'on' | 'ask' | 'off' }`.
 * - `message_id` is the `trace_id` of the assistant turn: a stored message has no other id that the app and
 *   the server share (`GET /api/v1/sessions/{id}/messages` returns the raw message dicts).
 * - The main statement of an answer is the first item (`position` 0 or `main: true`).
 *
 * A 404 on any read means that the server switch (`AGENT_FACT_CHECK_ENABLED`) is off: the app shows nothing.
 * Nothing is kept in the browser: every request is `no-store`.
 *
 * All text that comes from the server (statement, quote, found value, source title) is rendered as text.
 * Links go through {@link safeHref}.
 */

import { SESHAT_API, authHeaders } from './agui-client';

export type FactVerdict = 'confirmed' | 'wrong' | 'unclear' | 'values_differ' | 'no_source';
export type FactDecision = 'open' | 'corrected' | 'kept' | 'unimportant';
export type CheckState = 'running' | 'done' | 'failed';
export type Lookup = 'on' | 'ask' | 'off';

export const VERDICTS: readonly FactVerdict[] = ['confirmed', 'wrong', 'unclear', 'values_differ', 'no_source'];
export const DECISIONS: readonly FactDecision[] = ['open', 'corrected', 'kept', 'unimportant'];
export const LOOKUPS: readonly Lookup[] = ['on', 'ask', 'off'];

/** The longest text that "Check this" sends. */
export const MAX_SELECTION = 300;

export interface FactSource {
  title: string;
  url: string;
  site: string;
}

export interface FactItem {
  id: string;
  statement: string;
  /** The exact words in the stored answer. */
  quote: string;
  /** Start and end of the quote in the stored text. Null when the quote was not found exactly once. */
  start: number | null;
  end: number | null;
  verdict: FactVerdict;
  /** The value or the deciding sentence that the sources give. */
  found: string | null;
  sources: FactSource[];
  decision: FactDecision;
  decided_at: string | null;
  /** The text of the correction, when the decision is `corrected`. Falls back to `found`. */
  correction: string | null;
  /** True for the main statement (the one that answers the question). */
  main: boolean;
}

export interface FactCheck {
  id: string;
  /** The trace id of the assistant turn that was checked. */
  message_id: string;
  state: CheckState;
  created_at: string | null;
  items: FactItem[];
}

export interface SessionFacts {
  checks: FactCheck[];
  /** The text that the server gives when the daily limit paused the checks. */
  paused: string | null;
}

export interface OpenFactItem extends FactItem {
  session_id: string;
  session_title: string | null;
  message_id: string;
}

export interface OpenFacts {
  items: OpenFactItem[];
  /** Open items for each conversation. */
  sessions: Record<string, number>;
  /** The sum of all open items. */
  total: number;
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
  };
}

function parseCheck(raw: unknown): FactCheck | null {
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
  return { id, message_id: messageId, state, created_at: typeof raw.created_at === 'string' ? raw.created_at : null, items };
}

export function parseSessionFacts(raw: unknown): SessionFacts {
  const checks: FactCheck[] = [];
  let paused: string | null = null;
  if (isRecord(raw)) {
    if (Array.isArray(raw.checks)) {
      for (const c of raw.checks) {
        const check = parseCheck(c);
        if (check !== null) checks.push(check);
      }
    }
    if (typeof raw.paused === 'string' && raw.paused !== '') paused = raw.paused;
    else if (raw.paused === true) paused = 'The checks are paused for today.';
  }
  return { checks, paused };
}

export function parseOpenFacts(raw: unknown): OpenFacts {
  const items: OpenFactItem[] = [];
  const sessions: Record<string, number> = {};
  if (isRecord(raw)) {
    if (Array.isArray(raw.items)) {
      for (const r of raw.items) {
        const item = parseItem(r);
        if (item === null || !isRecord(r)) continue;
        const sessionId = str(r.session_id);
        if (sessionId === '') continue;
        items.push({
          ...item,
          session_id: sessionId,
          session_title: typeof r.session_title === 'string' ? r.session_title : null,
          message_id: str(r.message_id),
        });
      }
    }
    if (Array.isArray(raw.sessions)) {
      for (const s of raw.sessions) {
        if (!isRecord(s)) continue;
        const sessionId = str(s.session_id);
        const n = typeof s.open === 'number' ? s.open : typeof s.count === 'number' ? s.count : 0;
        if (sessionId !== '' && n > 0) sessions[sessionId] = n;
      }
    }
  }
  const total = Object.values(sessions).reduce((a, b) => a + b, 0);
  return { items, sessions, total };
}

// ---------------------------------------------------------------------------
// API client
// ---------------------------------------------------------------------------

/** Raised on a non-2xx answer. `status` 404 means: the server switch is off. */
export class FactsApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'FactsApiError';
    this.status = status;
  }
}

async function failure(resp: Response): Promise<FactsApiError> {
  let message = `The server answered ${resp.status}.`;
  try {
    const body = (await resp.json()) as { detail?: unknown };
    const d = body.detail;
    if (typeof d === 'string') message = d;
    else if (isRecord(d) && typeof d.message === 'string') message = d.message;
  } catch {
    // not JSON: keep the generic text
  }
  return new FactsApiError(resp.status, message);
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

/** The checks of one conversation. Rejects with status 404 when the switch is off. */
export async function getSessionFacts(sessionId: string): Promise<SessionFacts> {
  return parseSessionFacts(await request(`?session_id=${encodeURIComponent(sessionId)}`));
}

/** The open items of all conversations of the user. Rejects with status 404 when the switch is off. */
export async function getOpenFacts(): Promise<OpenFacts> {
  return parseOpenFacts(await request('/open'));
}

/** Writes the decision of one item. `open` is Undo. Answers the item as it is now. */
export async function decideItem(
  itemId: string,
  decision: FactDecision,
  correction?: string,
): Promise<FactItem> {
  const raw = await request(`/items/${encodeURIComponent(itemId)}/decision`, {
    method: 'POST',
    body: JSON.stringify(correction !== undefined ? { decision, correction } : { decision }),
  });
  const item = parseItem(isRecord(raw) && isRecord(raw.item) ? raw.item : raw);
  if (item === null) throw new FactsApiError(502, 'The server answer has an unknown shape.');
  return item;
}

/** "Check this": checks a text that the person selected in an answer. */
export async function checkSelection(sessionId: string, messageId: string, text: string): Promise<FactItem> {
  const raw = await request('/check', {
    method: 'POST',
    body: JSON.stringify({ session_id: sessionId, message_id: messageId, text }),
  });
  const item = parseItem(isRecord(raw) && isRecord(raw.item) ? raw.item : raw);
  if (item === null) throw new FactsApiError(502, 'The server answer has an unknown shape.');
  return item;
}

export async function getLookup(): Promise<Lookup> {
  const raw = await request('/settings');
  const v = isRecord(raw) ? LOOKUPS.find((l) => l === raw.lookup) : undefined;
  if (v === undefined) throw new FactsApiError(502, 'The server answer has an unknown shape.');
  return v;
}

export async function setLookup(lookup: Lookup): Promise<Lookup> {
  const raw = await request('/settings', { method: 'PUT', body: JSON.stringify({ lookup }) });
  const v = isRecord(raw) ? LOOKUPS.find((l) => l === raw.lookup) : undefined;
  return v ?? lookup;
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
  | { kind: 'none' }
  | { kind: 'running' }
  | { kind: 'open'; count: number }
  | { kind: 'confirmed' };

/**
 * The state of the header icon of a conversation.
 *
 * Red with the number of open items; else grey while a check runs; else green when the main statement of the
 * latest finished check is confirmed; else nothing. Red wins over grey: an open item needs the person now.
 */
export function iconState(checks: readonly FactCheck[]): IconState {
  const open = checks.reduce((n, c) => n + c.items.filter(needsReview).length, 0);
  if (open > 0) return { kind: 'open', count: open };
  if (checks.some((c) => c.state === 'running')) return { kind: 'running' };
  const done = checks.filter((c) => c.state === 'done' && c.items.length > 0);
  const latest = done[done.length - 1];
  if (latest === undefined) return { kind: 'none' };
  return mainItem(latest).verdict === 'confirmed' ? { kind: 'confirmed' } : { kind: 'none' };
}

/** The main statement: the flagged one, else the first. Call only with at least one item. */
export function mainItem(check: FactCheck): FactItem {
  return check.items.find((i) => i.main) ?? check.items[0];
}

/** The line under an answer, or null when there is nothing to say. */
export function summaryLine(check: FactCheck): string | null {
  if (check.state !== 'done' || check.items.length === 0) return null;
  const n = check.items.length;
  const noun = n === 1 ? 'fact' : 'facts';
  const open = check.items.filter(needsReview).length;
  if (open > 0) return `${n} ${noun} checked, ${open} to review`;
  if (check.items.every((i) => i.verdict === 'confirmed')) return `${n} ${noun} checked, all confirmed`;
  return `${n} ${noun} checked, none to review`;
}

/** The check of one assistant turn. */
export function checkForMessage(checks: readonly FactCheck[], traceId: string | undefined): FactCheck | undefined {
  if (traceId === undefined || traceId === '') return undefined;
  return checks.find((c) => c.message_id === traceId);
}
