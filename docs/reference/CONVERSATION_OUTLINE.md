# The outline of a conversation (FRE-2015)

A person can ask Seshat for a numbered list of the topics of one conversation. It replaces the
living outline of FRE-2004. The list is simple on purpose.

## What it does

- One outline for each conversation. It exists only when the person asks for it. There is no page,
  no menu entry and no setting.
- The person works with words: build, add, change, move, mark as covered or open, remove, show,
  and "what have we covered?". Seshat may mark an item as covered when the talk clearly covered it,
  and it says so. It never adds a topic on its own.
- At most two levels (`1`, `1.1`) and 60 items. An item has at most 120 characters.
- The program renders the list (Markdown, with a check mark at covered items), not the model.
- The app shows it in a small tab at the right edge, below the header, only when the conversation has
  an outline. The tab answers a tap, never a swipe.
- A covered item links to the turn where its subject began (FRE-2024, below). A tap on it goes there.

## The link of an item (FRE-2024)

A covered item and a covered sub item can carry `turn`: the `trace_id` of the turn where the subject
**began**. The app uses it to go there. The link is not in the turn context of the model and not in
`render` or `lines`: the model never sees it, and the prompt does not grow.

- **Who sets it.** The program, at `op=mark` with `done` true. Never the model, and never a message
  number: a model counts badly, and a wrong jump is worse than none.
- **The rule.** The first turn after the latest earlier `build` or covering `mark` of this conversation.
  With no such point, the turn of the mark. A second mark in the same turn leads to the same place as
  the first. An item that is covered and linked keeps its link when it is marked again.
- **`start`.** The model may give, as the optional argument `start` of `mark`, the first words of the
  message of the person where the subject began. The program compares them (no case, one space) with
  the start of each question in THIS conversation. One match: that turn. No match or several: the rule.
  `start` is a private argument: no log line and no capture holds it. It counts for the whole call.
- **`done=false`** removes the link. `change` and `move` keep it. `add` makes an item with none. A mark
  does not set a link when the question of this turn is not stored.
- **Where it is kept.** In `sessions.outline`, with no new column. Without a cursor the value is the
  bare list, as before. With one it is `{"items": [...], "cursor": {"last", "since"}}`: the turn of the
  latest build or covering mark, and where the subject of that turn began. `from_stored` reads both.
  An old outline has no `turn` and no cursor, and works as before.
- **Only turns of this conversation.** The store reads the questions of the same row in the same
  statement, and drops every link that is not one of them (`confine`). The route does the same for the
  list that it sends.

### The tap

- A covered item with a link is a real button. A covered top item with no link of its own leads to its
  first covered sub item that has one. An open item stays plain text and does nothing, also when it has a
  covered sub item. Choice of FRE-2024: the ticket says both "a top item with no own link leads to its
  first covered sub item" and "an open item does nothing"; the app reads the first as the case of a
  covered top item.
- A tap closes the card. The question of that turn stands at the top of the list, with a short soft
  highlight (no animation when the person asks for less motion), and has the focus.
- The app looks the turn up in the messages that it holds (`questionOfTurn` in `lib/outline.ts`), never in
  the page. When the turn is not on the page (the page loads the last 200 messages), the card stays and
  says: "That part of the conversation is not loaded." A tap always has an effect.
- A jump sets the scroll mode of the list to "free". It leaves "follow" and the pinned question, also while
  an answer is written, and the page does not move back at the next token. The way back to the end is the
  button, as after a scroll by hand.
- `click` only. No touch or pointer handler and no gesture detection: a browser gives no click after a
  scroll. A scroll in the card never moves the conversation: `overscroll-contain` holds it at both ends of a
  list that scrolls, and a list that is too short to scroll gets `touch-action: none` (overscroll has nothing to hold there).
  A plain row has a click handler that does nothing, so that iOS does not pass its tap to the nearest
  element that can be tapped (the backdrop, or the next link).
- A row that can be tapped is 40 px high or more. The whole row is the target. Tab goes from the tab into
  the list, Enter jumps, Escape closes.

## Parts

| Part | Where |
|---|---|
| Rules and rendering (pure) | `src/personal_agent/conversation_outline.py` |
| Storage: one JSON value in `sessions.outline` (the list, and the cursor of the links) | `src/personal_agent/service/session_outline.py`, migration `0067_sessions_outline.sql` |
| The tool `outline` (skill-provided) | `src/personal_agent/tools/outline.py`, `skills/outline/SKILL.md` |
| The list for the app | `GET /api/sessions/{session_id}/outline` (`service/session_outline_router.py`), and the `outline` state event (`transport/agui/transport.py`) |
| The list for the model | `ExecutionContext.outline_block`, in the `<turn_context>` fence of the last user message, after the date block. A conversation without an outline sends the same bytes as before. |
| The tab, and the jump | `seshat-pwa/src/components/OutlineTab.tsx`, `hooks/useSessionOutline.ts`, `lib/outline.ts`, the `jumpToTurn` of `StreamingChat.tsx` |
| The check on the local model | `scripts/eval/fre2015_outline/` |

## Rules that hold

- The value goes with the conversation. A deleted conversation takes it. The retention sweep
  (`SessionRepository.prune_expired`) sets it to `NULL` with the messages.
- Every statement names the session and its user. A foreign or missing session reads as "not found".
- The tool masks `text` and `items` in logs and in the capture. No log line holds an item text.
- A worker never holds the tool (`config/governance/tools.yaml`).
- The text of an item is data. It reaches the model only as the labelled block of the turn context,
  and the person (or the model in this conversation) is its only writer.

## Deploy

Apply migration `0067_sessions_outline.sql` as the `agent` superuser (`AGENT_DATABASE_ADMIN_URL`)
BEFORE the gateway rebuild: the retention sweep names the column. The tables of migration 0063
stay, empty.
