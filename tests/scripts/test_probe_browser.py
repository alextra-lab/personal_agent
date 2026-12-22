# ruff: noqa: D103
"""The browser probe sends the Access headers to the Seshat origin only (FRE-1919).

The integration tests start a real headless Chromium against a fake PWA on loopback. They need
``npm ci`` in ``seshat-pwa`` and the Chromium of the pinned Playwright, so they skip without them
(the backend CI job has neither). They also never touch the gateway log: the owner-turn check is
replaced by an empty log.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from scripts.probe import browser_turn
from scripts.probe.credentials import ProbeConfigError, load_credentials

from tests.scripts import probe_fake_pwa
from tests.scripts.probe_fake_pwa import CLIENT_ID, CLIENT_SECRET, JWT_COOKIE, TRACE, FakePwa

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node")


def _chromium_ready() -> bool:
    if NODE is None or not browser_turn.PLAYWRIGHT_DIR.is_dir():
        return False
    probe = (
        "const {createRequire}=require('node:module');"
        f"const r=createRequire({json.dumps(str(ROOT / 'seshat-pwa' / 'package.json'))});"
        "const p=r('playwright').chromium.executablePath();"
        "process.exit(require('node:fs').existsSync(p)?0:1)"
    )
    return subprocess.run([NODE, "-e", probe], capture_output=True, check=False).returncode == 0


needs_browser = pytest.mark.skipif(
    not _chromium_ready(), reason="no seshat-pwa node_modules/Chromium"
)


# -- node: the policy module --------------------------------------------------------------


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_policy_module_node_tests_pass() -> None:
    done = subprocess.run(
        [NODE or "node", "--test", str(ROOT / "scripts" / "probe" / "browser" / "policy.test.mjs")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]


# -- python: credentials, owner check, file scan, command ----------------------------------


def _creds_file(path: Path, base: str, extra: str = "") -> Path:
    path.write_text(
        f"PROBE_BASE_URL={base}\nCF_PROBE_CLIENT_ID={CLIENT_ID}\n"
        f"CF_PROBE_CLIENT_SECRET={CLIENT_SECRET}\n{extra}"
    )
    path.chmod(0o600)
    return path


def test_pwa_url_defaults_to_the_gateway_origin_and_can_be_set(tmp_path: Path) -> None:
    plain = load_credentials(_creds_file(tmp_path / "a", "https://gw.example.invalid"))
    assert plain.pwa_origin == "https://gw.example.invalid"
    split = load_credentials(
        _creds_file(
            tmp_path / "b",
            "https://gw.example.invalid",
            "PROBE_PWA_URL=https://app.example.invalid/\n",
        )
    )
    assert split.pwa_origin == "https://app.example.invalid"


def test_pwa_url_must_be_https_and_name_its_own_key_in_the_error(tmp_path: Path) -> None:
    bad = _creds_file(
        tmp_path / "c", "https://gw.example.invalid", "PROBE_PWA_URL=http://app.example.invalid\n"
    )
    with pytest.raises(ProbeConfigError) as raised:
        load_credentials(bad)
    assert "PROBE_PWA_URL" in str(raised.value)
    assert CLIENT_SECRET not in str(raised.value)


def _log(*lines: str) -> str:
    return "\n".join(lines)


def _line(when: datetime, event: str, **fields: str) -> str:
    tail = " ".join(f"{k}={v}" for k, v in fields.items())
    return f"{when.strftime('%Y-%m-%dT%H:%M:%S.000000Z')} [info     ] {event:<32} [x.y] {tail}"


NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def test_owner_turn_in_flight_blocks() -> None:
    log = _log(_line(NOW - timedelta(seconds=30), "task_started", channel="CHAT", trace_id="t1"))
    result = browser_turn.check_owner_activity(log, now=NOW, quiet_s=300)
    assert result.busy and "owner" in result.reason and "in flight" in result.reason


def test_recent_finished_owner_turn_blocks_until_the_quiet_time_has_passed() -> None:
    start = NOW - timedelta(seconds=120)
    log = _log(
        _line(start, "task_started", channel="CHAT", trace_id="t1"),
        _line(start + timedelta(seconds=20), "task_completed", trace_id="t1"),
    )
    assert browser_turn.check_owner_activity(log, now=NOW, quiet_s=300).busy
    assert not browser_turn.check_owner_activity(log, now=NOW, quiet_s=60).busy


def test_a_finished_probe_turn_does_not_block_but_a_running_one_does() -> None:
    start = NOW - timedelta(seconds=30)
    done = _log(
        _line(start, "task_started", channel="CHAT", probe_turn="True", trace_id="t1"),
        _line(start, "task_completed", probe_turn="True", trace_id="t1"),
    )
    assert not browser_turn.check_owner_activity(done, now=NOW, quiet_s=300).busy
    running = _line(start, "task_started", channel="CHAT", probe_turn="True", trace_id="t2")
    assert browser_turn.check_owner_activity(running, now=NOW, quiet_s=300).busy


def test_system_tasks_and_an_empty_log_do_not_block() -> None:
    other = _line(NOW, "task_started", channel="SYSTEM", trace_id="t9")
    assert not browser_turn.check_owner_activity(other, now=NOW, quiet_s=300).busy
    assert not browser_turn.check_owner_activity("", now=NOW, quiet_s=300).busy


def test_owner_check_reads_a_coloured_log_line() -> None:
    line = "\x1b[2m2026-12-22T11:59:50.000000Z\x1b[0m [\x1b[32minfo     \x1b[0m] \x1b[1mtask_started\x1b[0m [a.b] channel=CHAT trace_id=tc"
    assert browser_turn.check_owner_activity(line, now=NOW, quiet_s=300).busy


def test_scan_finds_the_secret_in_every_form_and_passes_a_clean_folder(tmp_path: Path) -> None:
    secrets = ("id a/b", "sec ret+/=")
    (tmp_path / "clean.txt").write_text("nothing here")
    assert browser_turn.scan_for_secrets(tmp_path, secrets) == []
    (tmp_path / "plain.txt").write_text("x sec ret+/= y")
    (tmp_path / "encoded.txt").write_text(quote("id a/b", safe=""))
    (tmp_path / "b64.bin").write_bytes(b"\x00" + base64.b64encode(b"sec ret+/="))
    names = {p.name for p in browser_turn.scan_for_secrets(tmp_path, secrets)}
    assert names == {"plain.txt", "encoded.txt", "b64.bin"}


def test_hostnames_are_masked_in_every_scheme(tmp_path: Path) -> None:
    creds = load_credentials(
        _creds_file(
            tmp_path / "m",
            "https://gw.example.invalid",
            "PROBE_PWA_URL=https://app.example.invalid\n",
        )
    )
    text = (
        "https://gw.example.invalid/a wss://gw.example.invalid/ws/x ws://app.example.invalid/ "
        "https://app.example.invalid/b bare app.example.invalid and gw.example.invalid"
    )
    masked = browser_turn.mask_hostnames(text, creds)
    assert "example.invalid" not in masked
    assert "wss://<host>/ws/x" in masked and "<origin>/a" in masked


def test_make_target_has_no_secret_and_passes_the_message_by_variable() -> None:
    env = {**os.environ, "CF_PROBE_CLIENT_SECRET": CLIENT_SECRET, "CF_PROBE_CLIENT_ID": CLIENT_ID}
    out = subprocess.run(
        ["make", "-n", "-C", str(ROOT), "probe-browser", 'MSG=say "hi"; echo pwned'],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    ).stdout
    assert '--message="$MSG"' in out
    for word in (CLIENT_SECRET, CLIENT_ID, "CF-Access", "Authorization"):
        assert word not in out
    done = subprocess.run(
        ["make", "-C", str(ROOT), "probe-browser"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 2 and "MSG" in done.stdout + done.stderr


# -- integration: a real Chromium against the fake PWA -------------------------------------


async def _run_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *extra: str
) -> tuple[int, Path, FakePwa, str]:
    fake = FakePwa()
    main_server = await probe_fake_pwa.start(fake)
    other_server = await probe_fake_pwa.start(fake)
    try:
        fake.other_origin = f"http://127.0.0.1:{other_server.port}"
        fake.sibling_origin = f"http://localhost:{main_server.port}"
        creds = _creds_file(tmp_path / "creds", f"http://127.0.0.1:{main_server.port}")
        out_dir = tmp_path / "out"
        monkeypatch.setattr(browser_turn, "LOCK_PATH", tmp_path / "lock")
        monkeypatch.setattr(browser_turn, "_gateway_container", lambda: "fake")
        monkeypatch.setattr(browser_turn, "read_gateway_log", lambda _c: "")
        argv = [
            "--message",
            "hello",
            "--timeout",
            "30",
            "--credentials",
            str(creds),
            "--out-dir",
            str(out_dir),
            *extra,
        ]
        printed: list[str] = []
        monkeypatch.setattr(
            "builtins.print", lambda *a, **_k: printed.append(" ".join(map(str, a)))
        )
        code = await asyncio.to_thread(browser_turn.main, argv)
        return code, out_dir, fake, "\n".join(printed)
    finally:
        await main_server.close()
        await other_server.close()


@needs_browser
@pytest.mark.asyncio
async def test_headers_go_to_the_allowed_origin_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, _out, fake, printed = await _run_probe(tmp_path, monkeypatch)
    assert code == 0, printed
    # The page, the post and the echo are on the allowed origin: both headers arrive.
    for path in ("/", "/chat/stream", "/echo"):
        records = fake.for_path(path)
        assert records, path
        assert all(s.has_id and s.has_secret for s in records), path
    # The redirect hop of the page (/ to /c/<id>) carries the cookie, not the headers.
    hop = [s for s in fake.seen if s.path.startswith("/c/")]
    assert hop and not any(s.has_id or s.has_secret for s in hop)
    assert all(f"CF_Authorization={JWT_COOKIE}" in s.cookie for s in hop)
    # Another port, and the same port under another host name: no header at all.
    for path in ("/other", "/sibling"):
        records = fake.for_path(path)
        assert records, path
        assert not any(s.has_id or s.has_secret for s in records), path
    # A redirect to another host name: the target gets none.
    after = fake.for_path("/seen")
    assert after and not any(s.has_id or s.has_secret for s in after)
    assert not any(JWT_COOKIE in s.cookie for s in after)  # the cookie is host-scoped too
    assert "other_origins_without_headers: http://127.0.0.1:" in printed
    assert "header_leaks: 0" in printed


@needs_browser
@pytest.mark.asyncio
async def test_websocket_upgrade_carries_the_cookie_and_not_the_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _code, _out, fake, printed = await _run_probe(tmp_path, monkeypatch)
    upgrades = [s for s in fake.seen if s.path.startswith("/ws/")]
    assert upgrades, printed
    assert not any(s.has_id or s.has_secret for s in upgrades)
    assert "access_cookie_host_only: True" in printed
    assert all(f"CF_Authorization={JWT_COOKIE}" in s.cookie for s in upgrades)


@needs_browser
@pytest.mark.asyncio
async def test_service_worker_is_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _code, _out, fake, _printed = await _run_probe(tmp_path, monkeypatch)
    assert fake.for_path("/sw.js") == []


@needs_browser
@pytest.mark.asyncio
async def test_result_has_trace_answer_screenshot_and_console_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, out, _fake, printed = await _run_probe(tmp_path, monkeypatch)
    assert code == 0, printed
    assert f"trace_id: {TRACE}" in printed
    assert printed.rstrip().endswith("answer:\nfake answer")
    assert (out / "screenshot.png").read_bytes().startswith(b"\x89PNG")
    assert "console_errors: " in printed and "sessions 403" in printed
    assert "failed_requests: " in printed and "403 GET" in printed


@needs_browser
@pytest.mark.asyncio
async def test_the_answer_is_read_after_a_late_and_stepwise_draw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, _out, _fake, printed = await _run_probe(tmp_path, monkeypatch, "--message", "slow")
    assert code == 0, printed
    assert printed.rstrip().endswith("answer:\nfake answer")


@needs_browser
@pytest.mark.asyncio
async def test_no_file_and_no_output_holds_the_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fake page prints the secret it received to the console: the worst case.
    code, out, _fake, printed = await _run_probe(tmp_path, monkeypatch)
    assert code == 0, printed
    assert "server saw ***" in printed  # the redactor ran
    for secret in (CLIENT_ID, CLIENT_SECRET, "ticket-value-123"):
        assert secret not in printed
    assert browser_turn.scan_for_secrets(out, (CLIENT_ID, CLIENT_SECRET)) == []
    # Nothing that records headers is written: no trace, HAR or video.
    assert sorted(p.name for p in out.iterdir()) == ["screenshot.png"]


def test_a_seeded_secret_in_an_output_file_fails_the_run_and_deletes_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    creds = _creds_file(tmp_path / "creds", "http://127.0.0.1:9")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    monkeypatch.setattr(browser_turn, "LOCK_PATH", tmp_path / "lock")
    monkeypatch.setattr(browser_turn, "_gateway_container", lambda: "fake")
    monkeypatch.setattr(browser_turn, "read_gateway_log", lambda _c: "")

    def child_that_leaks(config: dict[str, Any], _t: int) -> dict[str, Any]:
        (Path(config["outDir"]) / "console.txt").write_text(json.dumps(config))
        return {"ok": True, "answer": "x"}

    monkeypatch.setattr(browser_turn, "_run_child", child_that_leaks)
    monkeypatch.setattr(browser_turn, "PLAYWRIGHT_DIR", tmp_path)
    code = browser_turn.main(
        ["--message", "hi", "--credentials", str(creds), "--out-dir", str(out_dir)]
    )
    assert code == 1
    assert not (out_dir / "console.txt").exists()


@needs_browser
@pytest.mark.asyncio
async def test_wire_check_catches_a_leak_when_the_handler_is_unsafe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeded negative: a handler that keeps the headers on a redirect must fail the run."""
    browser_dir = ROOT / "scripts" / "probe" / "browser"
    text = (browser_dir / "run.mjs").read_text()
    start = text.index("        const response = await route.fetch({")
    end_marker = "        await route.fulfill({ response });"
    end = text.index(end_marker) + len(end_marker)
    unsafe = (
        text[:start]
        + "        await route.continue({ headers: { ...request.headers(), ...extra } });"
        + text[end:]
    )
    unsafe = unsafe.replace("'./policy.mjs'", json.dumps((browser_dir / "policy.mjs").as_uri()))
    unsafe = unsafe.replace(
        "const here = path.dirname(fileURLToPath(import.meta.url));",
        f"const here = {json.dumps(str(browser_dir))};",
    )
    assert unsafe != text and "route.continue({ headers" in unsafe
    variant = tmp_path / "run_unsafe.mjs"
    variant.write_text(unsafe)
    monkeypatch.setattr(browser_turn, "RUNNER", variant)
    code, _out, fake, printed = await _run_probe(tmp_path, monkeypatch)
    assert code == 1, printed
    assert "header_leaks: 1" in printed
    assert "an Access header reached another origin" in printed
    assert [
        s for s in fake.for_path("/seen") if s.has_id
    ]  # the fake saw the header, as the check said
