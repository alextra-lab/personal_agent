"""Print the owner's Signal account id (UUID) from the running signal-cli daemon. Prints nothing else.

Signal can hide a sender's phone number, so a message from the owner may carry only the UUID. The
Hermes adapter then sees no number and drops the message (plugins/platforms/signal/adapter.py:423).
The UUID goes into `pass` as hermes/owner-uuid, and write-env.sh adds it to SIGNAL_ALLOWED_USERS.

Run it inside the hermes container, after the owner has sent one message to the bot, and pipe the
output into `pass`, so that the UUID is never shown (see docker/hermes/README.md, step 6):

    docker compose -p hermes exec -T hermes /opt/hermes/.venv/bin/python - < owner-uuid.py | pass insert -m hermes/owner-uuid

It asks the daemon for its known identities (JSON-RPC `listIdentities`). It picks the entry whose
number is the owner number. If no entry has that number, it picks the only identity, and refuses when
there are several. The messages on stderr name no number and no UUID.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
import uuid
from typing import NoReturn


def _fail(message: str) -> NoReturn:
    print(f"owner-uuid: {message}", file=sys.stderr)
    raise SystemExit(1)


def main() -> None:
    """Ask the daemon for its identities and print the owner's UUID."""
    base = os.environ.get("SIGNAL_HTTP_URL", "").rstrip("/")
    account = os.environ.get("SIGNAL_ACCOUNT", "")
    owner = os.environ.get("SIGNAL_ALLOWED_USERS", "").split(",")[0].strip()
    if not base or not account or not owner:
        _fail("SIGNAL_HTTP_URL, SIGNAL_ACCOUNT and SIGNAL_ALLOWED_USERS must be set")
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "listIdentities", "params": {"account": account}}
    ).encode()
    request = urllib.request.Request(
        f"{base}/api/v1/rpc", data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310 - fixed internal URL
            reply = json.load(response)
    except OSError:
        _fail("the signal-cli daemon did not answer")
    identities = reply.get("result")
    if not isinstance(identities, list):
        _fail("the daemon returned no identity list")
    with_uuid = [i for i in identities if isinstance(i, dict) and i.get("uuid")]
    by_number = [i for i in with_uuid if i.get("number") == owner]
    candidates = by_number or (with_uuid if len(with_uuid) == 1 else [])
    if len(candidates) != 1:
        _fail(
            "expected exactly one identity for the owner; found "
            f"{len(with_uuid)} identities. Ask the owner to send one message to the bot first"
        )
    try:
        value = str(uuid.UUID(str(candidates[0]["uuid"])))
    except ValueError:
        _fail("the daemon returned an id that is not a UUID")
    print(value)


main()
