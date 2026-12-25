# Answer an approval card from the phone notification (FRE-1998)

The push for a pending approval card (FRE-1817, FRE-1821) can carry buttons. The owner taps
"Allow once" or "Deny" on the notification, and the card ends, with no need to open the app.

Code: `src/personal_agent/transport/agui/phone_approval.py`. Tests:
`tests/personal_agent/transport/test_phone_approval.py` and `test_phone_buttons_push.py`.

## How it works

1. The push goes out after `AGENT_APPROVAL_PUSH_DELAY_SECONDS`, and only if the card is still
   unanswered. At that moment the gateway makes two random one-time codes for the card, one for
   "allow" and one for "deny". It keeps them in memory, bound to the session, the request and the
   decision.
2. The push has an `Actions` header with three buttons. "Allow once" and "Deny" are ntfy `http`
   actions: the ntfy app on the phone sends a `POST` with the code as the body to a **second**
   topic (`AGENT_OWNER_NTFY_REPLY_URL`). "Open" opens the session page in the app.
3. While a card holds codes, the gateway reads the second topic with a streaming request
   (`GET <topic>/json?since=...`). It starts at the first code and ends at the last one. A message
   counts only when its whole body equals one live code. Then both codes of the card go, and the
   card resolves.
4. No new public address exists. Nothing changes at Cloudflare.

"Allow once" is `approve`. It is never `approve_session`, so it adds no session rule. A card that
offers a model choice has no answer buttons, because a tap names no model.

## Which tools get answer buttons

The table is `_TOOL_NOTES` in `phone_approval.py`. A tool gets "Allow once" and "Deny" only when its
entry has `phone=True`. Every other tool, and every tool that has no entry, gets "Open" only. A
new tool gets no answer buttons until a person adds it to the table in a reviewed change.

The push cannot hold the arguments, so the owner answers without them. The push holds the tool name
and one fixed sentence from the same table. It never holds an argument, a path, an address, the
card's own reason (it can hold the command) or conversation text.

First list (`phone=True`): `create_linear_issue`, `create_linear_project`. For `bash` and `run_python`, see "Commands". In NORMAL mode these are
the only listed tools that ask at all (the `artifact_*` tools and `workspace_publish` ask only in
ALERT and DEGRADED, and they stay "Open" only). With the command switch off, the answer buttons
appear for a Linear create and for little else. With it on, a short `bash` command can be answered.

Not on the list, and why:

| Tool | Reason |
|------|--------|
| `bash`, `run_python` | A command card is its own case. See "Commands" below. |
| `write`, `edit` | The card asks for a path outside the session workspace. The path is not in the push. |
| `start_dev_job`, budget question | Spends money and starts a container. The owner must see the card. |
| `artifact_write`, `artifact_draft`, `workspace_publish` | Each puts content at a public address. A blind yes could publish what the owner never saw. |
| `calendar_update`, `calendar_delete` | Change or delete the owner's data. |
| `ask_owner` | A question, not an approval. |

## Constraint cards (FRE-1998 part C)

A constraint card (the model question, the tool call limit, the cost of an attachment, the
fan-out and the review point) sends the same delayed push, with "Open" only. It has no answer
button, because the options of such a card can spend money. The line is one fixed sentence for each
constraint (`transport/agui/constraint_push.py`), the time that is left and the session link. It
never holds the card's context, the options or any conversation text. It ends with the card, and a
card with no time left after the delay sends none.

## The answer reaches the app (FRE-1998 part C)

An answer from the phone resolves the waiter on the server only. Until now the app kept the card.
Now the server stores a `tool_approval_resolved` event for each approval card that the owner
answers, from the app or from the phone (request id, decision, `answered_from`). The app drops the
card and, for an answer from the phone, shows "Allowed from the phone" or "Denied from the phone".
The server sets `answered_from`: a client message cannot claim `phone`. A card that timed out or
ended with a Stop sends no event.

## Commands (`bash`, `run_python`): owner decision of 2026-12-25

The owner decided that the push shows the command, so the owner can approve it with the text in
front of them. One switch controls it: `AGENT_APPROVAL_PUSH_SHOW_COMMAND`, default **off**.

- **Off (the default):** a `bash` or `run_python` card gets "Deny" and "Open". It has no allow code.
  The push says "The push does not show it."
- **On, and the command passes the rule:** the push holds the **complete** command in its body, and
  the card gets "Allow once", "Deny" and "Open". The rule: one line, printable ASCII only (no
  newline, tab, control, bidi or zero-width character), at most 150 characters, and no hit in the
  secret scan. The scan is `detect_secrets` of `telemetry/redaction.py` (the same detectors as the
  log redaction), plus an assignment to a name with `KEY`, `TOKEN`, `SECRET` or `PASS` (and the
  `--...key` option form), plus an `Authorization` header or a `Bearer` word. A `run_python` call with
  `network=true` adds the words "with network".
- **On, and the command fails the rule:** no command text, one fixed line that says why in general
  words ("The command is too long to show here."), and "Deny" and "Open". No allow code exists for
  that card. The command is never cut.
- The command goes only into the body of the push. It is never in a header and never in a log.
  The tap approves exactly the call that the card holds: the grant is bound to the arguments of the
  card.
- A card with a model choice never gets "Allow once".

**Both topics now guard a command.** A person who can read both topics (the push topic gives the
codes and the name of the reply topic) can approve a shown command. Choose both topic names with at
least 128 random bits (for example 32 hex characters, or 22 base64url characters). Never reuse a
name, and never put either name in a chat, a ticket or a log. The push body also stays on the ntfy
server for its retention time, so a shown command is readable there by whoever knows the push topic.

## Setup (once)

1. Choose a second topic name: long and random (at least 128 bits). On ntfy.sh a topic exists when someone first uses
   it, so nothing is created. It must differ from the push topic.
2. Set `AGENT_OWNER_NTFY_REPLY_URL` in `.env` to the full URL of that topic. The setting is a
   secret and is read-only in the settings menu. Unset means no buttons: the push stays as before.
3. To show commands, also set `AGENT_APPROVAL_PUSH_SHOW_COMMAND=true`. Master does this for the owner.
4. Rebuild and recreate the gateway (`make build`, which runs `deploy.sh --build`). A restart is not
   enough: the compose file has a new `environment:` entry, and the image has new code. No
   subscription is needed in the ntfy app for the second topic: the phone only posts to it.

## Security model

- **The topic name is the secret.** The reply topic is on a public server. Anyone who knows its
  name can post a message. A message does nothing unless its body equals a live code.
- **Knowledge of the push topic alone reveals the codes.** The push holds the codes and the name of
  the reply topic in its `Actions` header. Whoever can read the push topic can answer a card that is
  open. The push topic name is as secret as the reply topic name. Treat both as passwords.
- **The codes.** 192 random bits each, one for allow and one for deny, single use. The gateway
  compares a message with every live code in constant time (`hmac.compare_digest`). Both codes go at
  the first use, and when the card ends (answer, timeout, stop, cancelled turn). A wrong, a replayed
  or a late code changes nothing.
- **Untrusted input.** A message with extra text, a bad shape or a time older than the card (30 s of
  clock slack) is ignored. The gateway logs an ignored message as one fixed word
  (`unknown_code`, `stale`, `malformed`, `card_ended`), at most once in 10 s. It never logs a code,
  a topic, a URL or a message body.
- **One gateway process answers.** The codes are in memory. Only the process that made a code can
  match it, so a second container on the same topic (for example during a deploy) answers nothing.
- **ntfy down.** The push fails or the stream drops, and the card in the app works as before.
  The stream reconnects with a pause that doubles from 1 s to 60 s, and asks for the messages since
  the last one it saw, so a tap during the pause is not lost.

## What the iPhone does (reported, not confirmed)

The ntfy documentation lists `http` actions for iOS. Reports from the ntfy issue tracker say: the tap
brings the ntfy app to the front (so a locked phone may ask to unlock first), the request goes from
the phone, the app does not wait for the answer of the gateway (a tap on a card that has ended shows
no sign), and some builds ignore `clear=true`, so the notification can stay after a tap. None of
this is tested on the owner's phone yet. The live test in the ticket (AC-1) decides it.
