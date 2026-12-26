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
  an outline. The tab is read only. It answers a tap, never a swipe.

## Parts

| Part | Where |
|---|---|
| Rules and rendering (pure) | `src/personal_agent/conversation_outline.py` |
| Storage: one JSON value in `sessions.outline` | `src/personal_agent/service/session_outline.py`, migration `0067_sessions_outline.sql` |
| The tool `outline` (skill-provided) | `src/personal_agent/tools/outline.py`, `skills/outline/SKILL.md` |
| The list for the app | `GET /api/sessions/{session_id}/outline` (`service/session_outline_router.py`), and the `outline` state event (`transport/agui/transport.py`) |
| The list for the model | `ExecutionContext.outline_block`, in the `<turn_context>` fence of the last user message, after the date block. A conversation without an outline sends the same bytes as before. |
| The tab | `seshat-pwa/src/components/OutlineTab.tsx`, `hooks/useSessionOutline.ts`, `lib/outline.ts` |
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
