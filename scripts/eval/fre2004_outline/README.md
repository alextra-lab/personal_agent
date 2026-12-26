# FRE-2004: offline check of the living outline

Invented data only. `score.py` and `--plan` of `run.py` use no database, no model and no network. A run of
`run.py` uses the test Postgres and the model that you name.

- `life_story.json`: an invented life story. `script` holds 60 statements in random order. Of them, 5
  pairs are a correction (a wrong statement, then a fix) and 5 pairs are a contradiction (two statements
  that disagree). `facts`, `corrections` and `contradictions` hold the truth for the scorer.
- `score.py`: compares the JSON export of an outline with the story.
- `run.py`: the driver. It plays the story as an interview against an OpenAI-compatible endpoint (see below).

## Run the driver

`run.py` sends the 60 statements in 15 user turns (3 to 5 statements each, in natural words, in the random
order of the file). The system prompt holds the real first prompt of an owner turn (with an invented
operator), and the text of the skill. The two real tools run against the TEST Postgres. A turn may use
several tool rounds, and the history stays. After turn 8, a new conversation starts with an empty history,
so the outline must carry what is known.

```
uv run python -m scripts.eval.fre2004_outline.run --plan        # print the 15 turns; no database, no model
uv run python -m scripts.eval.fre2004_outline.run \
    --base-url http://HOST:PORT --model NAME \
    --extra-json '{"chat_template_kwargs": {"enable_thinking": false}}' \
    [--temperature 0.2] [--api-key-env ENV_VAR_NAME] \
    [--skill-mode preload|read_skill] [--max-rounds 8] [--out DIR]
```

- `--extra-json` is merged into the request body (the thinking settings of the server).
- `--api-key-env` names an environment variable. The driver never prints its value.
- `--skill-mode preload` (default) puts the skill text in the system prompt and offers the two tools from the
  first call. `read_skill` offers `read_skill` first and reveals the two tools after the skill is read, as in
  production.
- The driver refuses to start unless both database URLs point at the test stack (port 5433). It applies
  the migration of the outline tables there, as the admin user.

The output folder (default `telemetry/evaluation/fre2004_outline_<time>`) holds `conversation_1.json` and
`conversation_2.json` (all messages, with tool calls and results), `outline.json`, `outline.md`,
`score.json`, `metrics.json` and `run.json`. `metrics.json` counts: questions of the model for each turn,
entries that hold something nobody said, corrections (and retires and resolves) done without `basis: said`,
contradictions that the model listed and that the score keeps, contradictions that an answer names but
the outline does not hold (`contradictions_noticed_not_recorded`), `Near:` hints, coarse dates, refusals by code, tool calls and failures,
turns that hit the round limit, and tokens.

## Score an export by hand

1. Switch `AGENT_OUTLINE_ENABLED` on in a test or evaluation environment (never on production data).
2. Create an outline and feed the `say` lines of `script`, one for each turn.
3. Download `GET /api/outlines/{id}/export?format=json` to a file.
4. `uv run python -m scripts.eval.fre2004_outline.score --export export.json`

A date counts as right when the period lies inside the true one, or when it is a coarse period of one
year or less that holds the truth (`dates.coarse`). A statement with no date has none to match (p16,
p17): a date on its entry is invented. A word `a|b` in `words` is met by either. A pair that is not kept but that the program holds as a possible
contradiction (`possible` of the export, both entries exist) is listed in `contradictions.possible`, a class of
its own (it stays in `lost`, so `perfect` is false). The driver adds `contradictions_possible` and
`contradictions_possible_shown` (the model saw the pair in a `Near:` hint or in `outline_read`). The scorer judges the
entry whose title holds the words before one that only mentions them. A contradiction is kept when any
entry that holds the words of one side and any entry that holds the words of the other are linked by an
open contradiction entry, in either order.

The exit code is 0 only for a perfect outline. The report names each fact that is missing, each date
that is wrong, each correction that is not applied, each contradiction that was lost and each invented
entry, name or date.
