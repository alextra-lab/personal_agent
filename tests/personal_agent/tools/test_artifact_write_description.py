"""FRE-1870: the artifact_write description pins the build-a-page publish rule.

A stored owner stance says "prefers explicit request before creation". A request to build a page
is itself that explicit request, so the description tells the model to publish a built page in the
same turn, without asking first. It keeps "publish only when asked" for other content. The test
reads the description only: it needs no substrate.
"""

from __future__ import annotations

from personal_agent.tools.artifact_tools import artifact_write_tool

_BUILD_RULE = (
    "When the owner asks you to build or make a page, that request is the explicit request for "
    "an artifact: publish the finished page in the same turn, without asking first."
)
_OTHER_RULE = "For other content, publish only when the owner asks."


def test_description_says_a_build_request_is_the_explicit_request() -> None:
    """The build rule is in the description."""
    assert _BUILD_RULE in artifact_write_tool.description


def test_description_keeps_publish_only_when_asked_for_other_content() -> None:
    """The standing preference stays for other content."""
    assert _OTHER_RULE in artifact_write_tool.description


def test_description_still_sends_unfinished_html_to_artifact_draft() -> None:
    """The pointer to artifact_draft for unfinished HTML stays."""
    assert "artifact_draft" in artifact_write_tool.description
