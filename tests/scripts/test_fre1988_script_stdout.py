# ruff: noqa: D103
"""Two scripts print one JSON object on stdout and send their log lines to stderr (FRE-1988).

``update_eur_usd.py --check`` printed structlog lines before its JSON, because the import of the
settings logs to stdout. The earlier tests called ``main`` in process and never saw it. Each test
here runs the script in a new interpreter, with the network call replaced by a fixture.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_FIXTURES = _ROOT / "tests" / "personal_agent" / "pricing_check" / "fixtures"

_RUN = """
import runpy, sys
sys.argv = [sys.argv[1], *sys.argv[2:]]
{patch}
runpy.run_path(sys.argv[0], run_name="__main__")
"""
_FX_PATCH = """
import io, urllib.request
CSV = (
    "KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE,OBS_STATUS\\n"
    "EXR.M.USD.EUR.SP00.A,M,USD,EUR,SP00,A,2026-11,1.10635,A\\n"
)
class _Response(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *exc): return False
urllib.request.urlopen = lambda request, timeout=None: _Response(CSV.encode())
"""


def _run(script: str, *args: str, patch: str = "") -> subprocess.CompletedProcess[str]:
    """Run a script in a new interpreter. ``patch`` is code that runs before the script."""
    command = [sys.executable, str(_ROOT / script), *args]
    if patch:
        command = [sys.executable, "-c", _RUN.format(patch=patch), str(_ROOT / script), *args]
    return subprocess.run(
        command, cwd=_ROOT, capture_output=True, text=True, timeout=120, check=False
    )


def _assert_json_alone(result: subprocess.CompletedProcess[str]) -> object:
    assert result.returncode == 0, result.stderr[-500:]
    data = json.loads(result.stdout)  # a log line on stdout makes this raise
    assert "loading_app_config" in result.stderr  # the log lines went to stderr
    return data


def test_the_rate_check_prints_one_json_object() -> None:
    data = _assert_json_alone(_run("scripts/fx/update_eur_usd.py", "--check", patch=_FX_PATCH))
    assert isinstance(data, dict) and data["new"] == {"rate": "1.10635", "month": "2026-11"}


def test_the_price_check_prints_one_json_object(tmp_path: Path) -> None:
    # The Scaleway list of this directory holds no id that the committed catalog can name: every
    # deepseek id is renamed. The test does not depend on the id in config/models.yaml.
    for source in _FIXTURES.iterdir():
        text = source.read_text()
        if source.name.startswith("scaleway"):
            text = re.sub(r"deepseek-v4\.1-flash-\d+", "deepseek-v4.1-flash-0000", text)
        (tmp_path / source.name).write_text(text)
    data = _assert_json_alone(
        _run("scripts/pricing/check_prices.py", "--from-dir", str(tmp_path), "--json")
    )
    assert isinstance(data, dict)
    statuses = {row["key"]: row["status"] for row in data["rows"]}
    assert statuses["deepseek-v4.1-flash-scaleway"] == "id_gone"
    assert statuses["claude_sonnet"] in {"same", "differs"}


def test_the_price_check_prints_a_table_by_default() -> None:
    result = _run("scripts/pricing/check_prices.py", "--from-dir", str(_FIXTURES))
    assert result.returncode == 0, result.stderr[-500:]
    assert result.stdout.lstrip().startswith("| Model")
