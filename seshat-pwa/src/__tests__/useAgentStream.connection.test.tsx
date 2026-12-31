/**
 * FRE-2034 repair 0 — the hook closes its connection when the page unmounts, and a page that shows
 * a running turn recovers when the server has none.
 *
 * A visit to another view and back mounts a second page. The first one used to keep its socket
 * and its `visibilitychange` listener. Both pages share the watermark in localStorage, so on the
 * return to the front the first page took the answer and the DONE, and the visible page waited
 * for ever. These tests run the real `connectWebSocket` against a fake server that keeps the
 * events of the session, replays them above the `last_seq` of each CONNECT, and evicts the older
 * connection with the code 4001, as the gateway does.
 */

import { StrictMode, useEffect, type ReactNode } from 'react';
import { renderHook, act } from '@testing-library/react';
import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest';

vi.mock('@/lib/agui-client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/agui-client')>();
  return {
    ...actual,
    sendChatMessage: vi.fn().mockResolvedValue(true),
    getSessionMessages: vi.fn().mockResolvedValue([]),
  };
});

vi.mock('@/lib/submitTurnRating', () => ({
  submitTurnRating: vi.fn().mockResolvedValue(true),
}));

import { useAgentStream } from '@/hooks/useAgentStream';
import { getSessionMessages, sendChatMessage } from '@/lib/agui-client';

const SESSION = 'session-unmount-1';
const SEQ_KEY = `seshat_last_seq_${SESSION}`;

interface Frame {
  type: string;
  seq: number | null;
  [key: string]: unknown;
}

/** The server side of one session: the stored events and the one live connection. */
class FakeServer {
  events: Frame[] = [];
  latestSeq = 500;
  active: FakeWebSocket | null = null;
  sockets: FakeWebSocket[] = [];
  /** What the server answers when the client asks whether a turn runs. */
  turnRunning = false;
  /** An old server never sends TURN_STATE. */
  sendsTurnState = true;
  /** While true, the answers about the turn state are held back, as a slow network holds them. */
  hold = false;
  held: { ws: FakeWebSocket; frame: Frame }[] = [];

  /** Send an answer about the turn state now, or hold it back. */
  reply(ws: FakeWebSocket, frame: Frame): void {
    if (this.hold) this.held.push({ ws, frame });
    else ws.deliver(frame);
  }

  /** Deliver what was held back. */
  releaseHeld(): void {
    const held = this.held;
    this.held = [];
    this.hold = false;
    for (const { ws, frame } of held) ws.deliver(frame);
  }

  /** Store an event and send it to the live connection. */
  emit(frame: Omit<Frame, 'seq'> & { seq?: number | null }): void {
    const seq = frame.seq === undefined ? ++this.latestSeq : frame.seq;
    const stored = { ...frame, seq } as Frame;
    if (seq !== null) {
      this.latestSeq = Math.max(this.latestSeq, seq);
      this.events.push(stored);
    }
    this.active?.deliver(stored);
  }

  /** The phone goes to the background: the connection drops without a close frame of the app. */
  drop(): void {
    const ws = this.active;
    if (ws === null) return;
    this.active = null;
    ws.readyState = FakeWebSocket.CLOSED;
    ws.onclose?.({ code: 1006 } as CloseEvent);
  }

  onConnect(ws: FakeWebSocket, payload: { last_seq: number; attach?: boolean }): void {
    const old = this.active;
    if (old !== null && old !== ws) {
      old.readyState = FakeWebSocket.CLOSED;
      old.onclose?.({ code: 4001 } as CloseEvent);
    }
    this.active = ws;
    if (payload.attach === true) {
      ws.deliver({
        type: 'REPLAY_COMPLETE',
        seq: null,
        last_seq: this.latestSeq,
        turn_in_flight: this.turnRunning,
      });
      return;
    }
    if (payload.last_seq > 0) {
      for (const evt of this.events) {
        if ((evt.seq as number) > payload.last_seq) ws.deliver(evt);
      }
      this.reply(ws, {
        type: 'REPLAY_COMPLETE',
        seq: null,
        // An old server sends no `turn_running`.
        ...(this.sendsTurnState ? { turn_running: this.turnRunning } : {}),
      });
    }
  }

  onMessage(ws: FakeWebSocket, msg: Record<string, unknown>): void {
    if (msg.type === 'USER_CANCEL' && !this.turnRunning && this.sendsTurnState) {
      this.reply(ws, { type: 'TURN_STATE', seq: null, turn_running: false });
    }
  }
}

let server = new FakeServer();

class FakeWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;

  readyState = FakeWebSocket.CONNECTING;
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  sent: Record<string, unknown>[] = [];

  constructor(_url: string) {
    server.sockets.push(this);
    queueMicrotask(() => {
      if (this.readyState !== FakeWebSocket.CONNECTING) return;
      this.readyState = FakeWebSocket.OPEN;
      this.onopen?.(new Event('open'));
    });
  }

  send(raw: string): void {
    const msg = JSON.parse(raw) as Record<string, unknown>;
    this.sent.push(msg);
    if (msg.type === 'CONNECT') {
      server.onConnect(this, msg as unknown as { last_seq: number; attach?: boolean });
    } else {
      server.onMessage(this, msg);
    }
  }

  close(): void {
    this.readyState = FakeWebSocket.CLOSED;
    if (server.active === this) server.active = null;
  }

  deliver(frame: Frame): void {
    if (this.readyState !== FakeWebSocket.OPEN) return;
    this.onmessage?.(new MessageEvent('message', { data: JSON.stringify(frame) }));
  }
}

let visibility: DocumentVisibilityState = 'visible';

async function tick(): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function returnToFront(): Promise<void> {
  visibility = 'hidden';
  document.dispatchEvent(new Event('visibilitychange'));
  visibility = 'visible';
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

beforeEach(() => {
  server = new FakeServer();
  localStorage.clear();
  visibility = 'visible';
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility });
  vi.stubGlobal('WebSocket', FakeWebSocket);
  // The server accepts the POST: from then on it runs a turn on the session.
  vi.mocked(sendChatMessage).mockReset();
  vi.mocked(sendChatMessage).mockImplementation(async () => {
    server.turnRunning = true;
    return true;
  });
  vi.mocked(getSessionMessages).mockReset();
  vi.mocked(getSessionMessages).mockResolvedValue([]);
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

/** Mount the hook for a page and attach, as the conversation load does after its history read. */
async function mountPage() {
  const hook = renderHook(() => useAgentStream(SESSION));
  await act(async () => {
    hook.result.current.attach(SESSION);
  });
  await tick();
  return hook;
}

describe('FRE-2034 — unmount closes the connection (criterion 8)', () => {
  it('closes the socket and removes the listeners on unmount', async () => {
    const add = vi.spyOn(document, 'addEventListener');
    const remove = vi.spyOn(document, 'removeEventListener');
    const hook = await mountPage();
    const socket = server.sockets[server.sockets.length - 1];
    expect(socket.readyState).toBe(FakeWebSocket.OPEN);

    hook.unmount();

    expect(socket.readyState).toBe(FakeWebSocket.CLOSED);
    const added = add.mock.calls.filter(([type]) => type === 'visibilitychange').map(([, fn]) => fn);
    const removed = remove.mock.calls.filter(([type]) => type === 'visibilitychange').map(([, fn]) => fn);
    // Every listener that the page added is removed again.
    for (const fn of added) expect(removed).toContain(fn);
    add.mockRestore();
    remove.mockRestore();
  });

  it('after an unmount and a new mount, a return to the front makes one connection', async () => {
    const pageA = await mountPage();
    pageA.unmount();
    const pageB = await mountPage();
    // The phone goes to the background and the connection drops.
    act(() => server.drop());
    const before = server.sockets.length;

    await returnToFront();

    expect(server.sockets.length - before).toBe(1);
    pageB.unmount();
  });

  it('a page in StrictMode still holds its connection after the double effect run', async () => {
    const wrapper = ({ children }: { children: ReactNode }) => <StrictMode>{children}</StrictMode>;
    const hook = renderHook(
      () => {
        const stream = useAgentStream(SESSION);
        const { attach } = stream;
        useEffect(() => {
          attach(SESSION);
        }, [attach]);
        return stream;
      },
      { wrapper },
    );
    await tick();

    const open = server.sockets.filter((s) => s.readyState === FakeWebSocket.OPEN);
    expect(open).toHaveLength(1);
    expect(server.active).toBe(open[0]);
    hook.unmount();
    expect(server.sockets.every((s) => s.readyState === FakeWebSocket.CLOSED)).toBe(true);
  });
});

describe('FRE-2034 — the answer reaches the visible page (criterion 9)', () => {
  it('mount, unmount, mount, send, drop, return: the full answer shows and the turn ends', async () => {
    const pageA = await mountPage();
    pageA.unmount(); // the owner opens the Facts view
    const pageB = await mountPage(); // and returns

    await act(async () => {
      await pageB.result.current.sendMessage('a question', SESSION, 'local');
    });
    await tick();
    expect(pageB.result.current.isStreaming).toBe(true);

    act(() => {
      server.emit({ type: 'TEXT_DELTA', data: { text: 'The first part. ' } });
    });
    act(() => server.drop()); // the phone goes to the background
    // The server completes the turn while the page is away.
    server.emit({ type: 'TEXT_DELTA', data: { text: 'The last part.' } });
    server.emit({ type: 'DONE' });
    server.turnRunning = false;

    await returnToFront();

    const assistant = pageB.result.current.messages.filter((m) => m.role === 'assistant');
    expect(assistant[assistant.length - 1]?.content).toBe('The first part. The last part.');
    expect(pageB.result.current.isStreaming).toBe(false);
    expect(localStorage.getItem(SEQ_KEY)).not.toBeNull();
    pageB.unmount();
  });
});

const STORED = [
  { role: 'user', content: 'a question', timestamp: '2026-12-31T08:00:00Z' },
  { role: 'assistant', content: 'The stored answer.', timestamp: '2026-12-31T08:00:05Z', trace_id: 't1' },
];

/** A page that sent a question, whose POST the server accepted, and that shows the turn running. */
async function pageWithAcceptedTurn() {
  const page = await mountPage();
  await act(async () => {
    await page.result.current.sendMessage('a question', SESSION, 'local');
  });
  await tick();
  expect(page.result.current.isStreaming).toBe(true);
  server.turnRunning = true;
  act(() => {
    server.emit({ type: 'TEXT_DELTA', data: { text: 'The first part. ' } });
  });
  return page;
}

describe('FRE-2034 — a page that shows a running turn recovers (criteria 10 and 11)', () => {
  it('a watermark that another tab moved past the answer: the answer shows after the reconnect', async () => {
    const page = await pageWithAcceptedTurn();
    act(() => server.drop());
    server.emit({ type: 'TEXT_DELTA', data: { text: 'The last part.' } });
    server.emit({ type: 'DONE' });
    server.turnRunning = false;
    // The other tab read the answer and moved the shared watermark past it.
    localStorage.setItem(SEQ_KEY, String(server.latestSeq));
    vi.mocked(getSessionMessages).mockResolvedValue(STORED);

    await returnToFront();
    await tick();

    expect(page.result.current.isStreaming).toBe(false);
    const assistant = page.result.current.messages.filter((m) => m.role === 'assistant');
    expect(assistant[assistant.length - 1]?.content).toBe('The stored answer.');
    page.unmount();
  });

  it('a Stop when no turn runs on the server ends the streaming state and shows the stored answer', async () => {
    const page = await pageWithAcceptedTurn();
    // The turn ended on the server and the page never saw its end.
    server.turnRunning = false;
    vi.mocked(getSessionMessages).mockResolvedValue(STORED);

    act(() => page.result.current.sendUserCancel());
    await tick();

    expect(page.result.current.isStreaming).toBe(false);
    const assistant = page.result.current.messages.filter((m) => m.role === 'assistant');
    expect(assistant[assistant.length - 1]?.content).toBe('The stored answer.');
    page.unmount();
  });

  it('an old server sends no TURN_STATE: the page behaves as before and breaks nothing', async () => {
    server.sendsTurnState = false;
    const page = await pageWithAcceptedTurn();
    server.turnRunning = false;
    act(() => page.result.current.sendUserCancel());
    await tick();
    expect(page.result.current.isStreaming).toBe(true);
    page.unmount();
  });

  it('a TURN_STATE between the send and the acceptance of the request changes nothing', async () => {
    const page = await mountPage();
    let accept: (v: boolean) => void = () => undefined;
    vi.mocked(sendChatMessage).mockImplementationOnce(
      () => new Promise<boolean>((resolve) => { accept = resolve; }),
    );
    await act(async () => {
      void page.result.current.sendMessage('a question', SESSION, 'local');
    });
    await tick();
    // The connection of the send opened and the server has no turn yet.
    expect(server.active).not.toBeNull();
    act(() => server.active!.deliver({ type: 'TURN_STATE', seq: null, turn_running: false }));
    vi.mocked(getSessionMessages).mockClear();

    expect(page.result.current.isStreaming).toBe(true);
    expect(page.result.current.messages.map((m) => m.role)).toEqual(['user']);
    expect(getSessionMessages).not.toHaveBeenCalled();
    await act(async () => accept(true));
    page.unmount();
  });

  it('a DONE after the recovery does not duplicate or change the stored answer', async () => {
    const page = await pageWithAcceptedTurn();
    server.turnRunning = false;
    vi.mocked(getSessionMessages).mockResolvedValue(STORED);
    act(() => page.result.current.sendUserCancel());
    await tick();

    act(() => server.active!.deliver({ type: 'DONE', seq: null }));

    const roles = page.result.current.messages.map((m) => m.role);
    expect(roles).toEqual(['user', 'assistant']);
    expect(page.result.current.messages[1]?.content).toBe('The stored answer.');
    page.unmount();
  });
});

describe('FRE-2034 — Stop before the POST leaves (criteria 2 and 3)', () => {
  /** A send whose place collection waits on `gate`, as `sendChatMessage` does. */
  function gatedSend() {
    const posts: { clientMsgId?: string }[] = [];
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    vi.mocked(sendChatMessage).mockImplementationOnce(async (opts) => {
      await gate;
      if (opts.shouldSend !== undefined && !opts.shouldSend()) return false;
      posts.push({ clientMsgId: opts.clientMsgId });
      return true;
    });
    return { posts, release, idOf: () => vi.mocked(sendChatMessage).mock.calls.at(-1)?.[0].clientMsgId };
  }

  it('a Stop during the place step sends no POST, shows the stop and keeps the message', async () => {
    const page = await mountPage();
    const send = gatedSend();
    await act(async () => {
      void page.result.current.sendMessage('a question', SESSION, 'local');
    });
    await tick();
    expect(page.result.current.isStreaming).toBe(true);

    act(() => page.result.current.sendUserCancel());
    await act(async () => {
      send.release();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(send.posts).toEqual([]);
    expect(page.result.current.isStreaming).toBe(false);
    expect(page.result.current.cancelled).toBe(true);
    expect(page.result.current.messages.map((m) => m.role)).toEqual(['user']);
    // The Stop carried the id of the turn, so that the server can drop a request that is late.
    const cancel = server.sockets
      .flatMap((s) => s.sent)
      .find((m) => m.type === 'USER_CANCEL');
    expect(cancel).toEqual({ type: 'USER_CANCEL', client_msg_id: send.idOf() });
    page.unmount();
  });

  it('a Stop after the POST left does not end the page by itself: the server answers with CANCELLED', async () => {
    const page = await mountPage();
    let leave: () => void = () => undefined;
    vi.mocked(sendChatMessage).mockImplementationOnce(async (opts) => {
      opts.shouldSend?.(); // the POST leaves here
      await new Promise<void>((resolve) => { leave = resolve; });
      return true;
    });
    await act(async () => {
      void page.result.current.sendMessage('a question', SESSION, 'local');
    });
    await tick();

    act(() => page.result.current.sendUserCancel());

    expect(page.result.current.isStreaming).toBe(true);
    act(() => server.emit({ type: 'CANCELLED', data: {}, session_id: SESSION }));
    expect(page.result.current.isStreaming).toBe(false);
    await act(async () => leave());
    page.unmount();
  });

  it('a Stop that finds the socket closed goes out again when the socket returns', async () => {
    const page = await mountPage();
    const send = gatedSend();
    await act(async () => {
      void page.result.current.sendMessage('a question', SESSION, 'local');
    });
    await tick();
    act(() => server.drop());

    act(() => page.result.current.sendUserCancel());
    expect(server.sockets.flatMap((s) => s.sent).some((m) => m.type === 'USER_CANCEL')).toBe(false);

    await returnToFront();

    expect(server.sockets.flatMap((s) => s.sent).filter((m) => m.type === 'USER_CANCEL')).toHaveLength(1);
    await act(async () => send.release());
    page.unmount();
  });
});

describe('FRE-2034 review — the facts of a send belong to that send', () => {
  const OTHER = 'session-unmount-2';

  /** A send whose place step waits on `gate`. It records the messages that were posted. */
  function gatedSend(posts: string[], gate: Promise<void>, accept?: Promise<void>) {
    vi.mocked(sendChatMessage).mockImplementationOnce(async (opts) => {
      await gate;
      if (opts.shouldSend !== undefined && !opts.shouldSend()) return false;
      posts.push(opts.message);
      if (accept !== undefined) await accept;
      server.turnRunning = true;
      return true;
    });
  }

  const cancels = () => server.sockets.flatMap((s) => s.sent).filter((m) => m.type === 'USER_CANCEL');

  it('1a: a second send does not reset the Stop of the first: the first is not posted', async () => {
    const page = await mountPage();
    const posts: string[] = [];
    let releaseFirst: () => void = () => undefined;
    gatedSend(posts, new Promise<void>((resolve) => { releaseFirst = resolve; }));
    gatedSend(posts, Promise.resolve());

    await act(async () => {
      void page.result.current.sendMessage('first', SESSION, 'local');
    });
    await tick();
    act(() => page.result.current.sendUserCancel()); // Stop in the place step of the first
    await act(async () => {
      void page.result.current.sendMessage('second', SESSION, 'local');
    });
    await tick();
    await act(async () => {
      releaseFirst(); // the place of the first arrives
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(posts).toEqual(['second']);
    page.unmount();
  });

  it('1b: a Stop that found the socket closed does not go to another session', async () => {
    const page = renderHook(({ sid }) => useAgentStream(sid), { initialProps: { sid: SESSION } });
    await act(async () => {
      page.result.current.attach(SESSION);
    });
    await tick();
    const posts: string[] = [];
    let release: () => void = () => undefined;
    gatedSend(posts, new Promise<void>((resolve) => { release = resolve; }));
    await act(async () => {
      void page.result.current.sendMessage('first', SESSION, 'local');
    });
    await tick();
    act(() => server.drop());
    act(() => page.result.current.sendUserCancel()); // the socket is closed: the Stop waits
    expect(cancels()).toHaveLength(0);

    page.rerender({ sid: OTHER }); // the owner switches the conversation
    await act(async () => {
      page.result.current.attach(OTHER);
    });
    await tick();

    expect(cancels()).toHaveLength(0);
    await act(async () => release());
    page.unmount();
  });

  it('1c: a Stop in another session does not take the message of a send that waits', async () => {
    const page = renderHook(({ sid }) => useAgentStream(sid), { initialProps: { sid: SESSION } });
    await act(async () => {
      page.result.current.attach(SESSION);
    });
    await tick();
    const posts: string[] = [];
    let release: () => void = () => undefined;
    gatedSend(posts, new Promise<void>((resolve) => { release = resolve; }));
    await act(async () => {
      void page.result.current.sendMessage('first', SESSION, 'local');
    });
    await tick();

    // The owner opens a conversation with a turn that runs, and presses Stop there.
    server.turnRunning = true;
    page.rerender({ sid: OTHER });
    await act(async () => {
      page.result.current.attach(OTHER);
    });
    await tick();
    expect(page.result.current.isStreaming).toBe(true);
    act(() => page.result.current.sendUserCancel());
    // A turn that an attach found has no send of this page: the Stop carries no id.
    expect(cancels()).toEqual([{ type: 'USER_CANCEL' }]);

    await act(async () => {
      release();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(posts).toEqual(['first']);
    page.unmount();
  });
});

describe('FRE-2034 review — a signal that the server computed before it accepted the POST', () => {
  it('REPLAY_COMPLETE with turn_running false, sent before the acceptance, changes nothing; a later reconnect recovers', async () => {
    const page = await mountPage();
    let accept: () => void = () => undefined;
    vi.mocked(sendChatMessage).mockImplementationOnce(async () => {
      await new Promise<void>((resolve) => { accept = resolve; });
      server.turnRunning = true; // the server accepted the POST
      return true;
    });
    await act(async () => {
      void page.result.current.sendMessage('a question', SESSION, 'local');
    });
    await tick();

    // The socket drops and returns while the POST is on its way. The server has no turn yet.
    server.hold = true;
    act(() => server.drop());
    await returnToFront();
    expect(server.held).toHaveLength(1);

    await act(async () => {
      accept(); // the POST answer arrives first
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    act(() => server.releaseHeld()); // the older frame arrives after it

    expect(page.result.current.isStreaming).toBe(true);
    expect(page.result.current.messages.map((m) => m.role)).toEqual(['user']);

    // The turn ends on the server and the page misses it. The next reconnect recovers.
    act(() => server.drop());
    server.turnRunning = false;
    vi.mocked(getSessionMessages).mockResolvedValue(STORED);
    await returnToFront();
    await tick();

    expect(page.result.current.isStreaming).toBe(false);
    const assistant = page.result.current.messages.filter((m) => m.role === 'assistant');
    expect(assistant[assistant.length - 1]?.content).toBe('The stored answer.');
    page.unmount();
  });

  it('TURN_STATE for a Stop that left before the acceptance changes nothing; a later Stop recovers', async () => {
    const page = await mountPage();
    let accept: () => void = () => undefined;
    vi.mocked(sendChatMessage).mockImplementationOnce(async (opts) => {
      opts.shouldSend?.(); // the POST leaves
      await new Promise<void>((resolve) => { accept = resolve; });
      server.turnRunning = true;
      return true;
    });
    await act(async () => {
      void page.result.current.sendMessage('a question', SESSION, 'local');
    });
    await tick();

    server.hold = true;
    act(() => page.result.current.sendUserCancel()); // the server has no turn yet: TURN_STATE false
    expect(server.held).toHaveLength(1);
    await act(async () => {
      accept();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    act(() => server.releaseHeld());

    expect(page.result.current.isStreaming).toBe(true);

    // A second Stop, after the acceptance, with no turn on the server: the page recovers.
    server.turnRunning = false;
    vi.mocked(getSessionMessages).mockResolvedValue(STORED);
    act(() => page.result.current.sendUserCancel());
    await tick();

    expect(page.result.current.isStreaming).toBe(false);
    page.unmount();
  });
});
