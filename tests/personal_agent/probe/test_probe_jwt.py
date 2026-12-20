"""FRE-1887: a Cloudflare Access service token maps to the probe identity.

These tests run the real verifier with real RS256 signatures. Only the JWKS fetch is stubbed.
The claim shape of a service-token JWT (no ``email``, ``common_name`` = the client id, empty
``sub``) is pinned here. Master records the live capture on the ticket.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
import structlog.testing
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, generate_private_key
from fastapi import HTTPException
from pydantic import ValidationError

from personal_agent.config import settings
from personal_agent.config.settings import AppConfig
from personal_agent.service import cf_access_jwt
from personal_agent.service.auth import resolve_request_email

_TEAM = "team.cloudflareaccess.com"
_ISS = f"https://{_TEAM}"
_MAIN_AUD = "main-app-audience-tag"
_WORKER_AUD = "worker-audience-tag"
_KID = "kid-1"
_OWNER = "owner@example.invalid"
_PROBE = "probe@example.invalid"
_CLIENT_ID = "0123456789abcdef.access"
_OTHER_CLIENT_ID = "fedcba9876543210.access"
_ABSENT = object()


def _b64url_uint(value: int) -> str:
    """B64url uint."""
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _jwk(key: RSAPrivateKey) -> dict[str, Any]:
    """Jwk."""
    numbers = key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "kid": _KID,
        "use": "sig",
        "alg": "RS256",
        "n": _b64url_uint(numbers.n),
        "e": _b64url_uint(numbers.e),
    }


def _sign(key: RSAPrivateKey, claims: dict[str, Any]) -> str:
    """Sign."""
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return jwt.encode(claims, pem, algorithm="RS256", headers={"kid": _KID})


def _base_claims(aud: str = _MAIN_AUD, iss: str = _ISS) -> dict[str, Any]:
    """Base claims."""
    now = int(time.time())
    return {"iss": iss, "aud": [aud], "iat": now - 60, "exp": now + 600}


def _owner_token(key: RSAPrivateKey, *, iss: str = _ISS, email: str = _OWNER) -> str:
    """Owner token."""
    return _sign(key, {**_base_claims(iss=iss), "email": email, "sub": "user-1"})


def _probe_token(
    key: RSAPrivateKey,
    *,
    common_name: object = _CLIENT_ID,
    sub: object = "",
    email: object = _ABSENT,
    aud: str = _MAIN_AUD,
    iss: str = _ISS,
) -> str:
    """Probe token."""
    claims: dict[str, Any] = {**_base_claims(aud=aud, iss=iss), "type": "app"}
    if common_name is not _ABSENT:
        claims["common_name"] = common_name
    if sub is not _ABSENT:
        claims["sub"] = sub
    if email is not _ABSENT:
        claims["email"] = email
    return _sign(key, claims)


@pytest.fixture
def rsa_key() -> RSAPrivateKey:
    """Rsa key."""
    return generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _production_auth(rsa_key: RSAPrivateKey, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Production posture with the probe configured, and a JWKS served from ``rsa_key``."""
    monkeypatch.setattr(settings, "gateway_auth_enabled", True)
    monkeypatch.setattr(settings, "agent_owner_email", _OWNER)
    monkeypatch.setattr(settings, "probe_user_email", _PROBE)
    monkeypatch.setattr(settings, "cf_access_probe_client_id", _CLIENT_ID)
    monkeypatch.setattr(settings, "cf_access_team_domain", _TEAM)
    monkeypatch.setattr(settings, "cf_access_aud", _WORKER_AUD)
    monkeypatch.setattr(settings, "cf_access_main_aud", _MAIN_AUD)
    jwks = {"keys": [_jwk(rsa_key)]}

    class _Resp:
        def raise_for_status(self) -> None:
            """Raise for status."""
            return None

        def json(self) -> dict[str, Any]:
            """Json."""
            return jwks

    class _Client:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            """Init."""
            pass

        async def __aenter__(self) -> _Client:
            """Aenter."""
            return self

        async def __aexit__(self, *exc: object) -> None:
            """Aexit."""
            return None

        async def get(self, url: str) -> _Resp:
            """Get."""
            return _Resp()

    monkeypatch.setattr(cf_access_jwt, "create_guarded_http_client", _Client)
    cf_access_jwt.reset_verifier_for_testing()
    yield
    cf_access_jwt.reset_verifier_for_testing()


def _request(token: str, *, method: str = "POST", path: str = "/chat") -> Any:
    """Request."""
    return SimpleNamespace(
        headers={"cf-access-jwt-assertion": token},
        method=method,
        url=SimpleNamespace(path=path),
    )


async def _status(token: str, *, method: str = "POST", path: str = "/chat") -> int | str:
    """Return the resolved email, or the HTTP status that the resolver raised."""
    try:
        return await resolve_request_email(_request(token, method=method, path=path))
    except HTTPException as exc:
        return exc.status_code


# AC1 -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac1_probe_claim_set_resolves_to_the_probe_user(rsa_key: RSAPrivateKey) -> None:
    """Ac1 probe claim set resolves to the probe user."""
    assert await _status(_probe_token(rsa_key)) == _PROBE


@pytest.mark.asyncio
async def test_probe_identity_is_still_bound_to_the_route_list(rsa_key: RSAPrivateKey) -> None:
    """A verified probe token on a route outside the list gets 403 (stage 1 allow-list)."""
    assert await _status(_probe_token(rsa_key), method="GET", path="/memory/interests") == 403


# AC2 -----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("common_name", [_OTHER_CLIENT_ID, _CLIENT_ID.upper(), _CLIENT_ID + " "])
async def test_ac2_any_other_common_name_is_401(rsa_key: RSAPrivateKey, common_name: str) -> None:
    """Ac2 any other common name is 401."""
    assert await _status(_probe_token(rsa_key, common_name=common_name)) == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("common_name", [None, 7, [_CLIENT_ID]])
async def test_a_common_name_that_is_not_a_string_is_401(
    rsa_key: RSAPrivateKey, common_name: object
) -> None:
    """A common name that is not a string is 401."""
    assert await _status(_probe_token(rsa_key, common_name=common_name)) == 401


# AC3 -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac3_neither_email_nor_common_name_is_401(rsa_key: RSAPrivateKey) -> None:
    """Ac3 neither email nor common name is 401."""
    assert await _status(_probe_token(rsa_key, common_name=_ABSENT)) == 401


@pytest.mark.asyncio
async def test_ac3_owner_jwt_resolves_as_before(rsa_key: RSAPrivateKey) -> None:
    """Ac3 owner jwt resolves as before."""
    assert await _status(_owner_token(rsa_key, email="Owner@Example.invalid ")) == _OWNER


# AC4 -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac4_with_the_setting_empty_a_probe_shaped_token_is_401(
    rsa_key: RSAPrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ac4 with the setting empty a probe shaped token is 401."""
    monkeypatch.setattr(settings, "cf_access_probe_client_id", "")
    monkeypatch.setattr(settings, "probe_user_email", "")
    cf_access_jwt.reset_verifier_for_testing()
    assert await _status(_probe_token(rsa_key)) == 401
    # An empty setting must not match an empty common_name either.
    assert await _status(_probe_token(rsa_key, common_name="")) == 401
    assert await _status(_owner_token(rsa_key)) == _OWNER


# AC5 -----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("sub", ["some-user", " ", _ABSENT, None])
async def test_ac5_a_non_empty_or_missing_sub_is_not_the_probe(
    rsa_key: RSAPrivateKey, sub: object
) -> None:
    """Ac5 a non empty or missing sub is not the probe."""
    assert await _status(_probe_token(rsa_key, sub=sub)) == 401


@pytest.mark.asyncio
async def test_ac5_a_probe_shaped_token_with_an_email_is_not_the_probe(
    rsa_key: RSAPrivateKey,
) -> None:
    """The email claim wins: the caller is that email, never the probe."""
    resolved = await _status(_probe_token(rsa_key, email="someone@example.invalid"))
    assert resolved == "someone@example.invalid"
    assert resolved != _PROBE


@pytest.mark.asyncio
async def test_ac5_wrong_audience_is_401(rsa_key: RSAPrivateKey) -> None:
    """Ac5 wrong audience is 401."""
    assert await _status(_probe_token(rsa_key, aud=_WORKER_AUD)) == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("iss", ["https://other.cloudflareaccess.com", _TEAM, _ISS + "/x"])
async def test_ac5_wrong_iss_is_401_for_owner_and_probe(rsa_key: RSAPrivateKey, iss: str) -> None:
    """Ac5 wrong iss is 401 for owner and probe."""
    assert await _status(_owner_token(rsa_key, iss=iss)) == 401
    assert await _status(_probe_token(rsa_key, iss=iss)) == 401


@pytest.mark.asyncio
async def test_a_token_without_iss_is_401(rsa_key: RSAPrivateKey) -> None:
    """A token without iss is 401."""
    claims = {**_base_claims(), "email": _OWNER, "sub": "u"}
    del claims["iss"]
    assert await _status(_sign(rsa_key, claims)) == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [
        _TEAM,
        f"{_TEAM}/",
        f" {_TEAM} ",
        f"https://{_TEAM}",
        "Team.Cloudflareaccess.com",
        f"HTTPS://{_TEAM}/",
        f"http://{_TEAM}",
    ],
)
async def test_the_issuer_check_accepts_the_owner_for_each_storage_form_of_the_team_domain(
    rsa_key: RSAPrivateKey, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """A wrong issuer check would lock the owner out of production."""
    monkeypatch.setattr(settings, "cf_access_team_domain", stored)
    cf_access_jwt.reset_verifier_for_testing()
    assert await _status(_owner_token(rsa_key)) == _OWNER


# AC6 -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac6_the_artifact_verifier_refuses_a_probe_shaped_token(
    rsa_key: RSAPrivateKey,
) -> None:
    """Ac6 the artifact verifier refuses a probe shaped token."""
    artifact_verifier = cf_access_jwt.get_verifier()
    assert artifact_verifier is not None
    token = _probe_token(rsa_key, aud=_WORKER_AUD)
    with pytest.raises(cf_access_jwt.CFAccessVerifierError):
        await artifact_verifier.verify(token)
    # Seeded negative: the main-app verifier accepts the same shape for the main audience.
    main_verifier = cf_access_jwt.get_main_app_verifier()
    assert main_verifier is not None
    assert (await main_verifier.verify(_probe_token(rsa_key))).probe is True


@pytest.mark.asyncio
async def test_a_default_built_verifier_never_accepts_the_probe(rsa_key: RSAPrivateKey) -> None:
    """A default built verifier never accepts the probe."""
    verifier = cf_access_jwt.CFAccessVerifier(team_domain=_TEAM, audience=_MAIN_AUD)
    with pytest.raises(cf_access_jwt.CFAccessVerifierError):
        await verifier.verify(_probe_token(rsa_key))


@pytest.mark.asyncio
async def test_a_probe_claim_with_no_probe_email_configured_is_401(
    rsa_key: RSAPrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defence in depth: the mapping target must exist, whatever the verifier accepted."""
    monkeypatch.setattr(settings, "probe_user_email", "")
    assert await _status(_probe_token(rsa_key)) == 401


@pytest.mark.asyncio
async def test_a_refused_token_logs_no_token_text_and_no_client_id(rsa_key: RSAPrivateKey) -> None:
    """A refusal logs an event, and neither the token nor the client id is in it."""
    token = _probe_token(rsa_key, common_name=_OTHER_CLIENT_ID)
    with structlog.testing.capture_logs() as logs:
        assert await _status(token) == 401
    events = [entry for entry in logs if entry["event"] == "request_jwt_invalid"]
    assert events, "the refusal must be logged (seeded check that the capture works)"
    dump = repr(logs)
    assert token not in dump
    assert _OTHER_CLIENT_ID not in dump
    assert _CLIENT_ID not in dump


@pytest.mark.asyncio
@pytest.mark.parametrize("with_common_name", [True, False])
async def test_a_null_email_claim_is_401_as_before(
    rsa_key: RSAPrivateKey, with_common_name: bool
) -> None:
    """PyJWT treats a null claim as missing, so ``email: null`` never was an owner token."""
    claims = {**_base_claims(), "email": None, "sub": ""}
    if with_common_name:
        claims["common_name"] = _CLIENT_ID
    assert await _status(_sign(rsa_key, claims)) == 401


# AC7 -----------------------------------------------------------------------


def test_ac7_only_the_client_id_set_refuses_to_start() -> None:
    """Ac7 only the client id set refuses to start."""
    with pytest.raises(ValidationError, match="both or neither"):
        AppConfig(cf_access_probe_client_id=_CLIENT_ID, probe_user_email="")


def test_ac7_only_the_probe_email_set_refuses_to_start() -> None:
    """Ac7 only the probe email set refuses to start."""
    with pytest.raises(ValidationError, match="both or neither"):
        AppConfig(cf_access_probe_client_id="", probe_user_email=_PROBE)


def test_ac7_a_blank_value_counts_as_unset() -> None:
    """Ac7 a blank value counts as unset."""
    with pytest.raises(ValidationError, match="both or neither"):
        AppConfig(cf_access_probe_client_id="   ", probe_user_email=_PROBE)


def test_ac7_both_or_neither_starts() -> None:
    """Ac7 both or neither starts."""
    assert AppConfig().cf_access_probe_client_id == ""
    cfg = AppConfig(
        cf_access_probe_client_id=_CLIENT_ID,
        probe_user_email=_PROBE,
        agent_owner_email=_OWNER,
    )
    assert cfg.cf_access_probe_client_id == _CLIENT_ID


@pytest.mark.parametrize(
    "stored",
    [
        "Team.Example.cloudflareaccess.com",
        "HTTPS://team.example.cloudflareaccess.com/",
        "http://team.example.cloudflareaccess.com",
        " https://Team.Example.cloudflareaccess.com/ ",
    ],
)
def test_every_storage_form_of_the_team_domain_gives_one_issuer_and_one_certs_url(
    stored: str,
) -> None:
    """The issuer and the certs URL come from the same normalised host."""
    verifier = cf_access_jwt.CFAccessVerifier(team_domain=stored, audience=_MAIN_AUD)
    assert verifier._issuer == "https://team.example.cloudflareaccess.com"
    assert verifier.certs_url == "https://team.example.cloudflareaccess.com/cdn-cgi/access/certs"
