"""FRE-1582: abbreviated long options, ``curl -w %output{}`` and ``rg --hostname-bin`` ask.

Every command here is judged by the production rules in ``config/governance/permissions.yaml``,
in mode NORMAL.

Evidence of what the installed binaries do (AC-2). The gateway image (``Dockerfile.gateway``,
Debian trixie) installs ``git`` and ``curl`` from apt. It installs no ``rg``: the ``bash(rg *)``
rule applies on a developer machine (``make dev``) and in any image that adds ripgrep. The
probes ran on a Debian trixie host with the versions below, against a scratch repository.

* git 2.47.3 rejects each abbreviated option below. ``git log --outp=x`` gives
  ``fatal: unrecognized argument: --outp=x``. ``git diff --ext-dif`` prints the usage text and
  exits 129 (``git diff --sta`` does the same, so ``git diff`` accepts no abbreviation at all).
* curl 8.14.1 rejects ``--outp`` and ``--variab`` (``curl: option --outp: is unknown``). It
  accepts ``-w '%output{FILE}'`` and ``--expand-data``, so these two forms are real. The
  ``curl_read`` parser already refuses both (FRE-1583, which came after this ticket).
* ripgrep 14.1.1 rejects each abbreviation (``rg: unrecognized flag --pr``). It accepts
  ``--hostname-bin=PROG``: the program runs when ripgrep builds a hyperlink.

The rules ask for the abbreviations of git and rg as well. Asking costs a card on a form that
fails today. It keeps the rule closed if a later git or ripgrep accepts the prefix.
"""

from __future__ import annotations

import pytest

from personal_agent.governance.permissions import evaluate_permission, load_permission_rules

_RULES = load_permission_rules()


def _decision(command: str) -> str:
    return evaluate_permission("bash", {"command": command}, "NORMAL", _RULES).decision


# Forms that the installed binary accepts or that run a program: the rule must ask.
_RG_HOSTNAME_BIN = [
    "rg --hostname-bin prog --hyperlink-format default x",
    "rg --hostname-bin=prog x",
    "rg --hyperlink-format default --hostname-bin=prog x",
]
# Abbreviations: the installed binaries reject these (see the module text). They ask anyway.
_ABBREVIATED = [
    "git log --outp=x",
    "git log --outp x",
    "git log --outpu=/tmp/x",
    "git diff --ext-dif",
    "git diff --ext-d",
    "git diff --ext",
    "git diff --ext-diff=x",
    "rg --pr=cat x",
    "rg --pr cat x",
    "rg --hostname-b=prog x",
    "rg --hostname-bi prog x",
]
# Already ask on main: FRE-1583 limits curl to a parsed read request. Pinned here so that a
# change to the parser cannot reopen the three curl forms of the ticket.
_CURL_ASKS = [
    "curl --outp /x http://es-read:9200/",
    "curl --outp=/x http://es-read:9200/",
    "curl --output-d /x http://es-read:9200/",
    "curl -w '%output{/x}hi' http://es-read:9200/",
    "curl --write-out '%output{/x}hi' http://es-read:9200/",
    "curl --write-out='%output{/x}hi' http://es-read:9200/",
    "curl --variable %HOME --expand-data '{{HOME}}' http://es-read:9200/_search",
    "curl --variable=%HOME --expand-data '{{HOME}}' -X POST http://es-read:9200/_search",
    "curl --variab %HOME http://es-read:9200/_search",
]


@pytest.mark.parametrize("command", _RG_HOSTNAME_BIN)
def test_rg_hostname_bin_asks(command: str) -> None:
    """``rg --hostname-bin`` runs a program, so it asks as ``--pre`` does."""
    assert _decision("rg --pre sh x") == "ask"
    assert _decision(command) == "ask"


@pytest.mark.parametrize("command", _ABBREVIATED)
def test_an_abbreviated_option_asks(command: str) -> None:
    """A prefix of ``--output``, ``--ext-diff``, ``--pre`` or ``--hostname-bin`` asks."""
    assert _decision(command) == "ask"


@pytest.mark.parametrize("command", _CURL_ASKS)
def test_the_curl_forms_ask(command: str) -> None:
    """The curl forms of the ticket ask: the parser lists read options and nothing else."""
    assert _decision(command) == "ask"


def test_no_curl_allow_rule_exists() -> None:
    """Only ``curl_read`` can allow curl, so the parser's option list is the whole curl gate."""
    first_words = {rule.bash_words[0] for rule in _RULES.allow if rule.bash_words}
    assert "curl" not in first_words


@pytest.mark.parametrize(
    "command",
    [
        "rg foo",
        "rg -n --pre-glob '*.md' foo docs",
        "rg --hyperlink-format default foo",
        "rg --hidden --glob '*.py' foo",
        "git log --oneline -5",
        "git log --pretty=oneline -3",
        "git diff --stat HEAD",
        "git diff --no-ext-diff",
        "git diff --output-indicator-new='>'",
        "git status --porcelain",
        "git diff HEAD",
    ],
)
def test_plain_use_still_allows(command: str) -> None:
    """The plain rows of the FRE-1572 and FRE-1574 tables stay ``allow``."""
    assert _decision(command) == "allow"
