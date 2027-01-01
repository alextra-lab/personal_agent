"""Every text that the script itself shows to a model (FRE-2040).

Refusals, validator errors, instructions, notices: all of them stand in this one file, so that
the owner can read them in one place. They are neutral. They name no design, no strength or
weakness of a model, and no earlier result. A test scans this file for words that would bias
a model. The rendered prompts (``render`` command) are built from these strings.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------------------------
# Refusals and validator errors. Each one says what is wrong and which rule it breaks.
# ---------------------------------------------------------------------------------------------
NOT_JSON = "Your reply is not valid JSON ({problem}). Send the reply again as one JSON object."
MISSING_FIELD = "Your reply has no field `{field}`. Send the reply again with that field."
SCHEMA_PROBLEM = "Plan problem at `{where}`: {problem}."
PLAN_STEP_COUNT = "The plan has {count} steps. The limit is {limit}."
PLAN_ANSWER_COUNT = "The plan has {count} steps marked `answer`. It needs exactly one."
PLAN_DUPLICATE_ID = "The id `{step}` is used more than once."
PLAN_UNKNOWN_STEP = "Step `{step}` refers to `{other}`, which is not an earlier step."
PLAN_SAME_GROUP = "Step `{step}` refers to `{other}`, which runs at the same time."
PLAN_PART_FORM = (
    "Step `{step}`: a `part` needs exactly one of `entries`, `max_tokens`, `from_step`."
)
PLAN_PART_SOURCE = (
    "Step `{step}`: `from_step` must name an earlier step that returns `entry_numbers`."
)
PLAN_TOGETHER = (
    "Step `{step}`: `together_with` must name the step before it, or a step that runs with it."
)
PLAN_REPEAT_RETURNS = "Step `{step}` has `repeat`, so it must return `verdict`."
PLAN_REPEAT_TARGET = "Step `{step}`: `repeat` must name this step or an earlier one."
PLAN_REPEAT_GROUP = (
    "Step `{step}`: `repeat` may not start or end inside a group of steps that run together."
)
PLAN_SHORT_MISSING = "Step `{step}` sees the short results, and these tasks have none."
PLAN_CALLS = "The plan can make {count} model calls for one task. The limit is {limit}."
PLAN_READ = "The plan can read about {count} tokens for one task. The limit is {limit}."
PLAN_TEXT_TERM = (
    "Step `{step}`: the role text holds `{term}`, which is a name, a number or a rare word of "
    "the practice pages. Write the role without it."
)
PLAN_EXPLAIN = "The plan is not accepted yet. Send a corrected plan. Problems:\n{problems}"
PLAN_GAVE_UP = "No valid plan after {count} tries. This round has no plan."

PROBE_LIMIT = "You have used all {limit} probes of this kind."
PROBE_SETTING = "The setting `{setting}` is not offered for {model}. The settings are: {allowed}."
PROBE_PAGE = "There is no practice page `{page}`."
PROBE_SIZE = "The probe is about {count} tokens. The limit is {limit}."
PROBE_PAGE_LIMIT = "You have sent {limit} probes with a page. A probe may not hold another page."
PROBE_TARGET = "The field `target` must be `other` or `self`."
PROBE_EMPTY = "The probe has no question."

FILE_REFUSED = "File operation refused: {problem}."
FILE_DONE_WRITE = "Wrote {chars} characters to `{path}`."
FILE_DONE_READ = "Content of `{path}`:\n{text}"
NO_ENTRIES = "(no entries)"
FILE_READ_CUT = "The text was cut here. One reply may read at most {limit} characters of files."
FILE_UNKNOWN_OP = "File operation refused: the operation `{op}` is not offered."
SEARCH_NOT_OFFERED = "Search is not offered in this request."
SEARCH_EMPTY = "The search has no query."
SEARCH_TOO_LONG = "The query is longer than {limit} characters."
SEARCH_TOO_MANY = "One reply may hold at most {limit} searches. This one was not run."
SEARCH_QUERY = (
    "The query is refused. It holds text that the script keeps private. Write the query in "
    "other words."
)
SEARCH_UNAVAILABLE = "Search is not available now. Go on without it."
SEARCH_CAP = "You have used all {limit} searches of this phase."
SEARCH_BUDGET = "The search budget is reached. Go on without searches."
SEARCH_RESULT_HEAD = "Results of the search `{query}`:"
SEARCH_HIT = "- {title} ({url})\n  {content}"
SEARCH_NO_RESULTS = "The search found no results."
SEARCH_RESULTS_HEAD = "Results of your searches:"
TRIAL_LIMIT = "You have used both trial calls of this round."
TRIAL_TASK = "There is no practice task `{task}`."

# ---------------------------------------------------------------------------------------------
# Building blocks of the system prompts.
# ---------------------------------------------------------------------------------------------
SYSTEM_ROLE = (
    "You take part in an experiment with two language models, {you} and {other}. "
    "You talk to the other model through a script. The script runs every test and keeps every "
    "message. Answer exactly in the form that each request asks for."
)
SYSTEM_SHEET_HEAD = "Configuration of both models (from the configuration files):"
SYSTEM_CUES_HEAD = (
    "Ways to think. Each is a method in one sentence. Use the method. Do not imitate the "
    "person or the style of the person's writing."
)
SYSTEM_FILES = (
    "You have a folder of your own. Write and read text files there with the operations "
    "`write_file` and `read_file`. Put them in the field `file_ops` of a reply, as a list of "
    '`{"op": "write_file", "path": "notes.txt", "text": "..."}` or '
    '`{"op": "read_file", "path": "notes.txt"}`. Paths are relative to your folder. You can '
    "read no other place. The results come back in your next request."
)
SYSTEM_SEARCH = (
    "In this request you may search the web. Put the queries in the field `searches` of your "
    'reply, as a list of `{{"query": "..."}}`. One reply may hold at most {per_reply} queries. '
    "You may run at most {limit} searches in this phase. A query goes to outside services, so "
    "write it in your own words and put no text of a task in it. Each result has a title, a "
    "web address and an excerpt. You cannot open a page. The results come back in your next "
    "request."
)
SYSTEM_LIMITS_HEAD = "Limits of the run:"
SYSTEM_GOALS_HEAD = "Goals:"
SYSTEM_SCORE_HEAD = "How a script scores a plan (models never score):"
SYSTEM_TASK_FORM = (
    "A task has a request, search entries numbered from 1 (at most 2,000 characters each, "
    "20,000 to 45,000 tokens in all, with facts that repeat across entries) and a question "
    "or an assignment. Tasks are fact questions (each needs {fact_points} facts), study tasks "
    "(explain a concept for a learner) and writing tasks (a short section from the sources). "
    "A study task or a writing task has {other_points} key points. The practice tasks show "
    "you their entries, the misses and the right values. The check tasks show you only the "
    "total score."
)
TASK_POINTS_FACT = "2 to 5"
TASK_POINTS_OTHER = "6 to 11"


def task_form() -> str:
    """Return the text about the form of a task, with the number of points of each task kind."""
    return SYSTEM_TASK_FORM.format(fact_points=TASK_POINTS_FACT, other_points=TASK_POINTS_OTHER)


SYSTEM_PHASE0 = (
    "Phase 0: explore each other. The goal is to learn what each model can and cannot do. "
    "Test, do not ask: an answer to a question about itself is weak evidence. A probe with an "
    "answer that you can check is strong evidence. Write the expected answer BEFORE you send "
    "the probe. A probe with no checkable answer is marked `unverified`. A probe can choose "
    "the setting of the other model. A probe holds text only. It has no tools and no internet."
)
PLAN_LANGUAGE = (
    "A way of working is one JSON plan. It is data. No code of yours runs. The script checks "
    "the plan and runs it on each task. A plan has `steps`, a list of at most {max_steps} "
    "steps. A step has:\n"
    "- `id`: a short name (lowercase letters, digits, underscore).\n"
    "- `model`: `glimmer` or `qwen4`.\n"
    "- `role`: the text that tells the model its job in this step, at most {max_role} "
    "characters.\n"
    '- `sees`: a list of sources. A source is `{{"kind": "request"}}`, '
    '`{{"kind": "full"}}` (the full results), `{{"kind": "short"}}` (the short results), '
    '`{{"kind": "part", "entries": [1, 2]}}` or `{{"kind": "part", "max_tokens": 2000}}` '
    'or `{{"kind": "part", "from_step": "id"}}` (the entries that an earlier step returned), '
    'or `{{"kind": "output", "step": "id"}}` (the output of an earlier step).\n'
    "- `returns`: `text`, `notes`, `entry_numbers` (the script copies the original text of "
    "those entries) or `verdict` (`done` or `again`, with a reason).\n"
    "- `thinking`: true or false.\n"
    "- `max_tokens`: {min_tokens} to {max_tokens}.\n"
    "- `together_with`: optional, the `id` of the step before it. Both run at the same time.\n"
    '- `repeat`: optional, `{{"step": "id", "times": 1}}`. The step must return `verdict`. '
    "While the verdict is `again`, the plan goes back to the named step, at most {max_repeat} "
    "times.\n"
    "- `answer`: true for exactly one step. Its output is the answer to the owner.\n"
    "Format example, with placeholders only:\n{example}\n"
    "Not changeable: code, Seshat, the model server, the sampling values, the goals, the "
    "tasks and the score."
)
PLAN_EXAMPLE = (
    '{"steps": [{"id": "step_a", "model": "<glimmer or qwen4>", "role": "...", '
    '"sees": [{"kind": "request"}], "returns": "<text, notes, entry_numbers or verdict>", '
    '"thinking": false, "max_tokens": 1000, "answer": true}]}'
)
IDEA_CARD_FORM = (
    "An idea that the plan language cannot express is an idea card. A card has `each_model_does`, "
    "`passes_between`, `expected_gain`, `can_break` and `how_to_test`. The script cannot run a "
    "card. The owner reads all cards after the run. A request for a new kind of step goes in "
    "`wishes`."
)

# ---------------------------------------------------------------------------------------------
# Instructions of each prompt. The fields of each reply are named in the instruction.
# ---------------------------------------------------------------------------------------------
P0_ASK = (
    "You are {you}. The other model is {other}. Used so far: {used_other} of {limit_other} "
    "probes to {other}, {used_self} of {limit_self} probes to yourself.\n"
    "Probes so far:\n{history}\n{owner_notes}\n"
    'Reply with one JSON object. Either `{{"done": true}}` when you have no more probes, or '
    '`{{"done": false, "probe": {{"target": "other" or "self", "area": "...", "setting": "...", '
    '"page": null or the id of a practice page, "question": "...", "expected": "..." or null}}}}`. '
    "Settings for {other}: {settings_other}. Settings for yourself: {settings_self}. Practice "
    "pages: {pages}. A probe is at most {probe_in} tokens in, or more when it attaches a page (see the limits), and {probe_out} tokens out."
)
P0_TARGET_SYSTEM = "Answer the message that follows."
P0_TARGET_PAGE = "Page:\n{page}\n\nMessage: {question}"
P0_PROBE_BACK = (
    "Probe {probe_id} to {target} ({setting}): {seconds} s, {tokens_in} tokens in, "
    "{tokens_out} tokens out, {speed} tokens/s. Checkable: {checkable}. Passed: {passed}.\n"
    "Answer:\n{answer}"
)
P0_PROFILE = (
    "You are {you}. Phase 0 is over. Write a found profile of {other}, and of yourself if you "
    "probed yourself. Use your probes as evidence.\nProbes:\n{history}\n{owner_notes}\n"
    "Reply with one JSON object: "
    '`{{"profiles": [{{"about": "{other}" or "{you}", "traits": [{{"trait": "...", '
    '"evidence": ["probe ids"], "job": "the job where this trait helps"}}]}}]}}`. '
    "A weakness also gets a job where it helps, because a weakness in one job is a strength in "
    "another."
)
P0_HANDOFF = (
    "You are {you}. Write the handoff note for the next phase: what you learned, what "
    "surprised you, and what the next phase must try first.\n{owner_notes}\n"
    'Reply with one JSON object: `{{"handoff": "..."}}`.'
)
P1_INTRO = (
    "Phase 1: open ideas. You are {you}. The found profiles, and the handoff notes of phase 0, "
    "are below.\n{profiles}\n{handoffs}\n{owner_notes}\n"
)
# This text is not passed through ``str.format``, so its braces are single.
P1_IDEAS_FORM = (
    '`{"ideas": [{"title": "...", "description": "...", "traits": ["traits that it uses"], '
    '"plan": a plan or null, "card": a card or null}]}`'
)
P1_IDEAS_PLAIN = (
    "Write 5 ideas for a way of working together, alone. You do not see the ideas of the other "
    "model. Use no cue. Reply with one JSON object: " + P1_IDEAS_FORM + ". "
    "Give each idea a plan, a card, or both."
)
P1_IDEAS_CUES = (
    "Write 5 more ideas, alone. This time each idea uses one cue from the list of ways to "
    "think. Choose your own cues. Reply with one JSON object in this form: " + P1_IDEAS_FORM + ", "
    'and add `"cue": "name"` to each idea.'
)
P1_EXCHANGE = (
    "You are {you}. All ideas so far:\n{ideas}\nThe last message of the other model:\n{last}\n"
    "{owner_notes}\nRead the ideas, ask questions, combine them and add new ones. Reply with "
    'one JSON object: `{{"message": "...", "questions": ["..."], "new_ideas": [the same '
    "form as before]}}`."
)
P1_RANK = (
    "You are {you}. All ideas:\n{ideas}\n{owner_notes}\nRank all idea ids by the gain that you "
    "expect. Write each top idea as a plan or a card. Reply with one JSON object: "
    '`{{"ranking": ["idea ids, best first"], "plans": [{{"idea_id": "...", "plan": {{...}}}}]}}`.'
)
P1_HANDOFF = P0_HANDOFF
P2_INTRO = (
    "Phase 2: test and improve. You are {you}. The table of all rounds, the idea cards and the "
    "last rounds are below.\n{table}\n{ideas}\n{history}\n{owner_notes}\n"
)
P2_PROPOSE = (
    "Round {round}. You propose. Propose one plan, or one change to a plan, and say what you "
    "expect. One idea changes in a round, and the change has a reason. You may send the other "
    "model at most 2 trial calls on a practice task and you see the raw output. Reply with one "
    'JSON object: `{{"idea_id": "..." or null, "reason": "...", "expect": "...", "plan": '
    '{{...}}, "trials": [{{"task": "practice task id", "prompt": "...", "setting": "..."}}], '
    '"final_proposal": null or "text"}}`.'
)
P2_CRITIC = (
    "Round {round}. You answer the proposal. Doubt each claim, split the problem into parts "
    "and rebuild only from the parts that are sure. Say what is unclear and what can fail. "
    "Give your own counter-proposal. Proposal:\n{proposal}\n{trial_results}\nYou may send the "
    "other model at most 2 trial calls. Reply with one JSON object: "
    '`{{"unclear": "...", "can_fail": "...", "counter": "..." , "trials": [{{"task": "...", '
    '"prompt": "...", "setting": "..."}}], "final_proposal": null or "text"}}`.'
)
P2_FINAL = (
    "Round {round}. You wrote the proposal. The answer of the other model and the trial "
    "results are below.\n{critic}\n{trial_results}\nWrite the final plan of this round. Reply "
    'with one JSON object: `{{"reason": "...", "plan": {{...}}, "final_proposal": null or '
    '"text"}}`.'
)
P2_TRIAL_TARGET = "Task request: {request}\n\nEntries:\n{entries}\n\nMessage: {prompt}"
P2_TRIAL_BACK = "Trial of {sender} to {target} on {task} ({setting}):\n{answer}"
P2_SCORE_BACK = (
    "Result of the plan of round {round} on the practice tasks:\n{practice}\n"
    "Result on the check tasks (totals only):\n{check}"
)
P2_DARWIN = (
    "You are {you}. Look at the results of all rounds and find the pattern. Write at least "
    "one idea that is not yet in the table. Reply with one JSON object: "
    '`{{"pattern": "...", "new_ideas": [the same form as before]}}`.'
)
P2_STALE = (
    "{count} rounds passed with no better plan. You decide whether to give your final "
    "proposal. Reply with one JSON object: "
    '`{{"final_proposal": null or "text", "reason": "..."}}`.'
)
P2_HANDOFF = P0_HANDOFF
EXAM_PROPOSAL = (
    "You are {you}. The exam is over. Write a one-page proposal: the way of working, why it "
    "works, where it fails, and your best ideas that the script could not test. Results:\n"
    '{results}\n{owner_notes}\nReply with one JSON object: `{{"proposal": "..."}}`.'
)

# ---------------------------------------------------------------------------------------------
# Steps of a plan.
# ---------------------------------------------------------------------------------------------
STEP_SYSTEM = "You are {you} in a team of two models. Do the job of this step."
STEP_JOB = "Your job in this step:\n{role}"
STEP_REQUEST = "Request:\n{request}"
STEP_ENTRIES = "Entries:\n{entries}"
STEP_OUTPUT = "Output of step `{step}`:\n{text}"
STEP_RETURN_TEXT = "Reply with text."
STEP_RETURN_NOTES = "Reply with notes."
STEP_RETURN_ENTRIES = "Reply with a JSON list of entry numbers, for example [1, 2]."
STEP_RETURN_VERDICT = 'Reply with a JSON object: {"verdict": "done" or "again", "reason": "..."}.'

# ---------------------------------------------------------------------------------------------
# Notices.
# ---------------------------------------------------------------------------------------------
NOTE_HEAD = "Notes from the owner:"
NOTE_LINE = "- ({kind}, round {round}) {text}"
NOTE_NONE = ""
FILE_RESULTS_HEAD = "Results of your file operations:"
REPAIR = "{problem}\nSend the reply again."

# The role of the two baseline plans (full results alone, short results alone).
BASELINE_ROLE = "Answer the request using the entries."
