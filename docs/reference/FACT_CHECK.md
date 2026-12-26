# Facts check (FRE-2011, FRE-2010)

The facts check looks up the checkable statements of a finished answer on the web. It is an aid. The page of
the app says once: "This is a help. Please review important facts yourself." The method comes from the study
of FRE-2009. This page describes the server part.

## What it does

1. An answer ends well. The gateway queues one job. The job runs in the background, in one worker task for each
   process, never beside a running turn: it waits while a chat turn holds the local model, and every model call
   uses the background slot of the inference controller.
2. The local model (`AGENT_FACT_CHECK_MODEL_KEY`, chat, no thinking) picks at most 3 checkable statements, the
   main claim first, each with an exact quote. Nothing to check means no row and no icon.
3. For each statement the model writes a query. One search runs through the web search code (Exa and Brave, cost
   recorded with purpose `fact_check`). The best passage of 250 words from each of at most 6 different sites is
   kept. Archive hosts and links that are not http or https are dropped. Among equal matches a newer page comes
   first.
4. The judge (`AGENT_FACT_CHECK_JUDGE_MODEL_KEY`, `POST /v1/systemone`, a new `cache_salt` for each call) reads
   passages 1 to 3 with the statement and today's date. The rule gives the verdict:
   * `wrong`: two sites contradict (probability at least `AGENT_FACT_CHECK_AGAINST`) and none supports
     (probability at least `AGENT_FACT_CHECK_FOR`). Before `wrong` stands, passages 4 to 6 can only remove it.
   * `values_differ`: the same, but the statement holds a quantity with a tolerance, a range or a rule of thumb
     (the type rule). Such a statement is never `wrong`.
   * `confirmed`: one source supports and none contradicts. `no_source`: nothing found. Else `unclear`.
5. For `wrong` and `values_differ` the chat model picks the deciding sentence from a contradicting passage. The
   quote stays only if it is in that passage. The verdict never changes here.

Page text is untrusted data. It goes only into the `passage` field of the judge request and into the
`<passage>` block of the user message of the chat judge. It never goes into a system prompt. Links are http(s)
only.

## Switch, settings, limits

| Name | Default | Meaning |
|------|---------|---------|
| `AGENT_FACT_CHECK_ENABLED` | `false` | The one switch (restart). Off: no job, no route but `GET /api/facts`, which says `enabled: false`. |
| `AGENT_FACT_CHECK_SEARCHES_PER_ANSWER` | `3` | Searches for the automatic check of one answer. |
| `AGENT_FACT_CHECK_ASK_SEARCHES_PER_DAY` | `10` | Checks on demand (one search each) for one conversation and UTC day. The automatic check does not count. |
| `AGENT_FACT_CHECK_DAILY_USD_PER_USER` | `1.0` | Search cost for one user and one UTC day, automatic and on demand together. Then the check pauses (`failed`, reason `daily_limit`). |
| `AGENT_FACT_CHECK_MODEL_KEY` | `qwen4-35b-a3b` | Chat deployment (split, query, deciding sentence). Must be local. |
| `AGENT_FACT_CHECK_JUDGE_MODEL_KEY` | `qwen4-35b-a3b` | Judge deployment. Must be local. The key is stored with each check. |
| `AGENT_FACT_CHECK_AGAINST` | `0.5` | Probability at which a passage counts as against. |
| `AGENT_FACT_CHECK_FOR` | `0.9` | Probability at which a passage counts as for. |

The study fixed 0.9 and 0.9. The 20 fixtures give the same verdicts at 0.5 against and at 0.9 against. Compare other judges by changing the key and the thresholds. No code changes.

Each user has a lookup setting: `on` (check each answer), `on_demand` (default: only when the person asks) or
`off`. A conversation in which an outline tool was revealed or used is never looked up. A probe identity, an eval
conversation and a turn of the probe are never looked up. The server decides all of this, at the queue, at the
start of the job and in `POST /api/facts/check`.

## Routes and event

See the PR of FRE-2011 for the exact JSON. In short: `GET /api/facts?session_id=`, `GET /api/facts/open`,
`GET|POST /api/facts/settings`, `POST /api/facts/items/{id}/decision`, `POST /api/facts/check`. The state event
`fact_check` goes out on the session stream when a check starts and when it ends. Every route serves only the rows
of the caller.

## Data

Migration `0064_fact_checks.sql` (mirrored in `init.sql`): `fact_settings`, `fact_checks`, `fact_items`,
`fact_check_spend`. The app role has no DELETE. A session delete cascades. The retention soft-prune of sessions
(`purged_at`) does not touch these rows: the list stays. No statement text goes into a log line. One line
`fact_check_completed` holds counts, seconds and cost.

## Correction and the memory

`corrected` needs a correction text in the body (the route answers 422 `correction_needed` when it is empty). The app pre-fills the `found` text and sends it when the person taps "Correct it"; the server never uses `found` by itself. Both `found` and the correction are cleaned (no control characters, no Markdown, no links, at most 200 characters). The route stores the correction on the item. The stored message is not rewritten. The memory gets the
correction in two places: at once, the `:Fact` nodes of that turn whose text covers the statement take the correction
as their text (the old text stays in `content_before_correction`); and the consolidator, which writes the facts
of a turn later, replaces a matching extracted fact before it writes it.

It does not reach: the summary and assistant text of the `Turn` node, message passages and embeddings, entity
descriptions, facts of other turns that repeat the claim, a fact worded so differently that fewer than 60 percent
of the statement words are in it, and the text of the conversation.

## Deploy order

1. Merge. Apply `docker/postgres/migrations/0064_fact_checks.sql` as the `agent` superuser (`AGENT_DATABASE_ADMIN_URL`).
2. Set `AGENT_FACT_CHECK_ENABLED=true` and restart the gateway. A start sweeps every `running` check to `failed`
   (reason `restart`).
3. Check `GET /api/facts/settings` and one answer of the owner on demand.

## Known weaknesses

* A page can be old and still confirm an old value. The judge gets today's date and newer pages come first. It
  is not a guarantee.
* One model call can still overlap a new turn: the check waits for an idle model before each call, but a turn
  can start during the call.
* Only the streaming chat path queues a check. The synchronous `/chat` path does not.
* "Check this" has its own counter (one search each, at most 10 for a conversation and day). Only the daily USD limit of the user also stops it.
