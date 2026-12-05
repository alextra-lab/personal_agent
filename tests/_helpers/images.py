"""Image references that tests share with the compose files (FRE-1809)."""

from __future__ import annotations

import yaml  # type: ignore[import-untyped]

from personal_agent.config.config_guard import repo_root


def caddy_image() -> str:
    """Return the Caddy image of the cloud compose file, with its tag and digest.

    A test that starts Caddy with `docker run` uses this reference. The test then runs the
    same image as the deployment, and one edit of the compose file moves both.

    Returns:
        The image reference, for example ``caddy:2.11.2-alpine@sha256:...``.
    """
    doc = yaml.safe_load((repo_root() / "docker-compose.cloud.yml").read_text(encoding="utf-8"))
    return str(doc["services"]["caddy"]["image"])
