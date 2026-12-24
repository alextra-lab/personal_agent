# ruff: noqa: D101, D102, D103
"""FRE-1925 AC-4: from inside an eval gateway, a production address must fail.

The verdict logic runs against a fake connector. The in-container source runs for real, with the
local interpreter, against a local listener (it must connect) and a closed port (it must fail).
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from scripts.eval import eval_mac_isolation as iso


def _runner(connect: set[str]):
    def run(targets: Sequence[tuple[str, str, int]]) -> dict[str, str]:
        return {label: ("connected" if label in connect else "refused") for label, _, _ in targets}

    return run


_CONTROL_LABELS = {label for label, _, _ in iso.CONTROLS}


class TestVerdict:
    def test_pass_when_controls_connect_and_production_fails(self) -> None:
        verdict = iso.check(_runner(_CONTROL_LABELS), {iso.TARGETS_VARIABLE: "prod-neo4j=h:7687"})
        assert verdict.code == 0
        assert "ISOLATION OK" in verdict.lines[-1]

    def test_seeded_negative_a_reachable_production_address_fails(self) -> None:
        # The seeded negative: one production target answers. The check must say so.
        connect = _CONTROL_LABELS | {"prod-neo4j"}
        verdict = iso.check(_runner(connect), {iso.TARGETS_VARIABLE: "prod-neo4j=h:7687"})
        assert verdict.code == 1
        assert any(line.startswith("REACHED") and "prod-neo4j" in line for line in verdict.lines)

    def test_a_reachable_built_in_target_fails(self) -> None:
        connect = _CONTROL_LABELS | {"host-forward-neo4j"}
        assert iso.check(_runner(connect), {}).code == 1

    def test_a_dead_control_is_inconclusive_not_a_pass(self) -> None:
        verdict = iso.check(_runner(set()), {iso.TARGETS_VARIABLE: "prod-neo4j=h:7687"})
        assert verdict.code == 2
        assert "INCONCLUSIVE" in verdict.lines[-1]

    def test_a_reached_production_address_outranks_a_dead_control(self) -> None:
        verdict = iso.check(_runner({"prod-neo4j"}), {iso.TARGETS_VARIABLE: "prod-neo4j=h:7687"})
        assert verdict.code == 1

    def test_the_report_names_labels_and_never_addresses(self) -> None:
        verdict = iso.check(
            _runner(_CONTROL_LABELS), {iso.TARGETS_VARIABLE: "prod-neo4j=db.private.example:7687"}
        )
        text = "\n".join(verdict.lines)
        assert "prod-neo4j" in text
        assert "db.private.example" not in text
        assert "7687" not in text

    def test_an_empty_variable_is_reported(self) -> None:
        verdict = iso.check(_runner(_CONTROL_LABELS), {})
        assert any("empty" in line for line in verdict.lines)


class TestTargets:
    def test_targets_come_from_the_environment(self) -> None:
        targets = iso.production_targets({iso.TARGETS_VARIABLE: "a=h1:1, b=h2:2"}, None)
        assert ("a", "h1", 1) in targets and ("b", "h2", 2) in targets

    def test_targets_come_from_an_env_file(self, tmp_path: Path) -> None:
        env = tmp_path / "mac.env"
        env.write_text(f"{iso.TARGETS_VARIABLE}=p=h:9\n")
        assert ("p", "h", 9) in iso.production_targets({}, env)

    def test_the_repository_names_no_production_address(self) -> None:
        source = Path(iso.__file__).read_text()
        for needle in ("bolt://", "postgresql://", "https://", "http://"):
            assert needle not in source

    @pytest.mark.parametrize("bad", ["nolabel", "x=hostonly", "x=h:notaport", "=h:1"])
    def test_a_malformed_item_is_refused_without_echoing_it(self, bad: str) -> None:
        with pytest.raises(ValueError) as caught:
            iso.parse_targets(bad)
        assert bad not in str(caught.value)


@contextmanager
def _listener() -> Iterator[int]:
    with closing(socket.socket()) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(5)
        yield server.getsockname()[1]


def _closed_port() -> int:
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class TestContainerSource:
    """The source that runs inside the gateway, executed with the local interpreter."""

    def _run(self, targets: list[tuple[str, str, int]]) -> dict[str, str]:
        completed = subprocess.run(
            [sys.executable, "-I", "-c", iso.CONTAINER_PROBE_SOURCE],
            input=json.dumps([list(t) for t in targets]),
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return json.loads(completed.stdout)

    def test_connect_and_refuse_are_told_apart(self) -> None:
        with _listener() as port:
            result = self._run([("up", "127.0.0.1", port), ("down", "127.0.0.1", _closed_port())])
        assert result["up"] == "connected"
        assert result["down"] != "connected"

    def test_an_unresolvable_name_fails(self) -> None:
        result = self._run([("ghost", "no-such-host.invalid", 5432)])
        assert result["ghost"] == "no-dns"
