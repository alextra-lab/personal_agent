# FRE-2004: offline check of the living outline

Invented data only. No database, no model call and no network call happens in this folder.

- `life_story.json`: an invented life story. `script` holds 60 statements in random order. Of them, 5
  pairs are a correction (a wrong statement, then a fix) and 5 pairs are a contradiction (two statements
  that disagree). `facts`, `corrections` and `contradictions` hold the truth for the scorer.
- `score.py`: compares the JSON export of an outline with the story.

## Run

1. Switch `AGENT_OUTLINE_ENABLED` on in a test or evaluation environment (never on production data).
2. Create an outline and feed the `say` lines of `script`, in the order of the file, one for each turn.
3. Download `GET /api/outlines/{id}/export?format=json` to a file.
4. `uv run python -m scripts.eval.fre2004_outline.score --export export.json`

The exit code is 0 only for a perfect outline. The report names each fact that is missing, each date
that is wrong, each correction that is not applied, each contradiction that was lost and each invented
entry, name or date.
