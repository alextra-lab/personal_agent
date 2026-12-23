"""Which inference server a response names, and whether it is the one that the catalog routes to.

The provider entry names the server it expects (``ProviderDefinition.server``, FRE-1972). The
response reports a build in ``system_fingerprint`` (FRE-1588): llama.cpp puts ``b<number>-<hash>``
there, and Splash ``splash-<version>-<hash>``. A call is a mismatch only when the report names
a server and it is another one. A missing report is unknown, and so is a report in a form that
no server of the catalog uses. Neither is a mismatch.
"""

from __future__ import annotations

import re
from typing import Final

from personal_agent.llm_client.models import InferenceServer

_FINGERPRINT_FORMS: Final[tuple[tuple[re.Pattern[str], InferenceServer], ...]] = (
    (re.compile(r"^b\d+-"), "llama.cpp"),
    (re.compile(r"^splash-"), "splash"),
)


def server_of_fingerprint(fingerprint: str | None) -> InferenceServer | None:
    """Name the server whose build form the fingerprint has.

    Args:
        fingerprint: ``system_fingerprint`` as the response reported it, or ``None``.

    Returns:
        The server name, or ``None`` when the report is missing or has no known form.
    """
    if not fingerprint:
        return None
    for form, server in _FINGERPRINT_FORMS:
        if form.match(fingerprint):
            return server
    return None


def mismatched_server(configured: str | None, fingerprint: str | None) -> InferenceServer | None:
    """Return the server that answered when it is not the configured one.

    Args:
        configured: The server that the provider entry names, or ``None``.
        fingerprint: ``system_fingerprint`` as the response reported it, or ``None``.

    Returns:
        The server that the report names when it differs from ``configured``, else ``None``
        (the same server, no report, an unknown form, or no configured server).
    """
    if configured is None:
        return None
    reported = server_of_fingerprint(fingerprint)
    return reported if reported is not None and reported != configured else None
