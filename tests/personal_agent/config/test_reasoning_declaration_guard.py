"""FRE-1007 — the reasoning declaration is mandatory and verified against provider truth.

The guard does not compare a declared ``reasoning_effort`` against a hand-written
table of what each vendor accepts. It runs the declared value through **litellm's
own transformation** for that exact model, together with the deployment's other
declared parameters, and requires a real result. That single predicate is what
separates a wired field from an effective one:

* an effort litellm *drops* for a model is decorative — the request goes out bare
  and the provider default applies (``none`` on Anthropic);
* an effort litellm *rejects* for a model is an outage (any effort above ``none``
  beside ``gpt-5.4-mini``'s pinned ``temperature: 0.0``).

Both failure modes are real values that a reviewer would have accepted on sight,
which is why the guard asks the transformation rather than a human.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from personal_agent.config.config_guard import (
    _load_yaml,
    _project_default_mode,
    _reachable_llm_deployment_keys,
    check_reasoning_declaration,
    load_matrix,
    run_all_checks,
)
from tests._helpers.litellm_capability import pinned_litellm_capabilities

_FIXTURES = Path(__file__).resolve().parent / "fixtures"
_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _pin_capabilities() -> Iterator[None]:
    """Litellm's capability map is fetched from GitHub; these assertions must not be.

    Without this, every reasoning-shape assertion below silently tests whether the
    CI host had egress at process start rather than what it claims to test.
    """
    with pinned_litellm_capabilities():
        yield


def _checks(root: Path, name: str) -> list[str]:
    """Return the messages of every finding named *name* under *root*."""
    return [f.message for f in check_reasoning_declaration(root) if f.check == name]


class TestProviderWireShape:
    """The §2 measurement table, pinned.

    This is the instrument the guard depends on. If litellm's mapping moves, this
    fails loudly rather than silently changing what the guard requires of us.
    """

    def test_sonnet_effort_becomes_adaptive_thinking_plus_output_config(self) -> None:
        from personal_agent.config.config_guard import reasoning_wire_shape

        shape, error = reasoning_wire_shape("claude-sonnet-5", "anthropic", {}, "high")
        assert error is None
        # FRE-1625: litellm >= 1.100 also asks for summarized thinking; without
        # it Anthropic returns a blank thinking block (litellm #37979).
        assert shape == {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "high"},
        }

    def test_openai_effort_becomes_a_flat_parameter(self) -> None:
        """Same declared field, a different wire shape — the ticket's core claim."""
        from personal_agent.config.config_guard import reasoning_wire_shape

        shape, error = reasoning_wire_shape("gpt-5.4-mini", "openai", {"temperature": 0.0}, "none")
        assert error is None
        assert shape["reasoning_effort"] == "none"
        assert "thinking" not in shape

    def test_none_is_dropped_on_a_budget_thinking_anthropic_model(self) -> None:
        """``none`` satisfies the letter of the rule while sending nothing."""
        from personal_agent.config.config_guard import reasoning_wire_shape

        shape, error = reasoning_wire_shape("claude-haiku-4-5-20251001", "anthropic", {}, "none")
        assert error is None
        assert shape == {}

    def test_none_is_sent_as_disabled_thinking_on_an_adaptive_anthropic_model(self) -> None:
        """litellm 1.114.2 (FRE-1937): ``none`` is no longer dropped there; 1.106.0 dropped it."""
        from personal_agent.config.config_guard import reasoning_wire_shape

        shape, error = reasoning_wire_shape("claude-sonnet-5", "anthropic", {}, "none")
        assert error is None
        assert shape == {"thinking": {"type": "disabled"}}

    def test_effort_beside_pinned_temperature_zero_is_rejected_by_the_provider(self) -> None:
        """The failure that would have been an outage, not a cost change."""
        from personal_agent.config.config_guard import reasoning_wire_shape

        _shape, error = reasoning_wire_shape(
            "gpt-5.4-mini", "openai", {"temperature": 0.0}, "medium"
        )
        assert error is not None
        assert "temperature" in error


class TestUnknownIsNotTheSameAsForbidden:
    """The bug that refused to boot the application, pinned as a regression.

    litellm's per-model capability flags come from a map fetched from GitHub at
    import, with a bundled fallback that does not list newer models — today it has
    no entry for ``claude-sonnet-5``. In that state litellm reports every reasoning
    parameter unsupported, ``thinking`` included. The first cut of this guard read
    that as "the provider forbids a declaration" and emitted
    ``reasoning_undeclarable_binding`` for every Anthropic producer, which made
    ``load_app_config()`` raise on any host whose egress reached Anthropic but not
    GitHub. "I cannot verify" must never become "you are wrong".
    """

    def test_an_unknown_model_reports_cannot_say_rather_than_unsupported(self) -> None:
        from personal_agent.llm_client.reasoning import provider_reasoning_support

        assert provider_reasoning_support("a-model-litellm-never-heard-of", "anthropic") is None

    def test_a_provider_with_no_lever_is_still_closed_without_a_third_check(self) -> None:
        """The loophole stays shut through the checks that ARE locally decidable.

        A role bound to a provider that carries no reasoning parameter cannot be
        caught by asking litellm (it reports the same "unsupported" for a model it
        has simply never seen). It does not need to be: with no declaration the
        binding fails `reasoning_declaration_missing` at safety class, and with one
        it fails `reasoning_declaration_rejected` in CI.
        """
        messages = _checks(_FIXTURES / "reasoning_undeclarable", "reasoning_declaration_missing")
        assert len(messages) == 1
        assert "qwen3.8-27b-ovh" in messages[0]

    def test_verification_findings_are_policy_so_they_never_block_boot(self) -> None:
        """Only locally-decidable facts may refuse a boot."""
        network_dependent = {
            "reasoning_declaration_rejected",
            "reasoning_declaration_ineffective",
        }
        for fixture in ("reasoning_ineffective", "reasoning_rejected"):
            for finding in check_reasoning_declaration(_FIXTURES / fixture):
                if finding.check in network_dependent:
                    assert finding.severity == "policy", finding

    def test_inability_to_verify_is_reported_rather_than_passing_silently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A green check that verified nothing is worse than a red one.

        On a CI runner that cannot reach litellm's capability map, every
        Anthropic-bound deployment would otherwise produce zero findings and the
        run would go green having checked nothing — the same
        declared-but-never-reaches-the-wire failure this guard exists to catch,
        escaping boot and CI at once.
        """
        import personal_agent.config.config_guard as guard

        monkeypatch.setattr(
            guard, "_check_one_reasoning_declaration", guard._check_one_reasoning_declaration
        )
        monkeypatch.setattr(
            "personal_agent.llm_client.reasoning.provider_reasoning_support",
            lambda model_id, provider: None,
        )
        findings = check_reasoning_declaration(_REPO_ROOT)
        unverified = [f for f in findings if f.check == "reasoning_declaration_unverified"]
        assert unverified, "an unverifiable declaration must be reported, not skipped"
        assert all(f.severity == "policy" for f in unverified), "must never block a boot"

    def test_missing_declaration_stays_safety_so_it_does_block_boot(self) -> None:
        """The ticket's core demand survives the severity split."""
        findings = check_reasoning_declaration(_FIXTURES / "reasoning_undeclared")
        missing = [f for f in findings if f.check == "reasoning_declaration_missing"]
        assert missing and all(f.severity == "safety" for f in missing)


class TestTheTwoCompanionListsAgree:
    """The companion-field list is stated twice; this is what keeps it one list.

    ``config_guard`` restates it rather than importing it, so that reading the
    catalog never pulls the litellm SDK onto the settings-import path. Two
    literals can drift, so the guarantee has to be a test rather than a comment.
    """

    def test_config_guard_and_llm_client_declare_the_same_companions(self) -> None:
        from personal_agent.config.config_guard import _WIRE_COMPANION_FIELDS
        from personal_agent.llm_client.reasoning import WIRE_COMPANION_FIELDS

        assert _WIRE_COMPANION_FIELDS == WIRE_COMPANION_FIELDS


class TestRealRepoIsClean:
    """Every role-bound llm deployment declares, effectively, on the real repo."""

    def test_reasoning_check_is_clean(self) -> None:
        assert check_reasoning_declaration(_REPO_ROOT) == []

    def test_whole_guard_stays_clean(self) -> None:
        assert run_all_checks(_REPO_ROOT) == []


class TestSeededNegatives:
    """AC-1/AC-4 — proven by planting each violation and watching it fail."""

    def test_undeclared_bound_producer_fails(self) -> None:
        messages = _checks(_FIXTURES / "reasoning_undeclared", "reasoning_declaration_missing")
        assert len(messages) == 1
        assert "claude_sonnet" in messages[0]

    def test_decorative_declaration_fails(self) -> None:
        """``none`` on a budget-thinking Anthropic model — present in config, absent from the request."""
        messages = _checks(_FIXTURES / "reasoning_ineffective", "reasoning_declaration_ineffective")
        assert len(messages) == 1
        assert "sends nothing" in messages[0]

    def test_provider_rejected_declaration_fails(self) -> None:
        messages = _checks(_FIXTURES / "reasoning_rejected", "reasoning_declaration_rejected")
        assert len(messages) == 1
        assert "temperature" in messages[0]

    def test_thinking_disable_on_a_cloud_tool_model_fails(self) -> None:
        messages = _checks(
            _FIXTURES / "thinking_disable_tool_model", "thinking_disable_on_tool_model"
        )
        assert len(messages) == 1

    def test_local_qwen_thinking_disable_stays_legal(self) -> None:
        """The mechanism, not the misuse — the ticket scopes the prohibition itself."""
        assert not _checks(_REPO_ROOT, "thinking_disable_on_tool_model")

    def test_effort_on_a_local_deployment_is_a_vocabulary_mismatch(self) -> None:
        """Never sent on the local path — it would read as configured while doing nothing."""
        messages = _checks(
            _FIXTURES / "reasoning_vocabulary_mismatch", "reasoning_vocabulary_mismatch"
        )
        assert len(messages) == 1

    @pytest.mark.parametrize(
        "fixture",
        [
            "reasoning_undeclared",
            "reasoning_ineffective",
            "reasoning_rejected",
            "thinking_disable_tool_model",
            "reasoning_vocabulary_mismatch",
        ],
    )
    def test_cli_exits_nonzero_on_each_seeded_negative(self, fixture: str) -> None:
        from scripts.check_config import main

        assert main(["--root", str(_FIXTURES / fixture)]) == 1


class TestProjectDefaultModeOntoPreD3aShape:
    """ADR-0145 D3a's ``_project_default_mode`` shim — every dialect's own
    thinking lever must register as a declaration, not just llamacpp_qwen's
    ``enable_thinking`` (codex plan-review caught the missing ``budget_tokens``
    branch on the first pass: anthropic_budget's own lever, silently dropped,
    would have made a real declaration read as a missing one).
    """

    @staticmethod
    def _deployment(modes: dict[str, object]) -> dict[str, object]:
        return {
            "provider": "anthropic",
            "default_mode": "default",
            "modes": modes,
        }

    def test_budget_tokens_registers_as_a_thinking_declaration(self) -> None:
        projected = self._project_default_mode_deployment({"budget_tokens": 1024})
        assert projected["_dialect_thinking_declared"] is True

    def test_enable_thinking_still_registers(self) -> None:
        """Regression guard — the fix must not disturb the existing llamacpp_qwen branch."""
        projected = self._project_default_mode_deployment({"enable_thinking": True})
        assert projected["_dialect_thinking_declared"] is True

    def test_empty_mode_registers_no_declaration(self) -> None:
        projected = self._project_default_mode_deployment({})
        assert "_dialect_thinking_declared" not in projected

    def _project_default_mode_deployment(self, mode_body: dict[str, object]) -> dict[str, object]:
        return _project_default_mode(self._deployment({"default": mode_body}))


class TestOpenSelectionWalksEverySelectableEntry:
    """FRE-1441 AC-1/AC-2 (ADR-0145 D3b, FRE-1421 F15) — an `open` role's picker
    offers every kind: llm catalog entry, not only the one its own binding
    names. The guard used to walk only ``bindings:``, so a model reachable
    solely through open selection — ``qwen3.8-27b-ovh``, which no binding
    names — passed by never being asked.
    """

    def test_the_real_repos_kind_llm_entries_are_all_reachable(self) -> None:
        """AC-1 — every entry the primary picker can offer is in the walked set.

        ADR-0145 D1 (FRE-1445) deleted the two local `-instruct` twins, dropping
        the reachable set from eight entries to six. FRE-1517 added the two MTPLX
        study deployments, raising it to eight. FRE-1517 stage 2 added the Gemma
        study deployment, raising it to nine. FRE-1625 added gpt-6-luna,
        gpt-6.1-sol and claude_haiku_5_5, raising it to twelve. FRE-1631 added
        claude_sonnet_5_5, raising it to thirteen. FRE-1680 added glm-5.3-scaleway
        and deepseek-v4.1-flash-scaleway, raising it to fifteen. FRE-1804 added
        qwen4-35b-a3b, raising it to sixteen. FRE-1818 removed the four old local entries
        (qwen3.6, the two MTPLX deployments and Gemma), lowering it to twelve.
        FRE-1909 added the nemochonk study entry (bound to no role), raising it to thirteen.
        FRE-1970 removed qwen3.8-flash-next, lowering it to twelve.
        FRE-2020 added muse-glimmer-1.5 (selectable, bound to no role), raising it to thirteen.
        FRE-2047 added the three Nextbit entries (selectable, bound to no role), raising it to
        sixteen. FRE-2044 added claude_sonnet_5_6, claude_opus_5_6 and gpt-6.2-sol (selectable, bound to
        no role), raising it to nineteen. FRE-2049 removed qwen3.8-27b-ovh, claude_sonnet_5_5 and claude_haiku,
        lowering it to sixteen.
        """
        catalog = _load_yaml(_REPO_ROOT / "config" / "models.yaml")
        bindings = load_matrix(_REPO_ROOT).get("bindings")
        assert isinstance(bindings, dict)
        reachable = _reachable_llm_deployment_keys(catalog["models"], bindings)
        assert reachable == {
            "qwen4-35b-a3b",
            "nemochonk",
            "muse-glimmer-1.5",
            "claude_sonnet",
            "gpt-5.4-mini",
            "gpt-6-luna",
            "gpt-6.1-sol",
            "claude_haiku_5_5",
            "glm-5.3-scaleway",
            "deepseek-v4.1-flash-scaleway",
            "muse-glimmer-1.5-nextbit",
            "qwen4-35b-nextbit",
            "deepseek-v4.1-flash-nextbit",
            "claude_sonnet_5_6",
            "claude_opus_5_6",
            "gpt-6.2-sol",
        }

    def test_an_open_selectable_unbound_model_is_walked_and_clean(self) -> None:
        """The walk must not false-flag a properly declared, unbound entry."""
        assert check_reasoning_declaration(_FIXTURES / "open_selection_covered") == []

    def test_an_open_selectable_unbound_model_fails_when_undeclared(self) -> None:
        """AC-2 — the seeded negative: this is the exact model that passes today."""
        messages = _checks(_FIXTURES / "open_selection_uncovered", "reasoning_declaration_missing")
        assert len(messages) == 1
        assert "qwen3.8-27b-ovh" in messages[0]


class TestThinkingBudgetTokensNoLongerSatisfies:
    """FRE-1441 AC-5 — ``thinking_budget_tokens`` left the local dialect under
    ADR-0145 D3a and is no longer a declaration this guard accepts. Neither
    schema declares the field any more, so only a raw-YAML read (this guard's
    own, and the pre-D3a-shaped fixture below) can even carry it.
    """

    def test_a_local_deployment_declaring_only_the_stale_field_fails(self) -> None:
        messages = _checks(
            _FIXTURES / "stale_local_thinking_field", "reasoning_declaration_missing"
        )
        assert len(messages) == 1
        assert "local_only" in messages[0]


class TestThinkingDisabledCheckIsNotTheDeclaredCheck:
    """FRE-1441 self-review (feature-dev:code-reviewer) — `_dialect_thinking_declared`
    is true for ANY explicit thinking choice (``enable_thinking: true`` included,
    and any ``budget_tokens`` value), not only a disable. `thinking_disable_on_
    tool_model` must key on the actual disable signal, or a Haiku deployment
    correctly declaring `budget_tokens` (thinking ON, with a budget) on a
    tool-using role would be false-flagged as though thinking were disabled.
    """

    def test_budget_tokens_with_tools_is_not_flagged_as_disabled(self) -> None:
        assert not _checks(
            _FIXTURES / "anthropic_budget_thinking_on_with_tools",
            "thinking_disable_on_tool_model",
        )
        assert (
            check_reasoning_declaration(_FIXTURES / "anthropic_budget_thinking_on_with_tools") == []
        )


class TestInheritSentinelResolvesToPrimary:
    """ADR-0145 D1 (FRE-1443 AC-4) — `inherit` must not silently drop a role
    from coverage. `deployment_key = binding.get("deployment")` used to hit
    `models.get("inherit")` -> None and `continue`, the exact "looks like a
    dangling binding" branch this guard exists to catch — just reached
    through the sentinel instead of a typo.
    """

    def test_sub_agent_binding_is_still_checked_by_name(self) -> None:
        """The guard resolves inherit and checks the RESOLVED model, not merely boots.

        Both `primary` and `sub_agent` land on the same undeclared deployment,
        so both role labels must appear in `reasoning_declaration_missing`
        findings — proving sub_agent was actually evaluated, not skipped.
        """
        messages = _checks(_FIXTURES / "inherit_binding_reasoning", "reasoning_declaration_missing")
        assert any("role 'primary'" in m for m in messages)
        assert any("role 'sub_agent'" in m for m in messages)
        assert any("claude_sonnet" in m for m in messages)

    def test_unresolvable_inherit_is_reported_not_silently_skipped(self) -> None:
        """No `primary` binding to resolve against — a finding, not silence."""
        messages = _checks(
            _FIXTURES / "inherit_binding_unresolvable",
            "reasoning_declaration_inherit_unresolvable",
        )
        assert len(messages) == 1
        assert "sub_agent" in messages[0]

    def test_a_properly_declared_inherit_target_is_clean(self) -> None:
        """The positive case: inherit resolving to a compliant deployment stays clean."""
        assert check_reasoning_declaration(_FIXTURES / "inherit_binding_covered") == []


class TestAnthropicBudgetHasNoReasoningLever:
    """FRE-1441 (ADR-0145 D3b/D6) — anthropic_budget (Claude Haiku's dialect) has
    no field that expresses reasoning depth at all, so an undeclared thinking
    value there is the vendor's own documented "no thinking" default, not the
    unrequestable-default footgun this guard exists to catch on OVH. Walking
    this model (it is open-selectable, like qwen3.8-27b-ovh) must not demand a
    declaration the dialect cannot express.
    """

    def test_an_anthropic_budget_model_with_no_declaration_is_exempt(self) -> None:
        assert check_reasoning_declaration(_FIXTURES / "anthropic_budget_exempt") == []


def _safety(root: Path, *, verify_wire: bool) -> set[tuple[str, str]]:
    """The safety findings of the reasoning check under *root*, as ``(check, message)`` pairs."""
    return {
        (f.check, f.message)
        for f in check_reasoning_declaration(root, verify_wire=verify_wire)
        if f.severity == "safety"
    }


class TestBootPathDoesNotAskLitellm:
    """FRE-1982 — the boot path keeps the safety findings and never loads the SDK for them.

    ``enforce_reasoning_declaration`` raises on safety findings only. Everything the check
    asks litellm yields policy findings, so a boot that asks anyway loads about 200 MB for
    findings it then drops. ``verify_wire=False`` stops before that part. These tests pin
    that the safety result stays the same.
    """

    @pytest.mark.parametrize(
        "root",
        [_REPO_ROOT, *sorted(p for p in _FIXTURES.iterdir() if p.is_dir())],
        ids=lambda p: p.name,
    )
    def test_safety_findings_do_not_depend_on_the_litellm_probe(self, root: Path) -> None:
        assert _safety(root, verify_wire=False) == _safety(root, verify_wire=True)

    def test_the_seeded_safety_negatives_still_fail_without_the_probe(self) -> None:
        """A guard that finds nothing is not proved by a clean run: plant the violation."""
        missing = [
            f.check
            for f in check_reasoning_declaration(
                _FIXTURES / "reasoning_undeclared", verify_wire=False
            )
        ]
        assert "reasoning_declaration_missing" in missing

    @pytest.mark.parametrize("fixture", ["reasoning_ineffective", "reasoning_rejected"])
    def test_policy_findings_need_the_probe_and_the_default_keeps_them(self, fixture: str) -> None:
        root = _FIXTURES / fixture
        assert [f.severity for f in check_reasoning_declaration(root)] == ["policy"]
        assert check_reasoning_declaration(root, verify_wire=False) == []

    def test_without_the_probe_litellm_is_not_asked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _fail(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("the boot path must not ask litellm")

        monkeypatch.setattr("personal_agent.llm_client.reasoning.provider_reasoning_support", _fail)
        monkeypatch.setattr("personal_agent.llm_client.reasoning.reasoning_wire_shape", _fail)
        monkeypatch.setattr("personal_agent.config.config_guard.reasoning_wire_shape", _fail)
        check_reasoning_declaration(_REPO_ROOT, verify_wire=False)
        check_reasoning_declaration(_FIXTURES / "reasoning_rejected", verify_wire=False)
