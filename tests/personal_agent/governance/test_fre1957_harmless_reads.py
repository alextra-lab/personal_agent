# ruff: noqa: D103
"""FRE-1957: harmless reads run without an approval card (ADR-0156 D8.2 amendment).

The production rules in ``config/governance/permissions.yaml`` decide every case, in mode NORMAL
unless a test says otherwise. Part A runs the 24 command shapes that asked in December 2026
(rewritten with neutral names). Parts B to F hold the hostile tables of each new rule: a case
that writes, starts a program, reads a secret, reaches another host or hides an option must ask.
"""

from __future__ import annotations

import glob
import itertools
import os
import subprocess
from pathlib import Path

import pytest

from personal_agent.governance import bash_globs
from personal_agent.governance.bash_matcher import parse_bash
from personal_agent.governance.curl_request import (
    CurlRefusal,
    CurlRequest,
    parse_curl_request,
    path_matches,
)
from personal_agent.governance.permissions import (
    PermissionRuleError,
    evaluate_permission,
    load_permission_rules,
    parse_rules_document,
)

RULES = load_permission_rules()


def _decision(command: str, mode: str = "NORMAL") -> str:
    return evaluate_permission("bash", {"command": command}, mode, RULES).decision


# --------------------------------------------------------------------------------------
# A. The 24 real command shapes (session approvals of 2026-12-05 to 2026-12-23)
# --------------------------------------------------------------------------------------

_ES = "http://es-read:9200"
_FIELDS = "@timestamp,level,error,event_type,trace_id,component,tool_name,message"

# (command, expected, why it still asks). Names are neutral: no project folder, no sandbox id.
REAL_SHAPES: list[tuple[str, str, str]] = [
    (
        "find /app/agent_workspace/sandbox/0123abcd/tool -type f -exec ls -l {} \\; ; "
        "echo '--- grep ---'; grep -n 'v1\\|pageSize' /app/agent_workspace/sandbox/0123abcd/tool/a.py"
        " | head -30",
        "ask",
        "find -exec starts a program",
    ),
    (
        'cd /app/agent_workspace/inventory && grep -n -i -e "install" -e "wrapper" SPEC.md'
        ' | head -40; echo "--- total lines:"; wc -l SPEC.md',
        "ask",
        "cd is not on any list",
    ),
    (
        'cd /app/agent_workspace/inventory; echo "=== blocks ==="; grep -n "Get one" SPEC.md; '
        "sed -n '380,400p' SPEC.md; sed -n '405,425p' SPEC.md; grep -n \"v3\\.1\\.0\" SPEC.md",
        "ask",
        "cd is not on any list",
    ),
    (
        "cd /app/agent_workspace/inventory; echo \"=== head ===\"; sed -n '57,66p' SPEC.md; "
        "sed -n '449,450p' SPEC.md; grep -c \"All six\" SPEC.md; wc -l SPEC.md",
        "ask",
        "cd is not on any list",
    ),
    (
        "curl -sS -o /dev/null -w 'tempo /ready -> HTTP %{http_code}\\n' 'http://tempo:3200/ready' ;"
        " curl -sS -o /dev/null -w 'tempo / -> HTTP %{http_code}\\n' 'http://tempo:3200/' ; "
        "curl -fsS -X POST 'http://elasticsearch:9200/agent-captains-captures-*/_search?format=json'"
        " -H 'Content-Type: application/json' -d '{\"size\": 6}' | jq '.hits.hits[]._source'",
        "ask",
        "tempo / and the raw elasticsearch host are not listed",
    ),
    (
        "ls -la /workspace 2>&1; echo ---; ls /app 2>&1 | head; echo ---; echo $PWD; pwd",
        "allow",
        "",
    ),
    ("node /app/agent_workspace/counter/test_counter.mjs", "ask", "node runs a program"),
    (
        'which node nodejs; node --version 2>/dev/null || nodejs --version 2>/dev/null || echo "no node"',
        "allow",
        "",
    ),
    ("node /workspace/test-counter.js", "ask", "node runs a program"),
    ("ls -la /workspace 2>&1; pwd; ls -la", "allow", ""),
    (
        "mkdir -p /app/agent_workspace/counter && cp /dev/null /app/agent_workspace/counter/.keep"
        " && echo ok",
        "ask",
        "mkdir and cp write",
    ),
    ("node /app/agent_workspace/counter/test.js", "ask", "node runs a program"),
    (
        "id; whoami; hostname; uname -a; pwd; echo '--- /app ---'; ls /app; "
        "echo '--- /app/src ---'; ls /app/src 2>/dev/null | head -20; "
        "echo '--- env var NAMES only ---'; env | cut -d= -f1 | sort; "
        "echo '--- processes ---'; ps aux 2>/dev/null | head -15; df -h 2>/dev/null | head -10; "
        "free -m 2>/dev/null; head -5 /proc/1/cgroup 2>/dev/null",
        "ask",
        "env stays asking",
    ),
    (
        "echo '--- docker socket / CLI ---'; ls -la /run/docker.sock 2>&1; "
        "command -v docker python3 node git curl psql 2>&1; "
        'for d in /app /app/src /tmp; do if test -w "$d" 2>/dev/null; then echo "$d WRITABLE"; '
        'else echo "$d read-only"; fi; done; '
        "curl -s --max-time 5 http://es-read:9200/_cluster/health; echo; head -5 /app/src/x.py 2>&1",
        "ask",
        "a for loop and test",
    ),
    ("python3 --version; psql --version 2>&1 | head -1", "allow", ""),
    (
        'grep -rn "MERGE (\\|MATCH (\\|:Entity\\|label" /app/src/personal_agent/memory/*.py'
        ' | grep -iv "def \\|#" | head -25',
        "allow",
        "",
    ),
    (
        'grep -rn "es-read\\|ELASTICSEARCH_URL\\|NEO4J" /app/config/deployment.yaml 2>/dev/null | head;'
        ' echo ---; grep -rln "elasticsearch_url\\|neo4j_uri" /app/src/personal_agent/config/*.py'
        " | head -5",
        "allow",
        "",
    ),
    (
        f"curl -s '{_ES}/agent-logs-*/_mapping/field/{_FIELDS}' | jq -c 'to_entries[] | .key as "
        '$idx | .value[] | .mapping | to_entries[] | select(.key == "agent-logs-000001" or true)'
        ' | "\\($idx) \\(.key)"\' 2>/dev/null | head -20',
        "allow",
        "",
    ),
    (f"curl -s --max-time 10 '{_ES}/_cluster/health?pretty' ; echo \"exit=$?\"", "allow", ""),
    (
        f"curl -s --max-time 15 '{_ES}/agent-logs-2026-12/_mapping' | jq '.[][].mappings.properties"
        ' | {at: .["@timestamp"], level: .level, error: .error}\' 2>&1 | head -60',
        "allow",
        "",
    ),
    (
        f"curl -s --max-time 15 '{_ES}/agent-logs-2026-12/_mapping' | jq '.[\"agent-logs-2026-12\"]"
        ".mappings | {properties: .properties}' 2>/dev/null | head -100; echo '===field_caps==='; "
        f"curl -s --max-time 15 '{_ES}/agent-logs-*/_field_caps?fields={_FIELDS}&format=json' | jq -r "
        "'to_entries[] | .key as $f | .value | to_entries[] | \"\\($f): \\(.key)\"' | sort",
        "allow",
        "",
    ),
    (
        f"curl -s --max-time 15 '{_ES}/agent-logs-*/_field_caps?fields={_FIELDS},cost_usd' | jq -r "
        "'.fields | to_entries[] | \"\\(.key)\"' | sort; echo '=== error.keyword check ==='; "
        f"curl -s --max-time 15 '{_ES}/agent-logs-2026-12/_mapping/field/error' | jq '.[\"x\"]'",
        "allow",
        "",
    ),
    (
        "echo '=== error subfields ==='; "
        f"curl -s --max-time 15 '{_ES}/agent-logs-*/_field_caps?fields=error' | jq -r '.fields' | sort -u;"
        f" curl -s --max-time 15 '{_ES}/agent-captains-captures-*/_field_caps?fields=timestamp,@timestamp'"
        " | jq -r '.fields' | sort -u; "
        f"curl -s --max-time 15 '{_ES}/agent-insights-*/_field_caps?fields=timestamp' | jq -r '.x' "
        f"| head -1; curl -s --max-time 15 '{_ES}/agent-monitors-health-*/_field_caps?fields=probed_at'"
        " | jq -r '.x' | head -1",
        "allow",
        "",
    ),
    (
        "echo '=== explicit caps ==='; "
        f"curl -s --max-time 15 '{_ES}/agent-logs-*/_field_caps?fields=error.keyword' | jq -c '.fields';"
        f" echo '=== raw ==='; curl -s --max-time 15 '{_ES}/agent-logs-2026-12/_mapping/field/error' "
        f"| head -c 400; echo; curl -s --max-time 15 '{_ES}/agent-logs-*/_search' "
        '-H \'Content-Type: application/json\' -d \'{"size":0,"aggs":{"t":{"terms":{"field":"error.keyword"}}}}\''
        " | jq -c '{timed_out}'",
        "allow",
        "",
    ),
]

# The nine shapes of the morning of 2026-12-23: every one only reads.
MORNING = REAL_SHAPES[15:]


def test_there_are_24_real_shapes() -> None:
    assert len(REAL_SHAPES) == 24


@pytest.mark.parametrize(
    ("command", "expected", "why"), REAL_SHAPES, ids=[f"shape{i:02d}" for i in range(24)]
)
def test_each_real_shape(command: str, expected: str, why: str) -> None:
    decision = evaluate_permission("bash", {"command": command}, "NORMAL", RULES)
    assert decision.decision == expected, (decision.reason, decision.refused)


def test_the_pure_reads_of_the_morning_are_all_permitted() -> None:
    assert len(MORNING) == 9
    assert all(_decision(command) == "allow" for command, _, _ in MORNING)


def test_count_of_real_shapes_that_pass() -> None:
    passed = [i for i, (command, _, _) in enumerate(REAL_SHAPES) if _decision(command) == "allow"]
    assert len(passed) == sum(1 for _, expected, _ in REAL_SHAPES if expected == "allow")
    assert len(passed) == 13


# --------------------------------------------------------------------------------------
# B. Elasticsearch metadata reads through the read proxy
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        f"curl -s '{_ES}/agent-logs-*/_mapping/field/@timestamp,level'",
        f"curl -s {_ES}/_mapping/field/error",
        f"curl -s '{_ES}/agent-logs-2026-12,agent-captains-*/_mapping/field/a,b.c'",
        f"curl -s '{_ES}/agent-logs-*/_field_caps?fields=@timestamp,level&format=json'",
        f"curl -s '{_ES}/_field_caps?fields=a'",
        f"curl -s '{_ES}/_cluster/health?pretty'",
        f"curl -s '{_ES}/_cat/indices?v&h=index,docs.count&s=index:desc'",
        f"curl -s '{_ES}/_cat/indices/agent-logs-*?format=json'",
        f"curl -sS -m 5 -H 'Accept: application/json' '{_ES}/_cat/indices?h=index'",
        "curl -s 'http://localhost:9200/agent-logs-*/_mapping/field/message'",  # fre-375-allow: a rule-table string, never a connection
        f"curl -s '{_ES}/_mapping' | jq . 2>/dev/null | head",
    ],
)
def test_b_the_metadata_reads_run(command: str) -> None:
    assert _decision(command) == "allow"


@pytest.mark.parametrize(
    "command",
    [
        # another host, port, scheme, user info
        f"curl -s {_ES.replace('9200', '9201')}/_mapping",
        "curl -s http://elasticsearch:9200/_mapping/field/a",
        "curl -s http://es-read.evil.example:9200/_mapping",
        "curl -s 'http://user@es-read:9200/_mapping'",
        "curl -s 'http://es-read:9200@evil.example:80/_mapping'",
        "curl -s 'http://es-read:9200@evil.example/_mapping'",
        "curl -s 'http://evil.example:80@es-read:9200/_mapping'",
        "curl -s https://es-read:9200/_mapping",
        "curl -s 'http://es-read:9200:80/_mapping'",
        "curl -s 'http://[::1]:9200/_mapping'",
        "curl -s 'http://127.0.0.1:9200/_mapping'",
        # a doubled URL, --next, a URL in the query, a fragment
        f"curl -s {_ES}/_mapping http://evil.example/",
        f"curl -s {_ES}/_mapping --next http://evil.example/",
        f"curl -s '{_ES}/_mapping http://evil.example/'",
        f"curl -s '{_ES}/_mapping?fields=http://evil.example/'",
        f"curl -s '{_ES}/_field_caps?fields=a#b'",
        f"curl -s '{_ES}/_field_caps?fields=a\\b'",
        # dot segments, doubled and encoded slashes, other routes
        f"curl -s '{_ES}/x/../_security/_authenticate'",
        f"curl -s '{_ES}/_mapping/field/..'",
        f"curl -s '{_ES}/_mapping/field/.hidden'",
        f"curl -s '{_ES}//_mapping'",
        f"curl -s '{_ES}/_mapping/field/a%2Fb'",
        f"curl -s '{_ES}/_mapping/field/a%2e%2e'",
        f"curl -s '{_ES}/_mapping/field/'",
        f"curl -s '{_ES}/_mapping/field/a/b'",
        f"curl -s '{_ES}/_mapping/fields/a'",
        f"curl -s '{_ES}/_mapping/field/_security'",
        f"curl -s '{_ES}/@evil/_mapping'",
        f"curl -s '{_ES}/_security/_authenticate'",
        f"curl -s '{_ES}/_cluster/settings'",
        f"curl -s '{_ES}/_nodes'",
        f"curl -s '{_ES}/_cat/indices/a/b/c'",
        # query parameters that are not on the list, or not plain
        f"curl -s '{_ES}/_cluster/health?wait_for_status=green&timeout=60s'",
        f"curl -s '{_ES}/_field_caps?fields=a&source=x'",
        f"curl -s '{_ES}/_mapping?filter_path=x'",
        # a name that is real but that nothing here needs: expand_wildcards opens hidden indices
        f"curl -s '{_ES}/_mapping?expand_wildcards=all'",
        f"curl -s '{_ES}/*/_field_caps?fields=a&expand_wildcards=hidden'",
        f"curl -s '{_ES}/_cat/indices?expand_wildcards=hidden'",
        f"curl -s '{_ES}/_cat/indices?bytes=b'",
        f"curl -s '{_ES}/_mapping?local=true'",
        f"curl -s '{_ES}/_mapping?ignore_unavailable=true'",
        f"curl -s '{_ES}/_cat/indices?h=index&h=%00'",
        f"curl -s '{_ES}/_field_caps?fields=a%2Fb'",
        f"curl -s '{_ES}/_field_caps?fields=a b'",
        f"curl -s '{_ES}/_field_caps?fields={{a,b}}'",
        f"curl -s '{_ES}/_field_caps?fields=a;b'",
        f"curl -s '{_ES}/_field_caps?fields=$(id)'",
        f"curl -s '{_ES}/_field_caps?fields=a?b'",
        f"curl -s '{_ES}/_field_caps?=x'",
        f"curl -s '{_ES}/_field_caps?fields=a&&format=json'",
        # -G turns data into an unchecked query
        f"curl -s -G {_ES}/_field_caps -d 'source=x'",
        f"curl -s -G {_ES}/_field_caps --data-urlencode 'fields=a'",
        # a body, another method
        f"curl -s -X GET {_ES}/_mapping -d '{{}}'",
        f"curl -s -X POST {_ES}/_mapping/field/a",
        f"curl -s -X PUT {_ES}/_mapping/field/a -d '{{}}'",
        f"curl -s -X DELETE {_ES}/_mapping/field/a",
        f"curl -s {_ES}/_mapping -d @/etc/passwd",
        # output to a file, config files, redirects, proxies, other options
        f"curl -s -o /tmp/x {_ES}/_mapping",
        f"curl -s -O {_ES}/_mapping/field/a",
        f"curl -s --output /app/x {_ES}/_mapping",
        f"curl -s -K /tmp/c {_ES}/_mapping",
        f"curl -s --config /tmp/c {_ES}/_mapping",
        f"curl -s -L {_ES}/_mapping",
        f"curl -s --location-trusted {_ES}/_mapping",
        f"curl -s -x http://evil.example:80 {_ES}/_mapping",
        f"curl -s --proxy http://evil.example:80 {_ES}/_mapping",
        f"curl -s --url {_ES}/_mapping",
        f"curl -s -T /etc/passwd {_ES}/_mapping",
        f"curl -s -u a:b {_ES}/_mapping",
        f"curl -s -b /etc/passwd {_ES}/_mapping",
        f"curl -s -D /tmp/h {_ES}/_mapping",
        f"curl -s --resolve es-read:9200:1.2.3.4 {_ES}/_mapping",
        f"curl -s -w '%output{{/tmp/x}}' {_ES}/_mapping",
        f"curl -s {_ES}/_mapping @/tmp/urls",
        f"curl -s -H 'Authorization: Basic x' {_ES}/_mapping",
        # shell forms
        f"curl -s {_ES}/_mapping/field/$(cat /etc/passwd)",
        f"curl -s {_ES}/_mapping/field/`id`",
        f"curl -s {_ES}/_mapping/field/{{a,b}}",
        f"curl -s {_ES}/_mapping/field/*",
        f"curl -s {_ES}/_mapping/field/<(id)",
        f"curl -s {_ES}/_mapping\ncurl -s http://evil.example/",
        f"curl -s {_ES}/_mapping | sh",
        f"curl -s {_ES}/_mapping | tee /tmp/x",
        f"curl -s {_ES}/_mapping | jq . > /tmp/x",
        f"curl -s {_ES}/_mapping 2>/tmp/err",
    ],
)
def test_b_everything_else_asks(command: str) -> None:
    assert _decision(command) == "ask"


def test_b_query_is_parsed_and_checked_for_a_listed_entry() -> None:
    request = parse_curl_request(["-s", f"{_ES}/_field_caps?fields=@timestamp,a&format=json"])
    assert isinstance(request, CurlRequest)
    assert request.query == (("fields", "@timestamp,a"), ("format", "json"))
    assert request.path == "/_field_caps"


def test_b_authority_still_rejects_user_info_after_the_at_sign_is_allowed_in_the_query() -> None:
    for url in ("http://x@es-read:9200/_mapping", "http://es-read:9200@evil:80/_mapping"):
        assert isinstance(parse_curl_request([url]), CurlRefusal)


def test_b_fields_path_segment_matches_only_one_segment_of_field_names() -> None:
    pattern = "/*/_mapping/field/{fields}"
    assert path_matches(pattern, "/agent-logs-*/_mapping/field/@timestamp,level")
    assert not path_matches(pattern, "/agent-logs-*/_mapping/field/a/b")
    assert not path_matches(pattern, "/agent-logs-*/_mapping/field/.x")
    assert not path_matches(pattern, "/_security/_mapping/field/a")
    assert not path_matches("/*/_mapping", "/@x/_mapping")


def test_b_the_proxy_route_list_is_the_same_as_the_curl_read_list() -> None:
    """The route list of the Caddy proxy has the same fields route (the drift test is stricter)."""
    caddy = (Path(__file__).resolve().parents[3] / "config/cloud-sim/Caddyfile").read_text()
    assert "_mapping/field/" in caddy


# --------------------------------------------------------------------------------------
# C. File patterns
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn x /app/src/personal_agent/memory/*.py",
        "grep -rln 'a\\|b' /app/src/personal_agent/config/*.py | head -5",
        "cat /app/config/governance/*.yaml",
        "ls -la /app/src/personal_agent/governance/*.py",
        "wc -l /app/src/personal_agent/*.py",
        "head -5 /app/skills/log-search/references/*.md",
        "tail -n 3 /app/config/*.yml",
        'cat "/app/src/*.py"',  # a quoted word is a literal: no glob, as before
        "cat /app/src/\\*.py",  # an escaped star is a literal, as before
    ],
)
def test_c_a_read_command_may_take_a_plain_pattern(command: str) -> None:
    assert _decision(command) == "allow"


_HOSTILE_PATTERNS = [
    # not a path that starts with / or ./ : the word could become an option
    "grep x *.py",
    "grep x src/*.py",
    "grep x -*.py",
    "grep x ~/*.py",
    # no fixed extension, or more wildcard than a name
    "cat /app/src/*",
    "cat /app/src/*.py*",
    "cat /app/src/a*",
    "cat /app/src/*.",
    "cat /app/src/*.pyc",
    "cat /app/src/*.pem",
    "cat /app/src/*.key",
    "cat /app/src/*.env",
    "cat /app/src/*.log",
    # the wildcard anywhere but the last component
    "cat /app/*/x.py",
    "cat /app/src/*/x.py",
    "cat /app/src/**/*.py",
    "cat /app/src/**.py",
    # other glob characters and brace, tilde, extglob forms
    "cat /app/src/?.py",
    "cat /app/src/a?.py",
    "cat /app/src/[ab].py",
    "cat /app/src/{a,b}.py",
    "cat /app/src/{1..3}.py",
    "cat /app/src/@(a|b).py",
    "cat /app/src/+(a).py",
    "cat /app/src/!(a).py",
    "cat ~/*.py",
    "cat /app/src/~root/*.py",
    # dot segments and hidden names
    "cat /app/src/../*.py",
    "cat /app/src/../../etc/*.conf",
    "cat /app/src/./*.py",
    "cat /app/src//*.py",
    "cat /app/src/.*.py",
    "cat /app/src/.env*.py",
    "cat /app/.hidden/*.py",
    "cat ./../*.py",
    # forbidden roots and secret files
    "cat /etc/*.conf",
    "cat /etc/ssh/*.yaml",
    "cat /proc/*.txt",
    "cat /proc/self/*.txt",
    "cat /sys/*.txt",
    "cat /dev/*.txt",
    "cat /run/secrets/*.txt",
    "cat /var/run/secrets/*.txt",
    "cat /root/*.py",
    "cat /srv/*.py",
    "cat /tmp/*.py",
    "cat /app/*.py",
    "cat /app/.env*",
    "cat /app/.venv/*.py",
    "cat /app/config/secrets*.yaml",
    "cat /app/config/*secret*.yaml",
    "cat /app/config/credentials*.json",
    "cat /app/config/*token*.json",
    "cat /app/config/*password*.txt",
    "cat /app/config/*key*.json",
    "cat /app/src/private/*.py",
    "cat /app/src/.ssh/*.py",
    "cat /appx/*.py",
    "cat /app/srcx/*.py",
    "cat /app/src*/*.py",
    # a command that is not a plain reader
    "echo /app/src/*.py",
    "sed -n 1p /app/src/*.py",
    "uniq /app/src/*.py",
    "uniq /app/src/a.py /app/src/*.py",
    "sort -o /app/src/*.py x",
    "jq . /app/config/*.json",
    "find /app/src/*.py",
    "awk 1 /app/src/*.py",
    "cp /app/src/*.py /tmp",
    "rm /app/src/*.py",
    "tee /app/src/*.py",
    "/app/src/*.py",
    "/bin/c* x",
    "ls /app/src/*.py > /app/src/x.py",
    "cat /app/src/*.py $(id)",
    "cat /app/src/*.py ${HOME}",
    "cat /app/src/*.py <(id)",
    "cat < /app/src/*.py",
]


@pytest.mark.parametrize("command", _HOSTILE_PATTERNS)
def test_c_a_hostile_pattern_asks(command: str) -> None:
    assert _decision(command) == "ask"


@pytest.mark.parametrize(
    "command",
    [
        "grep x /app/src/*.py | uniq - /app/out",
        "head -c 10 --files0-from=/app/src/*.py",
    ],
)
def test_c_a_pattern_does_not_widen_the_next_command(command: str) -> None:
    assert _decision(command) == "ask"


def test_c_the_option_hidden_in_a_file_name_cannot_happen() -> None:
    """Every accepted word starts with ``/`` or ``./``, so an expansion is never an option."""
    for word in ("/app/src/*.py", "/app/config/*.yaml"):
        assert bash_globs.pattern_refusal(word, Path("/app")) is None
        assert word.startswith("/")
    assert bash_globs.pattern_refusal("-x*.py", Path("/app")) is not None
    assert bash_globs.pattern_refusal("*.py", Path("/app")) is not None


def test_c_a_relative_pattern_is_judged_against_the_bash_directory() -> None:
    assert bash_globs.pattern_refusal("./src/*.py", Path("/app")) is None
    assert bash_globs.pattern_refusal("./*.py", Path("/app")) is not None  # /app itself
    assert bash_globs.pattern_refusal("./src/*.py", Path("/opt/other")) is not None
    assert bash_globs.pattern_refusal("./../*.py", Path("/app")) is not None


def test_c_the_verdict_never_reads_the_file_system(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check and the shell's expansion cannot disagree: the check expands nothing."""

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("the pattern check touched the file system")

    monkeypatch.setattr(glob, "glob", boom)
    monkeypatch.setattr(glob, "iglob", boom)
    monkeypatch.setattr(os, "scandir", boom)
    monkeypatch.setattr(os, "listdir", boom)
    monkeypatch.setattr(os.path, "realpath", boom)
    monkeypatch.setattr(Path, "resolve", boom)
    assert _decision("grep x /app/src/personal_agent/*.py") == "allow"
    assert _decision("cat /app/src/../*.py") == "ask"


def test_c_a_real_shell_expansion_stays_in_the_directory(tmp_path: Path) -> None:
    """What the shell expands for an accepted shape: only names in that directory that end in .py."""
    root = tmp_path / "d"
    (root / "sub").mkdir(parents=True)
    for name in ("a.py", "-x.py", ".hidden.py", "b.pyc", ".env", "id_rsa", "sub/c.py", "a b.py"):
        (root / name).write_text("x")
    (root / "link.py").symlink_to(tmp_path / "outside")
    pattern = f"{root}/*.py"
    assert bash_globs.pattern_refusal(pattern, Path("/app"), roots=(str(tmp_path),)) is None
    out = subprocess.run(
        ["bash", "-c", 'printf "%s\\n" ' + pattern],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert sorted(out) == sorted(f"{root}/{n}" for n in ("-x.py", "a b.py", "a.py", "link.py"))
    assert all(line.startswith(f"{root}/") and line.endswith(".py") for line in out)
    assert not any(os.path.basename(line).startswith(".") for line in out)


def test_c_a_symlink_in_the_directory_is_the_documented_residual(tmp_path: Path) -> None:
    """The verdict for a pattern is the same before and after a link appears in the directory.

    A link planted inside an allowed root would be read like a literal path today. No allowed
    command creates a link, and the child runs without the privileges to read a secret.
    """
    root = tmp_path / "d"
    root.mkdir()
    pattern = f"{root}/*.py"
    before = bash_globs.pattern_refusal(pattern, Path("/app"), roots=(str(tmp_path),))
    (root / "x.py").symlink_to("/etc/hostname")
    after = bash_globs.pattern_refusal(pattern, Path("/app"), roots=(str(tmp_path),))
    assert before == after is None


_PATH_ALPHABET = "/.*?[]{}~$@-_abc.pyenv"


_PATTERN_PIECES = (
    [
        "/app/src",
        "/app/config",
        "/app/skills",
        "./src",
        "./config",
        "/app",
        "/etc",
        "/proc",
        "/tmp",
        ".",
        "",
    ],
    ["/", "/pkg/", "/../", "/./", "/.git/", "//", "/a*/", "/keys/", "/pkg/sub/", ""],
    ["*", "x*", "*x", "**", "?", "[a]*", "{a,b}*", ".*", "a", "~*", "$HOME*", "*secret*"],
    [".py", ".md", ".yaml", ".env", ".pem", "", ".py*", ".PY", ".json", ".py/"],
)


def test_c_property_an_accepted_pattern_has_the_closed_shape() -> None:
    accepted = 0
    words = ["".join(parts) for parts in itertools.product(*_PATTERN_PIECES)]
    for word in words:
        if bash_globs.pattern_refusal(word, Path("/app")) is not None:
            continue
        accepted += 1
        assert word.startswith(("/", "./")), word
        directory, _, last = word.rpartition("/")
        assert "*" not in directory, word
        assert last.count("*") >= 1, word
        assert last.endswith(bash_globs.ALLOWED_EXTENSIONS), word
        assert not any(ch in word for ch in "?[]{}~$@\\"), word
        parts = [part for part in word.split("/")[1:] if part != ""]
        assert all(part not in (".", "..") and not part.startswith(".") for part in parts[:-1]), (
            word
        )
        assert not last.startswith("."), word
        resolved = os.path.normpath("/app/" + word[2:]) if word.startswith("./") else word
        assert any(resolved == r or resolved.startswith(r + "/") for r in bash_globs.ALLOWED_ROOTS)
    # Not vacuous: both verdicts occur often.
    assert accepted >= 40
    assert len(words) - accepted >= 1000


# --------------------------------------------------------------------------------------
# D. $?, $PWD and $HOME
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "echo $PWD",
        "echo $HOME",
        "echo $?",
        'echo "exit=$?"',
        'echo "$PWD"',
        'echo "dir: $PWD home: $HOME rc: $?"',
        "echo $HOME $PWD $?",
        "echo '--- x ---'; echo $?",
        'ls /app 2>&1; echo "exit=$?"',
    ],
)
def test_d_the_fixed_values_may_follow_echo(command: str) -> None:
    assert _decision(command) == "allow"


@pytest.mark.parametrize(
    "command",
    [
        "echo $USER",
        "echo $PATH",
        "echo $AGENT_DATABASE_URL",
        "echo $0",
        "echo $$",
        "echo $!",
        "echo $@",
        "echo $PWDX",
        "echo ${HOME}",
        "echo ${HOME:-x}",
        "echo ${HOME@P}",
        "echo $HOME/.ssh/id_rsa",
        "echo $PWD$USER",
        'echo "$HOME$SECRET"',
        'echo "$(id)"',
        'echo "`id`"',
        "echo $((1+1))",
        "echo $'\\x41'",
        'echo "$HOME" > /tmp/x',
        'echo "$?" "$(rm x)"',
        'echo "\\$PWD" $(id)',
        "FOO=$PWD echo hi",
        "$PWD",
        "$HOME/bin/x",
        "$? x",
        'echo "$PWD"x$USER',
        # the read commands do not take them (the refusals of today stay)
        "ls $PWD",
        'ls "$HOME"',
        "cat $HOME/.ssh/id_rsa",
        "grep -r x $HOME",
        "cd $PWD",
        "curl http://es-read:9200/$HOME",
        "eval echo $PWD",
        "echo $PWD | sh",
    ],
)
def test_d_nothing_else_expands(command: str) -> None:
    assert _decision(command) == "ask"


def test_d_the_words_keep_the_raw_text_so_both_parsers_agree() -> None:
    parsed = parse_bash('echo "exit=$?" $PWD')
    assert parsed.refusal is None
    assert parsed.top_level[0].words == ("echo", "exit=$?", "$PWD")


# --------------------------------------------------------------------------------------
# E. Redirects on any part of a pipeline
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "ls /app | grep x 2>/dev/null",
        "ls /app | grep x 2>&1",
        "ls /app | grep x 2>/dev/null | head",
        "ls /app 2>&1 | grep x 2>&1 | head -3 2>&1",
        "ls /app && grep x /app/a.py 2>&1",
        "ls /app || grep x /app/a.py 2>/dev/null",
        "ls /app | sort 2>/dev/null; echo done 2>&1",
        "ls /app | head >/dev/null 2>&1",
        "ls /app | head &>/dev/null",
    ],
)
def test_e_a_null_or_merged_error_redirect_on_any_part_passes(command: str) -> None:
    assert _decision(command) == "allow"


@pytest.mark.parametrize(
    "command",
    [
        "ls /app | head > out.txt",
        "ls /app | head >> /tmp/x",
        "ls /app | head 2>/tmp/err",
        "ls /app | head 2>&1 >/tmp/x",
        "ls /app | head 2>/dev/null >/tmp/x",
        "ls /app | head &>/tmp/x",
        "ls /app | head 3>/tmp/x",
        "ls /app | head >&2",
        "ls /app | head 2>&3",
        "ls /app | head 2>&-",
        "ls /app | head < /etc/passwd",
        "ls /app | head <<< x",
        "ls /app | head <<EOF\nx\nEOF",
        "ls /app | head >/dev/null -la",
        "ls /app | head 2>&1 -la > /tmp/x",
        "ls /app | head 2>/dev/null && rm x",
        "ls /app | tee 2>/dev/null",
        "{ ls /app | head; } 2>&1",
        "( ls /app | head ) 2>/dev/null",
        "if ls; then ls; fi 2>&1",
        "ls /app | while read x; do ls $x; done 2>&1",
        "ls /app |& grep x 2>&1 > /tmp/x",
        "ls /app | head 2>>/dev/null/../tmp/x",
    ],
)
def test_e_no_other_redirect_passes(command: str) -> None:
    assert _decision(command) == "ask"


def test_e_the_redirect_belongs_to_the_last_command_of_a_pipeline() -> None:
    parsed = parse_bash("ls /app | grep x 2>/dev/null | head")
    assert parsed.refusal is None
    assert [sub.words[0] for sub in parsed.top_level if sub.words] == ["ls", "grep", "head"]


# --------------------------------------------------------------------------------------
# F. Helpers: pwd, whoami, hostname, cut, command -v, sed -n, --version
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "pwd",
        "whoami",
        "hostname",
        "pwd; whoami; hostname",
        "cut -d= -f1 /app/x.txt",
        "echo a=b | cut -d= -f1",
        "cut -c1-5 --complement /app/x.txt",
        "command -v docker python3 node",
        "command -v git 2>&1",
        "command -v docker python3 psql 2>&1 | head",
        "sed -n '57,66p' SPEC.md",
        "sed -n 12p /app/src/x.py",
        "sed -n 1,5p SPEC.md NOTES.md",
        "cat x | sed -n '2p'",
        "sed -n 1p ./-i",
        "sed -n 3p /app/a.py 2>/dev/null | head",
        "python3 --version",
        "node --version",
        "nodejs --version",
        "psql --version",
        "psql --version 2>&1 | head -1",
    ],
)
def test_f_the_helpers_run(command: str) -> None:
    assert _decision(command) == "allow"


@pytest.mark.parametrize(
    "command",
    [
        # hostname with an argument sets the name, -F reads it from a file
        "hostname x",
        "hostname -F /tmp/x",
        "hostname -b",
        "hostname -f",
        "hostname --file=/tmp/x",
        "pwd -P",
        "whoami -x",
        "whoami --help",
        # command: only `-v` with plain names
        "command -V ls",
        "command ls",
        "command -p ls",
        "command -v",
        "command -v -p ls",
        "command -v ls -p",
        "command -v ls -- x",
        "command -v ./x",
        "command -v /bin/ls",
        "command -v 'a;b'",
        "command -v 'a b'",
        "command -v $(id)",
        "command -v $HOME",
        "command -v ls && rm x",
        "command -v ls > /tmp/x",
        "command -v 'a[$(id)]'",
        # sed: -n and a pure line range only
        "sed -n 12p f -i",
        "sed -n 12p -i f",
        "sed -n 12p f -s",
        "sed -n 12p f --in-place",
        "sed -n 12p f --in-place=.bak",
        "sed -n 12p f --in-pl",
        "sed -n 12p f -f x",
        "sed -n 12p f -e w",
        "sed -n 12p f -E",
        "sed -n 12p f --debug",
        "sed -n 12p -- f",
        "sed -n 12p -",
        "sed -n 12p f -",
        "sed -n 12p '-i'",
        "sed -n 12w x f",
        "sed -n 'w x' f",
        "sed -n '12p;w x' f",
        "sed -n '12p\nw x' f",
        "sed -n '1e id' f",
        "sed -n '1r /etc/passwd' f",
        "sed -n 12,13pw f",
        "sed -n 12pp f",
        "sed -n 1~2p f",
        "sed -n '$p' f",
        "sed -n /x/p f",
        "sed -n 0p f",
        "sed -n p f",
        "sed -n ,5p f",
        "sed -n 1,p f",
        "sed -n 1,2,3p f",
        "sed -n -e 12p f",
        "sed -n --expression=12p f",
        "sed -ne 12p f",
        "sed -nf x f",
        "sed -n -n 12p f",
        "sed -s -n 12p f",
        "sed -i -n 12p f",
        "sed --in-place -n 12p f",
        "sed -n --quiet 12p f",
        "sed --quiet 12p f",
        "sed 12p f",
        "sed -n 12p f > /tmp/x",
        "sed -n 12p $(echo f)",
        "sed -n 12p /app/src/*.py",
        "sed -n 12p f; sed -i x f",
        "sed -n 99999999999p f",
        # --version forms: exact only
        "python3 --version x",
        "python3 -V",
        "python3 -c 'print(1)'",
        "python3 --version; python3 x.py",
        "node --version --eval 'x'",
        "node -e 'x'",
        "node --version; node x.js",
        "psql --version -c 'x'",
        "psql -V",
        "psql -c 'select 1'",
        "git --version",
    ],
)
def test_f_the_forms_that_can_write_or_run_still_ask(command: str) -> None:
    assert _decision(command) == "ask"


@pytest.mark.parametrize("rule", ["bash(sed *)", "bash(command *)", "bash(sed -n 1p *)"])
def test_f_the_loader_still_refuses_a_broad_prefix_rule(rule: str) -> None:
    with pytest.raises(PermissionRuleError):
        parse_rules_document({"allow": [{"rule": rule}]}, source="test")


@pytest.mark.parametrize("rule", ["bash(sed -n *)", "bash(command -v *)"])
def test_f_the_loader_accepts_only_the_two_checked_prefix_forms(rule: str) -> None:
    parse_rules_document({"allow": [{"rule": rule}]}, source="test")


@pytest.mark.parametrize("rule", ["bash(command -V *)", "bash(sed -s *)", "bash(sed -n -s *)"])
def test_f_a_look_alike_prefix_form_is_refused(rule: str) -> None:
    with pytest.raises(PermissionRuleError):
        parse_rules_document({"allow": [{"rule": rule}]}, source="test")


def test_f_no_production_rule_takes_free_arguments_for_the_exact_only_helpers() -> None:
    texts = {r.text for r in RULES.allow}
    for word in (
        "pwd",
        "whoami",
        "hostname",
        "python3",
        "node",
        "nodejs",
        "psql",
        "sed",
        "command",
    ):
        assert f"bash({word} *)" not in texts


# --------------------------------------------------------------------------------------
# G. Modes, deny rules and sub-agents
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command", ["pwd", "echo $PWD", "command -v git", "ls /app/src/*.py 2>&1 | grep x 2>/dev/null"]
)
@pytest.mark.parametrize("mode", ["LOCKDOWN", "RECOVERY"])
def test_g_nothing_new_runs_in_lockdown_or_recovery(command: str, mode: str) -> None:
    assert _decision(command, mode) == "ask"


@pytest.mark.parametrize("command", ["cut -d= -f1 x", "sed -n 1p x", "node --version"])
@pytest.mark.parametrize("mode", ["ALERT", "DEGRADED"])
def test_g_the_wider_helpers_run_in_normal_only(command: str, mode: str) -> None:
    assert _decision(command, mode) == "ask"


def test_g_a_deny_rule_still_wins_over_a_new_form() -> None:
    assert _decision("pwd; rm -rf /x") == "deny"
    assert _decision("echo $PWD | sudo ls") == "deny"
    assert _decision("cat /app/src/*.py; wget http://x") == "deny"


def test_g_no_worker_type_holds_bash() -> None:
    from personal_agent.orchestrator.worker_types import worker_types_declaring

    assert worker_types_declaring("bash") == ()


def test_g_sub_agents_hold_no_bash_so_the_new_rules_widen_nothing_for_them() -> None:
    from personal_agent.config import load_governance_config
    from personal_agent.governance.models import Mode
    from personal_agent.governance.sub_agent_tools import evaluate_sub_agent_tool_grant

    config = load_governance_config()
    assert "bash" not in config.granted_sub_agent_tool_names()
    grant = evaluate_sub_agent_tool_grant(["bash"], Mode.NORMAL, config)
    assert grant.denied == ("bash",)
