"""Print the owner's Signal account id (UUID) from the running signal-cli daemon. Prints nothing else.

Signal can hide a sender's phone number, so a message from the owner may carry only the UUID. The
Hermes adapter then sees no number and drops the message (plugins/platforms/signal/adapter.py:423).
The UUID goes into `pass` as hermes/owner-uuid, and write-env.sh adds it to SIGNAL_ALLOWED_USERS.

Run it inside the hermes container and pipe the output into `pass`, so that the UUID is never shown (see
docker/hermes/README.md, step 7):

    see the README: the value is captured first, and `pass insert` runs only when this script succeeded

It asks the daemon to resolve the owner NUMBER to its account id (JSON-RPC `getUserStatus` with the
owner number as the only recipient; signal-cli v0.14.11, GetUserStatusCommand.java, answers a list of
`{recipient, number, uuid, isRegistered}`). The daemon asks the Signal servers for this. The script
prints a UUID only when the answer holds exactly one registered entry for that number. In every other
case it exits with status 1 and prints nothing on stdout, so `pass` never stores a guess. It never
takes "the only identity" from the local list: that entry could belong to a stranger. The messages on
stderr name no number and no UUID.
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
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getUserStatus",
            "params": {"account": account, "recipient": [owner]},
        }
    ).encode()
    request = urllib.request.Request(
        f"{base}/api/v1/rpc", data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - fixed internal URL
            reply = json.load(response)
    except OSError, ValueError:
        _fail("the signal-cli daemon did not answer")
    statuses = reply.get("result") if isinstance(reply, dict) else None
    if not isinstance(statuses, list):
        _fail("the daemon returned no status list")
    matches = [
        s
        for s in statuses
        if isinstance(s, dict)
        and s.get("isRegistered") is True
        and s.get("uuid")
        and owner in (s.get("recipient"), s.get("number"))
    ]
    if len(matches) != 1:
        _fail(f"the owner number did not resolve to exactly one id ({len(matches)} found)")
    try:
        value = str(uuid.UUID(str(matches[0]["uuid"])))
    except ValueError:
        _fail("the daemon returned an id that is not a UUID")
    print(value)


main()
