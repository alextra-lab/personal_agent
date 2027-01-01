"""Tests for the model view of driver 1: the allow-list, neutral texts, rendered prompts (FRE-2040)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from scripts.lab.core.wire import Catalog
from scripts.lab.two_models import texts
from scripts.lab.two_models.fake import dry_tasks, write_dry_scenario
from scripts.lab.two_models.scenario import Scenario, ScenarioError, load_scenario
from scripts.lab.two_models.view import (
    PROMPT_NAMES,
    PromptBook,
    ViewParts,
    config_sheet,
    render_all,
    view_parts,
)

# Words that would push a model toward one design or one opinion. The texts of the script name none.
BIASED_WORDS = (
    "reader",
    "assistant",
    "helper",
    "main model",
    "slow",
    "better at",
    "worse",
    "should use",
)


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog()


@pytest.fixture()
def scenario_dir(tmp_path: Path) -> Path:
    write_dry_scenario(tmp_path / "scenario")
    return tmp_path / "scenario"


def test_the_view_parts_are_the_allow_list() -> None:
    assert set(ViewParts.__dataclass_fields__) == {
        "sheet",
        "present_jobs",
        "owner_rule",
        "cues",
        "goals_text",
        "score_text",
        "seed_plans",
        "practice",
        "settings",
        "time_limit_s",
        "search_per_phase",
    }


def test_a_prompt_holds_only_practice_tasks(scenario_dir: Path, catalog: Catalog) -> None:
    loaded = load_scenario(scenario_dir)
    parts = view_parts(loaded, catalog)
    assert {t.id for t in parts.practice} == {"p1", "p2", "p3"}
    hidden = [t for t in dry_tasks()[0] if t.set != "practice"]
    assert hidden
    book = PromptBook(parts)
    prompts = [
        book.p0_ask("glimmer", 0, 0, "", "", [t.id for t in parts.practice]),
        book.p1_ideas_plain("glimmer", "", "", ""),
        book.p2_propose("qwen4", 1, "", "", "", ""),
        book.p2_trial_target(parts.practice[0], "x"),
        book.plan_step(parts.seed_plans["reader"].steps[0], parts.practice[0], {}, {}),
    ]
    for prompt in prompts:
        for task in hidden:
            assert task.request not in prompt.text()
            assert task.entries[0].text not in prompt.text()


def test_the_scenario_file_refuses_a_section_that_must_not_reach_the_models(
    scenario_dir: Path,
) -> None:
    data = json.loads((scenario_dir / "scenario.json").read_text())
    for forbidden in ("our_profile", "earlier_results", "example_plans", "limits_of_the_spec"):
        with pytest.raises(ValidationError):
            Scenario.model_validate(data | {forbidden: "text"})


def test_a_key_that_fails_its_own_samples_stops_the_load(scenario_dir: Path) -> None:
    path = scenario_dir / "tasks" / "p1.json"
    task = json.loads(path.read_text())
    task["key"]["facts"][0]["bad"] = [
        "The capacity is 40 units."
    ]  # the pattern matches a bad sample
    path.write_text(json.dumps(task))
    with pytest.raises(ScenarioError, match="a bad sample passes"):
        load_scenario(scenario_dir)


def test_the_configuration_sheet_comes_from_catalog_fields(catalog: Catalog) -> None:
    sheet = config_sheet(catalog, "note")
    glimmer, qwen4 = catalog.definition("glimmer"), catalog.definition("qwen4")
    assert glimmer.id in sheet and qwen4.id in sheet
    assert str(glimmer.quantization) in sheet and str(qwen4.quantization) in sheet
    assert "top_k 64" in sheet and "presence_penalty 1.5" in sheet
    # the sheet has values only. The comments of the catalog hold opinions and stay out of it.
    for opinion in ("slower", "times", "trial", "faster"):
        assert opinion not in sheet


def test_the_script_texts_are_neutral() -> None:
    strings = {
        name: value
        for name, value in vars(texts).items()
        if name.isupper() and isinstance(value, str)
    }
    assert len(strings) > 40
    for name, value in strings.items():
        for word in BIASED_WORDS:
            assert word not in value.lower(), (name, word)


def test_the_plan_format_example_holds_placeholders_only() -> None:
    assert "<glimmer or qwen4>" in texts.PLAN_EXAMPLE
    assert json.loads(
        texts.PLAN_EXAMPLE.replace("<glimmer or qwen4>", "glimmer").replace(
            "<text, notes, entry_numbers or verdict>", "text"
        )
    )


def test_render_writes_every_prompt_of_the_scenario(
    scenario_dir: Path, tmp_path: Path, catalog: Catalog
) -> None:
    parts = view_parts(load_scenario(scenario_dir), catalog)
    written = render_all(parts, tmp_path / "rendered")
    names = {p.stem for p in written}
    assert set(PROMPT_NAMES) - {"plan_step"} <= names
    assert {"plan_step--reader--pick", "plan_step--reader--write"} <= names
    step_two = (tmp_path / "rendered" / "plan_step--reader--write.txt").read_text()
    assert "Output of" not in step_two  # the rendering of a step shows what the step sees
    assert texts.STEP_SYSTEM.format(you="glimmer") in step_two
    for path in written:
        text = path.read_text()
        assert "KeyError" not in text


def test_the_file_tool_text_has_no_doubled_braces(scenario_dir: Path, catalog: Catalog) -> None:
    parts = view_parts(load_scenario(scenario_dir), catalog)
    system = PromptBook(parts).p0_ask("glimmer", 0, 0, "", "", []).system
    assert "{{" not in system and "}}" not in system


def test_the_task_text_gives_the_number_of_points_for_each_task_kind(
    scenario_dir: Path, catalog: Catalog
) -> None:
    parts = view_parts(load_scenario(scenario_dir), catalog)
    system = PromptBook(parts).p1_exchange("glimmer", "x", "y", "z").system
    assert "fact questions (each needs 2 to 5 facts)" in system
    assert "A study task or a writing task has 6 to 11 key points." in system
    assert "a question that needs 2 to 5 facts" not in system
    assert "{" not in texts.task_form()
    for word in BIASED_WORDS:
        assert word not in texts.task_form().lower()


def test_a_scenario_can_name_a_term_list(scenario_dir: Path) -> None:
    (scenario_dir / "terms.txt").write_text("Quindle\n\n 1903 \nR/9\n")
    path = scenario_dir / "scenario.json"
    data = json.loads(path.read_text())
    before = load_scenario(scenario_dir)
    assert before.plan_terms is None
    data["plan_terms_file"] = "terms.txt"  # relative to the scenario folder
    path.write_text(json.dumps(data))
    loaded = load_scenario(scenario_dir)
    assert loaded.plan_terms == ("Quindle", "1903", "R/9")
    assert loaded.digest != before.digest
    (scenario_dir / "terms.txt").write_text("Quindle\n")
    assert load_scenario(scenario_dir).digest != loaded.digest  # a new list is a new scenario
    data["plan_terms_file"] = str((scenario_dir / "terms.txt").resolve())  # absolute
    path.write_text(json.dumps(data))
    assert load_scenario(scenario_dir).plan_terms == ("Quindle",)
    (scenario_dir / "terms.txt").write_text("\n \n")
    with pytest.raises(ScenarioError, match="empty"):
        load_scenario(scenario_dir)
    data["plan_terms_file"] = "missing.txt"
    path.write_text(json.dumps(data))
    with pytest.raises(ScenarioError, match="cannot be read"):
        load_scenario(scenario_dir)
