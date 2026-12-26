---
name: show-pictures
description: >-
  Shows pictures in the chat, with the source of each. Use when the person asks to see something.
  Not for `web_search`.
metadata:
  provides-tools: show_pictures
  requires-setting: pictures_enabled
---

# show-pictures — Pictures in the answer when the person asks for them

## Rules

- Call `show_pictures` only when the person asks to see something, or when a picture is clearly part of the question. Never to decorate an answer.
- One call for all the subjects, in the order in which the person named them. Each subject is one short phrase that a search finds ("Eiffel Tower", "Notre-Dame cathedral"), not a sentence.
- At most 2 pictures for each subject and 8 for each answer. The program enforces it. Do not call again to get more.
- The app shows the pictures under your answer, each with its title, its site and a link. Do not write picture links or Markdown images yourself.
- After the call, write the answer as usual. Say in one short line what the pictures show, in the same order. Do not describe what you cannot see: you read the titles, not the pictures.

## Success

- The pictures came in the order of the request, each with its title and its source, and the answer says in one line what they show.
- No picture was shown that the person did not ask for.

## Recovery

| Result | Next step |
|---|---|
| A subject has `skipped` | Tell the person which subject has no picture, and why in a few words. Offer the web link if you have one. |
| A picture has `shown: false` | The picture could not be loaded. The app shows its title and link in its place. Say so in one line. |
| `answer_full` | Do not call again. Say what is shown. |
| `search_unavailable` | Tell the person that pictures are not available now. Do not try other tools for pictures. |
