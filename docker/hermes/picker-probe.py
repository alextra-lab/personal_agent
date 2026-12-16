"""Offline probe of the Webapp model picker (FRE-1845). Run it in the Hermes image with no network.

It builds the payload that the Webapp route `/api/model/options` builds, and counts every socket connect and
every name lookup. It prints names, numbers and model ids only, never a key. It exits 1 when:
  - a vendor provider shows another model list than `default_model` plus the keys of `models:` of `config.yaml`,
  - a vendor host is looked up or connected to (that would be a `/models` probe or an `/models` cache fill),
  - a configured `context_length` is not the one that Hermes resolves for the model.
Command (from `docker/hermes`, README "Vendor models", step "Picker proof"):

    docker run --rm --network none --tmpfs /h:rw,mode=755 -v "$PWD/config.yaml:/seed/config.yaml:ro" \
      -v "$PWD/picker-probe.py:/picker-probe.py:ro" -e HERMES_HOME=/h \
      -e HERMES_ANTHROPIC_KEY=fake -e HERMES_OPENAI_KEY=fake -e HERMES_OVH_KEY=fake -e HERMES_SCALEWAY_KEY=fake \
      --entrypoint /bin/sh <image> \
      -c 'cp /seed/config.yaml /h/config.yaml && cd /opt/hermes && /opt/hermes/.venv/bin/python /picker-probe.py'

The lookup of `models.dev` is expected (the old `config.yaml` makes it too; the proxy refuses it). The fake keys are
there only because the picker lists a provider whose `key_env` variable is set.
"""

# mypy: disable-error-code="import-not-found"
from __future__ import annotations

import socket
import sys
from urllib.parse import urlparse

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


def main() -> int:
    """Run the probe and return the exit status."""
    from agent.model_metadata import get_model_context_length
    from hermes_cli.config import get_compatible_custom_providers, load_config
    from hermes_cli.inventory import build_models_payload, load_picker_context

    cfg = load_config()
    vendors = {name: p for name, p in cfg["providers"].items() if name.startswith("vendor-")}
    payload = build_models_payload(load_picker_context())
    rows = {str(r.get("slug")): list(r.get("models") or []) for r in payload["providers"]}
    failures = 0
    for slug, models in sorted(rows.items()):
        print(f"ROW {slug}: {models}")

    for name, prov in sorted(vendors.items()):
        want = sorted({prov["default_model"], *prov["models"]})
        got = sorted(rows.get(f"custom:{name}", rows.get(name, [])))
        ok = got == want
        failures += not ok
        print(
            f"{'ok  ' if ok else 'FAIL'} {name}: the picker shows exactly default_model plus the keys of models ({len(got)} of {len(want)})"
        )

    custom = get_compatible_custom_providers(cfg)
    for name, prov in sorted(vendors.items()):
        for model, entry in sorted(prov["models"].items()):
            want_ctx = (entry or {}).get("context_length", prov.get("context_length"))
            got_ctx = get_model_context_length(
                model, base_url=prov["api"], provider=f"custom:{name}", custom_providers=custom
            )
            ok = got_ctx == want_ctx
            failures += not ok
            print(
                f"{'ok  ' if ok else 'FAIL'} {name} {model}: context {got_ctx} (config {want_ctx})"
            )

    hosts = {urlparse(p["api"]).hostname for p in vendors.values()}
    touched = sorted(a for a in attempts if any(h and h in a for h in hosts))
    ok = not touched
    failures += not ok
    print(f"{'ok  ' if ok else 'FAIL'} no lookup or connect to a vendor host (touched: {touched})")
    print(f"info all attempts: {sorted(set(attempts))}")
    print(f"{'PASSED' if not failures else 'FAILED'}: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
