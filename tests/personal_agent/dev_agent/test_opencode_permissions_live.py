# ruff: noqa: D101, D102, D103
"""The agent's permission file in the real image (ADR-0159 D2.4; FRE-1805 AC-1, AC-2, AC-3).

The page template tells the agent to read the toolkit in ``/srv/artifact-lib``. That folder is
outside ``/workspace``, so OpenCode checks ``external_directory`` for the ``read`` tool and for the
paths of a ``shell`` command. This test starts ``opencode serve`` from the agent image, with the
repository's ``opencode.json`` mounted over the image's copy, and asks the server what it decides.
The server answers ``POST /api/session/<id>/permission`` from the agent's real rule set, with the
same service that the tools call. No model runs: the container has no network, and the test sends no
prompt. The question has the shape that the tool code builds (read 2.2.5 from the binary):

- ``read``: ``external_directory`` on ``<directory of the resolved file>/*``, then ``read``.
- ``shell``: ``external_directory`` on ``<directory>/*`` for each path of the command, then
  ``shell`` on the command.

Image: ``SESHAT_DEV_AGENT_TEST_IMAGE``, else ``seshat-dev-agent:fre1805-test``, else
``seshat-dev-agent:0.1``. The container is on no network and has its own name, so it never touches a
production container.
"""

from __future__ import annotations

import json
import os
import posixpath
import shutil
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration

_CONFIG = Path(__file__).resolve().parents[3] / "docker" / "dev-agent" / "opencode.json"
_PASSWORD = "fre1805-test-password"
_SERVER = "http://127.0.0.1:4096"


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120)
    if check and result.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)}: {result.stderr}")
    return result


def _image() -> str | None:
    for candidate in (
        os.environ.get("SESHAT_DEV_AGENT_TEST_IMAGE"),
        "seshat-dev-agent:fre1805-test",
        "seshat-dev-agent:0.1",
    ):
        if candidate and _docker("image", "inspect", candidate, check=False).returncode == 0:
            return candidate
    return None


@dataclass
class Server:
    container: str
    session: str

    def api(self, method: str, path: str, body: dict[str, object] | None = None) -> object:
        command = ["exec", "-e", f"OPENCODE_PASSWORD={_PASSWORD}", self.container]
        command += ["opencode", "api", "--server", _SERVER]
        if body is not None:
            command += ["-H", "content-type:application/json", "-d", json.dumps(body)]
        out = _docker(*command, method, path).stdout
        return json.loads(out)

    def _ask(self, action: str, *resources: str) -> str:
        answer = self.api(
            "POST",
            f"/api/session/{self.session}/permission",
            {"action": action, "resources": list(resources)},
        )
        assert isinstance(answer, dict)
        return str(answer["data"]["effect"])

    def effect(self, action: str, *resources: str) -> str:
        """Return the effect of the server's rule set for one question.

        Observed on 2.2.5: one answer shortly after the server starts can be ``allow`` for a
        question that the rule set denies (a start-up race, not the rule set). The fixture waits
        it out. This method also asks three times and requires one answer, so a late flip fails
        the test and cannot pass it.
        """
        answers = {self._ask(action, *resources) for _ in range(3)}
        assert len(answers) == 1, f"unstable answers for {action} {resources}: {answers}"
        return answers.pop()

    def read_tool(self, path: str) -> list[str]:
        """Return the effects of the checks that the ``read`` tool makes for ``path``."""
        # The tool resolves the path first (``path.resolve``, read from the binary), so ``..`` is gone.
        path = posixpath.normpath(path)
        directory = posixpath.dirname(path)
        return [self.effect("external_directory", f"{directory}/*"), self.effect("read", path)]

    def shell_tool(self, command: str, *paths: str) -> list[str]:
        """Return the effects of the checks that the ``shell`` tool makes."""
        return [
            self.effect("external_directory", *[f"{p}/*" for p in paths]),
            self.effect("shell", command),
        ]


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    if shutil.which("docker") is None:
        pytest.skip("no docker")
    image = _image()
    if image is None:
        pytest.skip("no dev-agent image: run make dev-agent-build")
    lib = tmp_path / "lib"
    (lib / "lib").mkdir(parents=True)
    (lib / "lib" / "a.js").write_text("SENTINEL_LIB\n", encoding="utf-8")
    for path in (lib, lib / "lib"):
        path.chmod(0o755)
    (lib / "lib" / "a.js").chmod(0o644)
    name = f"fre1805-test-{uuid4().hex[:8]}"
    _docker(
        "run", "-d", "--name", name, "--network", "none", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--tmpfs", "/tmp:rw,mode=1777",
        "--tmpfs", "/devagent-home:rw,exec,mode=0700,uid=10001,gid=10001",
        "--tmpfs", "/workspace:rw,uid=10001,gid=10001",
        "-v", f"{lib}:/srv/artifact-lib:ro",
        "-v", f"{_CONFIG}:/etc/opencode/opencode.json:ro",
        "-e", "HOME=/devagent-home", "-e", "OPENCODE_CONFIG=/etc/opencode/opencode.json",
        "-e", "SESHAT_JOB_TOKEN=unused", "-e", f"OPENCODE_SERVER_PASSWORD={_PASSWORD}",
        image, "opencode", "serve", "--hostname", "127.0.0.1", "--port", "4096",
    )  # fmt: skip
    try:
        for _ in range(60):
            if "server listening" in _docker("logs", name, check=False).stdout:
                break
            time.sleep(0.5)
        else:
            raise AssertionError("opencode serve did not start")
        probe = Server(container=name, session="")
        created = probe.api("POST", "/api/session", {})
        assert isinstance(created, dict)
        live = Server(container=name, session=str(created["data"]["id"]))
        # Start-up race: wait until a question that the file denies has been denied six times in a
        # row. Without this, an "allow" below could be the race and not the file.
        denied = 0
        for _ in range(60):
            denied = denied + 1 if live._ask("external_directory", "/etc/*") == "deny" else 0
            if denied >= 6:
                break
        else:
            raise AssertionError("the rule set never became stable")
        yield live
    finally:
        _docker("rm", "-f", name, check=False)


class TestToolkitRead:
    def test_the_read_tool_may_read_a_toolkit_file(self, server: Server) -> None:
        """AC-1, AC-2: ``read`` of a file under the toolkit."""
        assert server.read_tool("/srv/artifact-lib/lib/a.js") == ["allow", "allow"]

    def test_the_read_tool_may_read_a_nested_toolkit_file(self, server: Server) -> None:
        assert server.read_tool("/srv/artifact-lib/lib/charts/v4/chart.umd.js") == [
            "allow",
            "allow",
        ]

    def test_a_shell_command_may_read_a_toolkit_file(self, server: Server) -> None:
        """AC-1, AC-2: ``shell`` with a toolkit path."""
        effects = server.shell_tool(
            "cat /srv/artifact-lib/lib/a.js", "/srv/artifact-lib/lib", "/srv/artifact-lib/lib/a.js"
        )
        assert effects == ["allow", "allow"]

    def test_a_shell_command_may_list_the_toolkit(self, server: Server) -> None:
        assert server.shell_tool("ls /srv/artifact-lib", "/srv/artifact-lib") == ["allow", "allow"]


class TestOtherDirectoriesStayDenied:
    @pytest.mark.parametrize(
        "path",
        [
            "/etc/passwd",
            "/srv/other/file.js",
            "/srv/artifact-lib-evil/file.js",
            "/srv/file.js",
            "/proc/self/environ",
            "/srv/artifact-lib/../../etc/passwd",
        ],
    )
    def test_read_outside_the_toolkit_is_denied(self, server: Server, path: str) -> None:
        """AC-2: the rule allows the toolkit and nothing else."""
        assert server.read_tool(path)[0] == "deny"

    @pytest.mark.parametrize("path", ["/etc", "/srv", "/srv/artifact-lib-evil", "/"])
    def test_a_shell_path_outside_the_toolkit_is_denied(self, server: Server, path: str) -> None:
        assert server.shell_tool(f"ls {path}", path)[0] == "deny"

    def test_the_web_and_the_other_denied_actions_stay_denied(self, server: Server) -> None:
        for action in ("webfetch", "websearch", "question", "subagent", "doom_loop"):
            assert server.effect(action, "*") == "deny", action
