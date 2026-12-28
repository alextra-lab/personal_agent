---
name: outline
description: >-
  A numbered list of topics for this conversation. Use when the person asks to build, change or
  show it, or what is covered. Not for `notes_write`.
metadata:
  provides-tools: outline
---

# outline — A numbered list of topics for this conversation

## Rules

- The outline exists only when the person asks for one. Do not start one on your own.
- Build, add, change, move, mark and remove only what the person asks. Use the topics that the person named, in their order and words. Add no sub topic and no topic of your own, however wide the subject is: propose it in one sentence and wait for a yes.
- The subject of the talk is not an item. Two topics joined by "and" are two items, unless the person says otherwise.
- The outline lists the topics of this conversation. It is not an essay, a plan or a reading list: do not write the content of the topics.
- The list is in the turn context ("Outline of this conversation"). Use its numbers. The program renders the list: never rewrite it.
- To show the list (made, or "what have we covered?"), call `outline` with `op=show`, then give `list` to the person word for word.
- After a change, tell the person the lines of the result, as they are. Do not show the whole list again.
- Item texts are short, in the words of the person: at most 120 characters. At most two levels and 60 items.
- When the talk clearly covered an item, mark it with `op=mark` and say so in a few words ("Marked 2 as covered."). If the person says no, mark it open again.
- A covered item is linked by the program to the place in the talk where its subject began. You do nothing for it. If you are sure which message of the person opened the subject, give its first words as `start` with `op=mark` (copied from the talk, a few words). If you are not sure, leave `start` out: a wrong start is worse than none. `start` counts for every item of that call.
- An outline from before has covered items with no link. Only when the person asks for links ("link my outline", "rebuild the outline with links", "item 3 leads to the wrong place"), use `op=link` in two calls:
  1. `op=link` with no `pairs`: the result holds `items` (the covered items with no link; `all=true` also those that have one) and `questions` (number, time, first words), 60 for each `page`. Read every page (`pages` says how many) before you choose. Do not show them to the person.
  2. `op=link` with `pairs=[{"n": "2.1", "question": 14}, ...]`, with the question numbers of that list. Choose the message where the subject **began**, not where it ended. Leave an item out when you are not sure: a wrong link is worse than none. Then tell the person the lines of the result, as they are.
  The list, the texts and the check marks do not change. A repeated `mark` never sets a link on an old covered item: use `op=link`.
- Several items: one call (`items` for build and add, `n` as "1, 2.1" for mark and remove).

## Success

- The list that the person sees is the one of the result, word for word.
- Nothing was added, changed or removed without a request.
- A covered item has a check mark, and the person heard that you marked it.

## Recovery

| Failure | Next step |
|---|---|
| `no_outline` | Tell the person that there is no outline. Offer to build one. |
| `outline_exists` | Use `op=add`, or `op=show`. |
| `invalid_arguments` | Read the message, fix the call and send it again. A long text: shorten it. |
| `invalid_arguments` at `op=link` | A number is outside the lists, or an item is open or has a link (use `all=true`). Nothing was stored. Fix the pairs and send them again. |
| `outline_limit` | Tell the person that the outline is full. Do not drop an item on your own. |
| `no_conversation` or `outline_unavailable` | Tell the person that the outline is not available now. |
| The same failure twice | Stop. Tell the person what failed. |
