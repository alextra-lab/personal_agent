# Reading conversations with no connection (FRE-2025)

The app keeps the text of the last 50 conversations on the device. A person can read them with no
connection. The app also never shows a failed load as an empty conversation.

## What it does

- **Open a conversation.** The copy shows at once. Then the app reads the server and puts the answer under
  the copy. The page does not jump, nothing doubles, and a running answer is not touched.
- **The load fails and a copy exists.** The page shows the copy with one quiet line: "Offline. Saved today
  at 14:05." The composer cannot send, and the text that the person typed stays in it. When the
  connection is back (the `online` event, a return to the front, or a retry every 10 seconds, and then a
  request that works), the page updates and the line goes.
- **The load fails and no copy exists.** The page says so, with a "Try again" button. It is never the page of
  a new conversation. This holds on every device, also with the copy switched off.
- **The list of conversations** follows the same rule. A conversation that has no copy is greyed out while
  the list cannot be read.
- **What is not "offline".** A request that does not return is offline. A 401, a 403 that is a page, a
  redirect, and a 200 that is a page are a login that ran out: the copy stays on the device, hidden, and
  the page asks for the sign-in. A 404 deletes the copy. A 403 with a JSON body deletes it too. A 429 or a
  5xx is a server that does not answer well: the page keeps the copy and says so. `navigator.onLine` decides
  nothing.

## Where it is on

On by default on iOS devices (iPhone, iPad, iPod, in the installed app and in Safari). An iPad that
reports itself as a Mac is told by its touch points (`MacIntel` with more than one). Off by default
elsewhere. Settings has a switch for this device ("Saved conversations on this device"). Switching it
off deletes the copy. A button deletes the copy and shows the number of conversations and the size.

## What is stored

IndexedDB, database `seshat-copy`, in `src/lib/conversation-copy.ts`. That file is the only place that
knows the format.

| Store | Key | Holds |
|-------|-----|-------|
| `conversations` | session id | the messages as the server sent them (role, content, time, `trace_id`, rating, the folded call history, the notes, the mark of a message that the running turn read), title, value (private or group), turn count, outline, time of the copy, time of the last opening, id of the user, size |
| `meta` | `owner` | the id of the user that the copy belongs to |
| `meta` | `list` | the list of conversations as last seen, with the id of the user |

- Text only. No picture, no built page, no fact check, no upload, and none of the other fields of a message.
- The last 50 by the time of the last opening. The 51st removes the oldest.
- A record has a format number (`COPY_FORMAT`). A record that does not fit (an older app, a damaged value)
  is dropped when it is read. A change that older code cannot read raises the number.
- The switch is a flag in `localStorage` (`seshat.offlineCopy.v1`). No text is in `localStorage` and none is in
  a log line.
- Where IndexedDB is missing or fails (iOS in private browsing), the store answers as an empty one. The app
  works as before, with no error on the page.

## Whose copy it is

`GET /api/v1/me` answers with `{"user_id": "<uuid>"}`: the `user_id` of the `users` table. It never returns the
email or the name. The route needs a verified identity, like the session routes.

The app asks once for each page load, before it shows anything of the copy:

| Answer | What happens |
|--------|--------------|
| the stored owner | the copy shows |
| another id | every copy is deleted first. Nothing of the old copy shows |
| no answer because the connection is missing | the stored owner stands. Signing in needs the connection, so no other user can have come in |
| an answer with an error (a 5xx, a 429, a missing route) | somebody is signed in and the page does not know who. The copy stays on the device and stays hidden for this load. Nothing is written. The page reads the server as it would with no copy |
| no answer in 3 seconds | the stored owner stands for now, but the request is not dropped. A late answer with another id deletes everything, clears the page and opens it again for the new user |
| a login that ran out | the copy stays on the device and stays hidden. The page asks for the sign-in |

The app has no sign-out button, so "a sign-out is seen" means that the next sign-in is another user.
A conversation that the server no longer has (404), or that the user may not read (403), leaves the device at
the next read of it. The app does not delete a copy because it is missing from the 20 most recent
conversations: it may only be older.

## The last answer of a live turn

The copy must hold what the person just read. Two events write it, and no token does:

- **A question was sent.** The page stores its messages at once (the new question included), so a drop
  during the answer loses nothing.
- **A turn ended** (DONE, or the person stopped it). The page reads the server once more through the
  refresh function, in a mode that stores the answer in the copy and leaves the page as it is (no change of
  the page, the scroll place or the scroll mode). When that read fails, or the server does not hold the last
  answer yet, the page stores what it shows: role, text, time and trace id of each message.

## Refresh: pull down, return to the front, menu

All ways use the same refresh as after an opening: messages, title and outline come from the server, and the
page keeps its place. A running answer is never touched, and the page never reloads.

- **Pull down.** Only when the conversation (or the list) stands at its very top when the finger goes down,
  and the finger moves down more than sideways. A small sign follows the finger. Past 70 px, letting go
  refreshes. A shorter pull does nothing. A scroll that arrives at the top with speed never refreshes (the
  hook ignores a pull within 200 ms of a scroll). The pull does not start on the outline card, in a dialog,
  or on the composer (`data-no-pull` marks other places). While a refresh runs, a second pull does nothing.
  The listener is native and not passive. It calls `preventDefault` only for a pull that really started at
  the top and goes down.
- **At the end**, one line for 2 seconds: "Up to date", or "N new messages" with a tap to the end, or the
  offline line.
- **Return to the front.** The app refreshes when it comes back to the front after more than 1 minute.
- **Menu.** The drawer has "Refresh this conversation", for keyboard and mouse.
- **Reduced motion.** No moving sign, only the line.

## The service worker

The service worker still never touches the API (`/api/*`, `/chat*`) and holds no text. A cache of API
answers in the service worker was rejected: it cannot tie a copy to a user, cannot count conversations, and
would mix login pages with data.

The worker keeps the page of a conversation (`/c/<id>`: the shell, with the id and no text), so that a
conversation that the person opened by a tap in the list opens again with no connection. The page asks for
it when it saves a copy (`seshat-warm`), and asks to drop all of them when the copy is deleted
(`seshat-forget`). The files of the app (scripts, styles) are kept by the worker as the app is used, so a first start with no network works only after the app ran once with the worker in control (the second load). Raise `CACHE_NAME` in `seshat-pwa/public/sw.js` with each change of the shell.

## Privacy

- The copy belongs to one user. A conversation of the type Private is kept too (owner decision).
- The app does not encrypt the content. On iOS the protection of the device covers it. A copy is as safe as
  the unlocked device.
- **Known limit.** iOS can delete website data when space is short. The copy is for reading and is not a backup.

## Tests

`seshat-pwa/src/__tests__/` : `conversation-copy`, `copy-policy`, `copy-session`, `history-merge`,
`agui-client.load-errors`, `StreamingChat.offline`, `SessionList.offline`, `OfflineCopySetting`,
`sw-cache-name`, `usePullToRefresh`. Browser: `seshat-pwa/e2e/offline-copy.spec.ts`, `seshat-pwa/e2e/pull-to-refresh.spec.ts`. Server: `tests/personal_agent/gateway/test_fre2025_me.py`.
