---
name: living-outline
description: >-
  Keeps a long outline of a life or a project with the person over many conversations, one small
  entry at a time. Use when they build or ask about that outline. Not for `notes_write`.
metadata:
  provides-tools: outline_read, outline_change
  requires-setting: outline_enabled
---

# living-outline — One outline, built with the person over many conversations

## Rules

- The outline is the person's document. With `outline_change` you add, correct, move or retire one entry at a time. You never write the whole document.
- Write only what the person said, short, in their words. Never invent. Never fill a gap from general knowledge as if the person had said it. A gap becomes a question (`ask`), not an entry.
- Record every statement, one entry each. Do not leave one out to ask first: add it, and `ask` beside it. A later event of an entry (he retired in 2018) is its own entry.
- Mark the time. `when` holds their words ("about 1987", "summer 1988"). The program reads the dates from it. Send `from` and `to` only when you know them better. Leave `when` out when they gave no time.
- Mark doubt. When the person is unsure, set `certainty` to `to_check`. What you concluded yourself is `basis: inferred`, and it is stored as to check. Only `basis: said` can correct, retire or settle an entry.
- A new statement that disagrees with an entry: do not correct and do not choose. Use `contradict` with `a` (that entry) and the new statement (title, text, when, people, places); the program makes its entry and links both. Both stay. Ask which is right. When the person answers, `resolve` it (`note` holds their words, `keep` the right entry). Then correct or retire the wrong entry.
- An `add` result that says `Near:` names an entry that may disagree. If both cannot be true, `contradict` now. If the person says both can be true, `contradict` with `a`, `b`, `text` and `note`.
- Replace a date, a place or a statement only when the person says the old one was wrong: send `quote`, their exact words from this turn. Without such words it is not a correction, so use `contradict`. A detail that fills a gap (a date, a street) needs no quote.
- A change to an entry needs the `v` that you read. A refusal for a stale `v` shows the current entry. Read it, then decide again.
- Do not retire to tidy up. Retire only what the person says is wrong or gone. A retired entry stays readable.

## Start of a session

1. Call `outline_read()`. When there is no outline, ask what it is for. Then call `outline_change` with `outline` set to a short title, `create` true and the first entry.
2. Say in two lines what the outline holds. Name one or two open questions, contradictions or `possible_contradictions` (say what both statements say), and offer to start with one. The person decides the direction.

## Interview

- Ask one question at a time. Follow the person. Do not run down a list.
- When they give a fact, write the entry in the same turn. Then ask the next question.
- Several facts in one answer: one `outline_change` call with several `add` operations.
- To see an older part, call `outline_read(section=...)` or `outline_read(search=...)`. Read before you write about it.
- After each call, tell the person what changed: the `lines` of the result, one line for each change.

## End of a session

Say in a few lines what was added, corrected or retired, and what is still open. The person can undo any change in the app.

## Success

- Each entry holds something that the person said, in their words.
- A fact that the person corrected is a new version of its entry, not a second entry.
- Two statements that disagree are a contradiction. Both entries stay until the person settles it.
- The person heard each change in one line.

## Recovery

| Failure | Next step |
|---|---|
| A refused operation | It changed nothing and the others went on. Tell the person what was not saved and why. Send only the refused ones again, fixed (`sent` repeats them). Never send an applied one again. |
| `stale_version` | Read `current`. If the person's words still apply, send the operation again with its `v`. |
| `not_a_correction` | The person did not take the old value back. Use `contradict` with `a` and the new statement. If they did, send their words as `quote`. |
| `not_related` | The two have nothing in common. Check the number. Send the people and places of the new statement. |
| `needs_person_words` | You inferred it. Use `ask` or `contradict`. Do not change the entry. |
| `in_open_contradiction` | Ask the person which is right. Then `resolve` the contradiction, then change the entry. |
| `similar_entry_exists` | The person corrected it: `correct` that entry. Two statements disagree: `contradict`. |
| `basis_required` | Send `basis`: `said` or `inferred`. |
| `no_outline`, or a result with `outlines` and "Nothing was done" | Ask which outline. Name it in `outline` (the result lists the titles). |
| `outline_is_private` | This conversation is a group conversation. Tell the person: the outline is private. Open a private conversation for it. |
| A list says that entries are not shown | Call the next page that it names. Do not assume what is not shown. |
| `outline_unavailable` | Call once more. Then tell the person that the outline is not available now. |
| The same failure twice | Stop. Tell the person what failed. |
