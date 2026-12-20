"""Cloudflare Access JWT verification.

Endpoints that trust a CF Access identity must verify the
``Cf-Access-Jwt-Assertion`` JWT against Cloudflare's per-team JWKS before
treating any forwarded email as authoritative. CF Access signs the JWT
with RS256 keys served from
``https://<team_domain>/cdn-cgi/access/certs`` and includes the verified
email in the ``email`` claim.

The Worker fronting ``artifacts.example.com`` forwards the JWT to the
gateway as ``X-Cf-Access-Jwt-Assertion`` so the gateway can re-verify
end-to-end. The Worker cannot be trusted to filter — only to forward.

Configuration: set ``cf_access_team_domain`` and ``cf_access_aud`` in
``personal_agent.config.settings``. When either is unset,
``get_verifier()`` returns ``None`` and call sites must fail closed.

The main app is a second Access application with its own audience
(``cf_access_main_aud``). ``get_main_app_verifier()`` serves it, under the same
fail-closed rule. The two verifiers never accept each other's tokens.

Every token must carry ``iss`` equal to ``https://<team_domain>`` (FRE-1887).

Only the main-app verifier can accept the probe identity (FRE-1887): a service-token JWT
has no ``email``, ``common_name`` equal to ``cf_access_probe_client_id`` and an empty
``sub``. The option is a constructor argument that defaults to off.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
import structlog

from personal_agent.config import settings
from personal_agent.security import create_guarded_http_client

log = structlog.get_logger(__name__)

# Refresh the JWKS at most once per hour under normal operation. A
# signing-key miss (kid not present) forces an immediate refresh.
_JWKS_TTL_SECONDS = 3600
# A forced refresh runs at most once per window, whatever the TTL says. Without it a
# caller that sends random ``kid`` values makes every request fetch from Cloudflare.
_JWKS_FORCE_REFRESH_COOLDOWN_SECONDS = 60
_JWKS_FETCH_TIMEOUT_SECONDS = 10.0
# After a failed TTL refresh with keys cached, retry the fetch after this many seconds.
_JWKS_STALE_RETRY_SECONDS = 60


_SCHEME_PREFIX = re.compile(r"^https?://", re.IGNORECASE)


def _normalise_team_domain(team_domain: str) -> str:
    """Return the bare, lowercase host of a stored team domain.

    The setting is a bare host in production. A scheme in any case, surrounding blanks and a
    trailing slash are tolerated, so the issuer and the certs URL come from one form. The
    issuer check runs for every token, and a wrong form would lock the owner out.

    Args:
        team_domain: The stored ``cf_access_team_domain``.

    Returns:
        The host, lowercase, with no scheme and no trailing slash.
    """
    domain = team_domain.strip().rstrip("/").strip()
    return _SCHEME_PREFIX.sub("", domain).rstrip("/").lower()


@dataclass(frozen=True)
class CFAccessClaims:
    """The claims we depend on from a verified CF Access JWT.

    ``probe`` is true only for the service-token claim set of the probe identity
    (FRE-1887), and only when the verifier was built to accept it. Then ``email`` is empty:
    the caller maps the claim set to ``probe_user_email``. Every other token has the verified
    ``email`` claim and ``probe`` false.
    """

    email: str
    sub: str
    aud: str
    iss: str
    probe: bool = False


class CFAccessVerifierError(RuntimeError):
    """Raised when a JWT fails verification.

    Verification failure modes are kept opaque to callers — the response
    to the client is always 401 regardless of which check failed, to
    avoid leaking signing-key state or claim shape.
    """


class CFAccessVerifier:
    """Cached JWKS client and JWT verifier scoped to a single team/aud."""

    def __init__(
        self, *, team_domain: str, audience: str, probe_client_id: str | None = None
    ) -> None:
        """Build a verifier for the given Cloudflare Access team + app aud.

        Args:
            team_domain: The team domain, with or without the ``https://`` scheme.
            audience: The audience tag of the Access application.
            probe_client_id: Opt-in for the probe identity (FRE-1887). When non-empty, a
                token with no ``email`` and with this ``common_name`` is accepted as the
                probe. Only the main-app verifier passes it. Empty or ``None`` (the
                default) means that the verifier accepts no token without an ``email``.
        """
        self._team_domain = _normalise_team_domain(team_domain)
        self._issuer = f"https://{self._team_domain}"
        self._audience = audience
        self._probe_client_id = (probe_client_id or "").strip()
        self._certs_url = f"https://{self._team_domain}/cdn-cgi/access/certs"
        self._jwks: dict[str, Any] = {}
        self._cached_at: float = 0.0
        self._last_forced_at: float | None = None
        self._lock = asyncio.Lock()

    @property
    def certs_url(self) -> str:
        """The JWKS endpoint URL this verifier polls."""
        return self._certs_url

    async def verify(self, token: str) -> CFAccessClaims:
        """Verify ``token`` against the team JWKS and configured audience.

        Args:
            token: The raw ``Cf-Access-Jwt-Assertion`` value.

        Returns:
            The verified claims subset.

        Raises:
            CFAccessVerifierError: When the token is empty, malformed,
                signed by an unknown key (even after JWKS refresh), has
                an ``aud`` mismatch, is expired, or is missing required
                claims.
        """
        if not token:
            raise CFAccessVerifierError("missing token")

        await self._ensure_jwks(force=False)
        try:
            unverified_header = jwt.get_unverified_header(token)
        except (jwt.InvalidTokenError, RecursionError) as exc:
            # RecursionError: a deeply nested header makes the JSON parser overflow.
            raise CFAccessVerifierError(f"malformed header: {exc}") from exc

        kid = unverified_header.get("kid")
        if not kid:
            raise CFAccessVerifierError("token header missing kid")

        key = self._find_key(kid)
        if key is None:
            # Possible key rotation — refresh once and retry.
            await self._ensure_jwks(force=True)
            key = self._find_key(kid)
            if key is None:
                raise CFAccessVerifierError(f"no signing key for kid={kid}")

        try:
            claims = jwt.decode(
                token,
                key=jwt.PyJWK(key).key,
                algorithms=["RS256"],
                audience=self._audience,
                issuer=self._issuer,
                options={"require": ["exp", "iat", "aud", "iss"]},
            )
        except (jwt.PyJWTError, RecursionError) as exc:
            # RecursionError: PyJWT < 2.15 let it escape. The 401 contract must not
            # depend on the library version.
            raise CFAccessVerifierError(f"verification failed: {exc}") from exc

        sub = str(claims.get("sub", ""))
        aud = str(claims.get("aud", ""))
        iss = str(claims.get("iss", ""))
        if claims.get("email") is not None:
            # Same test as the old ``require: ["email"]``: a null email claim is no email.
            return CFAccessClaims(
                email=str(claims["email"]).strip().lower(), sub=sub, aud=aud, iss=iss
            )
        if "email" not in claims and self._is_probe_claim_set(claims):
            return CFAccessClaims(email="", sub=sub, aud=aud, iss=iss, probe=True)
        # Names only: a refused token is never logged, and the common_name is a client id.
        raise CFAccessVerifierError(f"no email claim (claims: {sorted(claims)})")

    def _is_probe_claim_set(self, claims: dict[str, Any]) -> bool:
        """Return True when ``claims`` (no ``email``) are the service token of the probe.

        All of these must hold: the verifier has the probe opt-in, ``common_name`` is a
        string equal to the configured client id, and ``sub`` is the empty string. A missing
        ``sub`` is not the probe. The signature, ``exp``, ``iat``, ``aud`` and ``iss`` are
        already verified.
        """
        common_name = claims.get("common_name")
        sub = claims.get("sub")
        return (
            bool(self._probe_client_id)
            and isinstance(common_name, str)
            and common_name == self._probe_client_id
            and isinstance(sub, str)
            and sub == ""
        )

    def _force_cooling_down(self) -> bool:
        """Return True when a forced refresh ran less than the cooldown ago."""
        return (
            self._last_forced_at is not None
            and (time.monotonic() - self._last_forced_at) < _JWKS_FORCE_REFRESH_COOLDOWN_SECONDS
        )

    async def _ensure_jwks(self, *, force: bool) -> None:
        """Populate the JWKS cache.

        ``force=True`` bypasses the TTL but not the cooldown: a forced refresh that follows
        another forced attempt within ``_JWKS_FORCE_REFRESH_COOLDOWN_SECONDS`` is skipped,
        and the caller then sees an unknown ``kid`` and fails closed. A failed attempt
        starts the cooldown too, so a failing endpoint is not retried on every request.
        """
        if not force and self._jwks and (time.monotonic() - self._cached_at) < _JWKS_TTL_SECONDS:
            return
        async with self._lock:
            if force and self._force_cooling_down():
                # Checked only here, not before the lock: a request that arrives while a
                # forced fetch is in flight must queue behind it and read the fresh keys.
                return
            if (
                not force
                and self._jwks
                and (time.monotonic() - self._cached_at) < _JWKS_TTL_SECONDS
            ):
                return
            if force:
                self._last_forced_at = time.monotonic()
            try:
                async with create_guarded_http_client(
                    timeout=_JWKS_FETCH_TIMEOUT_SECONDS
                ) as client:
                    resp = await client.get(self._certs_url)
                    resp.raise_for_status()
                    self._jwks = resp.json()
                    self._cached_at = time.monotonic()
            except (httpx.HTTPError, ValueError) as exc:
                if force or not self._jwks:
                    raise
                # TTL refresh failed and keys are cached: keep serving them, so a
                # Cloudflare certs outage does not fail every request. Token expiry is
                # still enforced. Retry after the stale-retry delay, not on each request.
                self._cached_at = time.monotonic() - _JWKS_TTL_SECONDS + _JWKS_STALE_RETRY_SECONDS
                log.warning(
                    "cf_access_jwks_refresh_failed_serving_cached",
                    certs_url=self._certs_url,
                    error_class=type(exc).__name__,
                )
                return
            keys = self._jwks.get("keys", [])
            log.info(
                "cf_access_jwks_refreshed",
                certs_url=self._certs_url,
                key_count=len(keys) if isinstance(keys, list) else 0,
                forced=force,
            )

    def _find_key(self, kid: str) -> dict[str, Any] | None:
        for key in self._jwks.get("keys", []):
            if isinstance(key, dict) and key.get("kid") == kid:
                return key
        return None


_singleton: CFAccessVerifier | None = None


def get_verifier() -> CFAccessVerifier | None:
    """Return the process-wide verifier, or None if CF Access is unconfigured.

    Callers must fail closed when this returns ``None`` — refusing to
    authenticate is the only safe behavior on a misconfigured deployment.
    """
    global _singleton
    if _singleton is not None:
        return _singleton

    domain = settings.cf_access_team_domain
    aud = settings.cf_access_aud
    if not domain or not aud:
        return None

    _singleton = CFAccessVerifier(team_domain=domain, audience=aud)
    log.info(
        "cf_access_verifier_initialized",
        team_domain=domain,
        aud_prefix=aud[:12] + "…" if len(aud) > 12 else aud,
    )
    return _singleton


_main_app_singleton: CFAccessVerifier | None = None


def get_main_app_verifier() -> CFAccessVerifier | None:
    """Return the verifier for the main app's Access audience, or None if unconfigured.

    The main app and the artifact Worker are separate Access applications with
    different audiences, so a token for one fails on the other (ADR-0153 D11).
    Callers must fail closed when this returns ``None``.
    """
    global _main_app_singleton
    if _main_app_singleton is not None:
        return _main_app_singleton

    domain = settings.cf_access_team_domain
    aud = settings.cf_access_main_aud
    if not domain or not aud:
        return None

    # The probe opt-in belongs to this verifier alone (FRE-1887). The artifact verifier
    # above never sets it.
    _main_app_singleton = CFAccessVerifier(
        team_domain=domain,
        audience=aud,
        probe_client_id=settings.cf_access_probe_client_id,
    )
    log.info(
        "cf_access_main_app_verifier_initialized",
        team_domain=domain,
        aud_prefix=aud[:12] + "…" if len(aud) > 12 else aud,
    )
    return _main_app_singleton


def reset_verifier_for_testing() -> None:
    """Test-only hook to drop both singletons between scenarios."""
    global _singleton, _main_app_singleton
    _singleton = None
    _main_app_singleton = None
