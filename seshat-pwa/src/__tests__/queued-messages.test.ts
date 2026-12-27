/**
 * FRE-1997 (stage 1): the parsers and the REST calls of the queue of messages that wait for a turn.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const place = vi.hoisted(() => ({
  collectSendPlace: vi.fn().mockResolvedValue({ clientTimezone: 'Europe/Paris' }),
}));
vi.mock('@/lib/agui-client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/agui-client')>()),
  ...place,
}));

import {
  QueueApiError,
  deleteQueued,
  editQueued,
  enqueueMessage,
  fetchQueue,
  itemsNotInConversation,
  midTurnFields,
  parseQueueListEvent,
  parseQueueRead,
  parseQueueTurnStarted,
  parseQueuedItem,
  sendQueuedDrafts,
  setQueuedMode,
} from '@/lib/queued-messages';

const ITEM = {
  id: 'm1',
  client_msg_id: 'client-0001',
  text: 'a thought',
  attachments: [{ artifact_id: 'a1', content_type: 'text/plain', title: 'notes.txt' }],
  state: 'waiting',
  created_at: '2026-12-25T10:00:00+00:00',
};

describe('parsers', () => {
  it('reads an open message', () => {
    expect(parseQueuedItem(ITEM)).toEqual({
      id: 'm1',
      clientMsgId: 'client-0001',
      text: 'a thought',
      attachments: [{ artifact_id: 'a1', content_type: 'text/plain', title: 'notes.txt' }],
      state: 'waiting',
      mode: 'after_turn',
      createdAt: '2026-12-25T10:00:00+00:00',
    });
  });

  it('reads the mode, and a message that a turn took and no call has returned for', () => {
    expect(parseQueuedItem({ ...ITEM, mode: 'running_turn' })?.mode).toBe('running_turn');
    expect(parseQueuedItem({ ...ITEM, mode: 'bogus' })?.mode).toBe('after_turn');
    expect(parseQueuedItem({ ...ITEM, state: 'delivered', mode: 'running_turn' })?.state).toBe('delivered');
  });

  it('reads the read event, and refuses one with no ids or no text', () => {
    expect(parseQueueRead({ trace_id: 't', message_ids: ['m1', 'm2'], text: 'a\n\nb' })).toEqual({
      traceId: 't',
      ids: ['m1', 'm2'],
      text: 'a\n\nb',
      read: true,
    });
    expect(parseQueueRead({ trace_id: 't', message_ids: [], text: 'a' })).toBeNull();
    expect(parseQueueRead({ trace_id: 't', message_ids: ['m1'], text: '' })).toBeNull();
    expect(parseQueueRead('x')).toBeNull();
  });

  it('marks a stored message that the running turn read, with the ids that the event carries', () => {
    const stored = { role: 'user', content: 'a', mid_turn: true, metadata: { queued_message_ids: ['m1', 7] } };
    expect(midTurnFields(stored)).toEqual({ midTurn: 'read', queuedIds: ['m1'] });
    // The history route says when no call returned for the message.
    expect(midTurnFields({ ...stored, read: false })).toEqual({ midTurn: 'sent', queuedIds: ['m1'] });
    expect(midTurnFields({ ...stored, read: true }).midTurn).toBe('read');
    expect(midTurnFields({ role: 'user', content: 'a' })).toEqual({});
    expect(midTurnFields({ ...stored, role: 'assistant' })).toEqual({});
  });

  it('reads the read flag of the event: false when the turn ended before a call returned', () => {
    expect(parseQueueRead({ message_ids: ['m1'], text: 'a', read: false })?.read).toBe(false);
    expect(parseQueueRead({ message_ids: ['m1'], text: 'a' })?.read).toBe(true);
  });

  it('keeps a message out of the list when the conversation shows it already', () => {
    const items = [parseQueuedItem({ ...ITEM, id: 'm1' })!, parseQueuedItem({ ...ITEM, id: 'm2' })!];
    expect(itemsNotInConversation(items, [{ queuedIds: ['m1'] }, {}]).map((i) => i.id)).toEqual(['m2']);
  });

  it('refuses a shape that is not a message', () => {
    expect(parseQueuedItem({ id: 'x' })).toBeNull();
    expect(parseQueuedItem(null)).toBeNull();
  });

  it('drops a bad entry of the list and keeps the good ones', () => {
    const list = parseQueueListEvent({ items: [ITEM, { nonsense: true }, { ...ITEM, id: 'm2', state: 'draft' }] });
    expect(list?.map((i) => i.id)).toEqual(['m1', 'm2']);
  });

  it('gives null for a frame that is not a list, so a bad frame changes nothing', () => {
    expect(parseQueueListEvent({ items: 'x' })).toBeNull();
    expect(parseQueueListEvent(undefined)).toBeNull();
  });

  it('reads the start of a queued turn, and refuses one with no text', () => {
    expect(parseQueueTurnStarted({ trace_id: 't1', text: 'one\n\ntwo', items: [ITEM] })).toMatchObject({
      traceId: 't1',
      text: 'one\n\ntwo',
      items: [{ id: 'm1' }],
    });
    expect(parseQueueTurnStarted({ trace_id: 't1', text: '' })).toBeNull();
  });
});

describe('REST calls', () => {
  const fetchMock = vi.fn();
  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal('fetch', fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  const ok = (body: object) => ({ ok: true, status: 200, json: async () => body });
  const refused = (status: number, detail: string) => ({
    ok: false,
    status,
    statusText: 'Conflict',
    json: async () => ({ detail }),
  });

  it('posts a message with its key and reads the whole list back', async () => {
    fetchMock.mockResolvedValue(ok({ item: ITEM, items: [ITEM] }));
    const answer = await enqueueMessage('s/1', 'client-0001', 'a thought', [
      { artifact_id: 'a1', content_type: 'text/plain', title: 'notes.txt' },
    ]);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain('/api/sessions/s%2F1/queued-messages');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body)).toMatchObject({ client_msg_id: 'client-0001', text: 'a thought' });
    expect(answer.items).toHaveLength(1);
  });

  it('sends the time zone of the send, and the position only when the send has one', async () => {
    fetchMock.mockResolvedValue(ok({ item: ITEM, items: [ITEM] }));
    await enqueueMessage('s', 'client-0001', 'x', []);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toMatchObject({ client_timezone: 'Europe/Paris' });
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).not.toHaveProperty('client_position');
    const fix = '{"latitude":1,"longitude":2,"accuracy_m":5,"captured_at":"2026-12-25T10:00:00Z"}';
    place.collectSendPlace.mockResolvedValueOnce({ clientTimezone: 'Europe/Paris', clientPosition: fix });
    await enqueueMessage('s', 'client-0002', 'y', []);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toMatchObject({ client_position: fix });
  });

  it('turns a refusal into an error that carries the code of the server', async () => {
    fetchMock.mockResolvedValue(refused(409, 'no_turn_running'));
    await expect(enqueueMessage('s', 'client-0001', 'x', [])).rejects.toMatchObject({
      name: 'QueueApiError',
      status: 409,
      code: 'no_turn_running',
    });
    fetchMock.mockResolvedValue(refused(409, 'delivered'));
    await expect(editQueued('s', 'm1', 'y')).rejects.toBeInstanceOf(QueueApiError);
  });

  it('reads the list and the switch', async () => {
    fetchMock.mockResolvedValue(ok({ enabled: true, turn_open: true, items: [ITEM] }));
    expect(await fetchQueue('s')).toMatchObject({ enabled: true, midturnEnabled: false, items: [{ id: 'm1' }] });
    fetchMock.mockResolvedValue(ok({ enabled: true, midturn_enabled: true, turn_open: true, items: [] }));
    expect((await fetchQueue('s')).midturnEnabled).toBe(true);
    fetchMock.mockResolvedValue(ok({ enabled: false, turn_open: false, items: [] }));
    expect(await fetchQueue('s')).toEqual({ enabled: false, midturnEnabled: false, items: [] });
  });

  it('uses PATCH with the mode to switch a message', async () => {
    fetchMock.mockResolvedValue(ok({ items: [], started: false }));
    await setQueuedMode('s', 'm1', 'after_turn');
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(String(url)).toMatch(/queued-messages\/m1$/);
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(init.body as string)).toEqual({ mode: 'after_turn' });
  });

  it('sends the text and the mode in ONE patch', async () => {
    fetchMock.mockResolvedValue(ok({ items: [], started: false }));
    await editQueued('s', 'm1', 'new text', 'running_turn');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body as string)).toEqual({
      text: 'new text',
      mode: 'running_turn',
    });
  });

  it('uses PATCH to edit, DELETE to delete and POST /send to send the drafts', async () => {
    fetchMock.mockResolvedValue(ok({ items: [], started: true }));
    await editQueued('s', 'm1', 'new');
    await deleteQueued('s', 'm1');
    const sent = await sendQueuedDrafts('s');
    expect(fetchMock.mock.calls.map(([u, i]) => `${i.method} ${String(u).split('queued-messages')[1]}`)).toEqual([
      'PATCH /m1',
      'DELETE /m1',
      'POST /send',
    ]);
    expect(sent.started).toBe(true);
  });
});
