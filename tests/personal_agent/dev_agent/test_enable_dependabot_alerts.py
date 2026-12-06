# ruff: noqa: D101, D102, D107
"""The one-time step that turns on Dependabot alerts for the existing job repo (FRE-1832, AC-2).

GitHub is a fake that records each call. No call reaches GitHub and no database is used.
"""

from __future__ import annotations

import pytest
from scripts.enable_dependabot_alerts_fre1832 import DEFAULT_REPOS, check_repo, run

from personal_agent.dev_agent.github_app import REPO_NAME
from personal_agent.exceptions import DevAgentRepoError

REPO = "script-akamai-appsec-inventory-ba429b51"
REFUSED = "GitHub Dependabot alerts failed with HTTP 403"


class FakeGitHub:
    """A repo set with alerts off. ``enable`` turns them on, unless ``refuse`` is set."""

    def __init__(self, *, on: set[str] | None = None, refuse: bool = False) -> None:
        self.on = set(on or ())
        self.refuse = refuse
        self.calls: list[tuple[str, str]] = []

    async def dependabot_alerts_enabled(self, name: str) -> bool:
        self.calls.append(("read", name))
        return name in self.on

    async def enable_dependabot_alerts(self, name: str) -> None:
        self.calls.append(("enable", name))
        if self.refuse:
            raise DevAgentRepoError(REFUSED)
        self.on.add(name)


def test_the_default_list_is_the_one_existing_repo() -> None:
    assert DEFAULT_REPOS == (REPO,)
    assert REPO_NAME.match(REPO)


@pytest.mark.parametrize("bad", ["../x", "a/b-12345678", "page-1234ABCD", "page-12345678\n", ""])
def test_a_bad_name_is_refused(bad: str) -> None:
    with pytest.raises(ValueError, match="repo name"):
        check_repo(bad)


@pytest.mark.asyncio
class TestRun:
    async def test_the_dry_run_reads_and_never_enables(self) -> None:
        github = FakeGitHub()
        lines, ok = await run(github, [REPO], apply=False)
        assert github.calls == [("read", REPO)]
        assert ok
        assert lines == [f"{REPO}: alerts are off; --apply turns them on"]

    async def test_apply_enables_and_reads_back_on(self) -> None:
        github = FakeGitHub()
        lines, ok = await run(github, [REPO], apply=True)
        assert github.calls == [("read", REPO), ("enable", REPO), ("read", REPO)]
        assert ok
        assert lines == [f"{REPO}: alerts were off; enabled; read shows them on"]

    async def test_a_repo_with_alerts_on_is_not_called_again(self) -> None:
        github = FakeGitHub(on={REPO})
        lines, ok = await run(github, [REPO], apply=True)
        assert github.calls == [("read", REPO)]
        assert ok
        assert lines == [f"{REPO}: alerts are on already"]

    async def test_a_refusal_is_reported_and_fails_the_run(self) -> None:
        github = FakeGitHub(refuse=True)
        lines, ok = await run(github, [REPO], apply=True)
        assert not ok
        assert lines == [f"{REPO}: FAILED DevAgentRepoError: {REFUSED}"]

    async def test_a_put_that_leaves_the_alerts_off_fails_the_run(self) -> None:
        class Stuck(FakeGitHub):
            async def enable_dependabot_alerts(self, name: str) -> None:
                self.calls.append(("enable", name))

        lines, ok = await run(Stuck(), [REPO], apply=True)
        assert not ok
        assert "still off" in lines[0]

    async def test_one_failure_does_not_stop_the_other_repos(self) -> None:
        other = "script-other-tool-12345678"

        class OneRefused(FakeGitHub):
            async def enable_dependabot_alerts(self, name: str) -> None:
                if name == REPO:
                    self.calls.append(("enable", name))
                    raise DevAgentRepoError(REFUSED)
                await super().enable_dependabot_alerts(name)

        lines, ok = await run(OneRefused(), [REPO, other], apply=True)
        assert not ok
        assert "FAILED" in lines[0]
        assert "read shows them on" in lines[1]

    async def test_a_bad_name_stops_before_any_call(self) -> None:
        github = FakeGitHub()
        with pytest.raises(ValueError, match="repo name"):
            await run(github, ["../evil"], apply=True)
        assert github.calls == []
