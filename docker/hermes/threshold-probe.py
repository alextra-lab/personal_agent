"""Offline probe of the compaction threshold (FRE-1861). Run it in the Hermes image with no network.

It builds the real `AIAgent` of Hermes for a Qwen4 session and for each vendor window. Hermes checks the compression
model only when a request first reaches 64,000 tokens (`agent/conversation_compression_feasibility.py`,
`ensure_compression_feasibility_checked`), and that check can lower the threshold to the window of the compression
model. The probe calls the same function with 64,000 and reads the threshold that the compressor holds afterwards
(the value that `agent.log` prints as `threshold=`). It counts every socket connect and every name lookup, and it prints names and
numbers only, never a key. It exits 1 when:
  - `auxiliary.compression.context_length` is not 65,536 (the ceiling of a paid session, FRE-1845),
  - the Qwen4 threshold is above that ceiling,
  - the Qwen4 threshold plus the output cap (`providers.qwen4.extra_body.max_tokens`) is above the Qwen4 window,
  - a vendor session has a threshold above that ceiling,
  - the probe tried to reach a host other than the Caddy egress listener.
Command (from `docker/hermes`, README "Compaction window"):

    docker run --rm --network none --tmpfs /h:rw,mode=755 -v "$PWD/config.yaml:/seed/config.yaml:ro" \
      -v "$PWD/threshold-probe.py:/threshold-probe.py:ro" -e HERMES_HOME=/h \
      -e HERMES_ANTHROPIC_KEY=fake -e HERMES_OPENAI_KEY=fake -e HERMES_OVH_KEY=fake -e HERMES_SCALEWAY_KEY=fake \
      --entrypoint /bin/sh <image> \
      -c 'cp /seed/config.yaml /h/config.yaml && cd /opt/hermes && /opt/hermes/.venv/bin/python /threshold-probe.py'
"""

# mypy: disable-error-code="import-not-found"
from __future__ import annotations

import socket
import sys

CEILING = 65536
attempts: list[str] = []
_connect = socket.socket.connect
_lookup = socket.getaddrinfo


def _count_connect(self: socket.socket, address: object, *args: object, **kwargs: object) -> None:
    attempts.append(f"connect:{address}")
    return _connect(self, address, *args, **kwargs)  # type: ignore[arg-type]


def _count_lookup(host: object, *args: object, **kwargs: object) -> object:
    attempts.append(f"dns:{host}")
    return _lookup(host, *args, **kwargs)  # type: ignore[arg-type]


socket.socket.connect = _count_connect  # type: ignore[method-assign,assignment]
socket.getaddrinfo = _count_lookup  # type: ignore[assignment]


def _threshold(provider: str, model: str, base_url: str) -> tuple[int, int, int | None, bool]:
    """Return the window, the threshold, the ceiling and the warning of a fresh agent at 64,000 tokens."""
    from agent.conversation_compression_feasibility import ensure_compression_feasibility_checked
    from agent.model_metadata import MINIMUM_CONTEXT_LENGTH
    from run_agent import AIAgent

    agent = AIAgent(
        model=model,
        provider=provider,
        base_url=base_url,
        api_key="fake",
        quiet_mode=True,
        skip_memory=True,
        skip_context_files=True,
        platform="cli",
    )
    comp = agent.context_compressor
    ensure_compression_feasibility_checked(agent, MINIMUM_CONTEXT_LENGTH)
    return (
        int(comp.context_length),
        int(comp.threshold_tokens),
        comp._aux_context_ceiling,
        bool(agent._compression_warning),
    )


def main() -> int:
    """Run the probe and return the exit status."""
    from hermes_cli.config import load_config

    cfg = load_config()
    ceiling = CEILING
    out_cap = int(cfg["providers"]["qwen4"]["extra_body"]["max_tokens"])
    failures = 0
    configured = cfg["auxiliary"]["compression"].get("context_length")
    print(f"auxiliary.compression.context_length: {configured}")
    if configured != ceiling:
        print(f"FAIL auxiliary.compression.context_length is not {ceiling}")
        failures += 1
    print(f"qwen4 output cap: {out_cap}")

    qwen = cfg["providers"]["qwen4"]
    window, threshold, aux, warn = _threshold("qwen4", str(qwen["default_model"]), str(qwen["api"]))
    print(f"qwen4: window={window} threshold={threshold:,} aux_ceiling={aux} lowered={warn}")
    if threshold > ceiling:
        print(f"FAIL qwen4 threshold {threshold} is above the ceiling {ceiling}")
        failures += 1
    if threshold + out_cap > window:
        print(f"FAIL qwen4 threshold {threshold} + cap {out_cap} is above the window {window}")
        failures += 1

    vendor = cfg["providers"]["vendor-anthropic"]
    for model in vendor["models"]:
        window, threshold, aux, warn = _threshold(
            "vendor-anthropic", str(model), str(vendor["api"])
        )
        print(
            f"vendor-anthropic {model}: window={window} threshold={threshold:,} "
            f"aux_ceiling={aux} lowered={warn}"
        )
        if threshold > ceiling:
            print(
                f"FAIL vendor-anthropic {model} threshold {threshold} is above the ceiling {ceiling}"
            )
            failures += 1

    # The Caddy egress listener (`caddy`) is a Seshat host that the name lookup of the Qwen4 client may touch. No
    # network exists here, so nothing is sent. Any other host is a failure.
    other = sorted({a for a in attempts if a != "dns:caddy"})
    if other:
        print(f"FAIL the probe reached for the network: {other}")
        failures += 1
    print("OK" if not failures else f"{failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
