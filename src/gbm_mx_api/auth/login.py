"""Two-step login flow against ``auth.gbm.com``.

The flow:

1. :func:`start_login` posts email + password and either returns a
   :class:`Session` (no 2FA) or raises :class:`MfaRequired` carrying the
   challenge state.
2. :func:`complete_mfa` takes the TOTP code plus the challenge state and
   posts to the challenge endpoint to obtain the actual tokens.
3. :func:`login` is the high-level helper that orchestrates both steps using
   a caller-supplied ``totp_provider`` callable for the TOTP code.

Endpoints discovered in Phase 0 (see ``docs/02-endpoints-discovered.md``).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from gbm_mx_api.auth.session import Session
from gbm_mx_api.errors import ApiError, AuthError, MfaRequired, RateLimited
from gbm_mx_api.transport.http import HttpClient

# Public client id of the GBM web app. Not secret — visible in
# https://auth.gbm.com/signin?client_id=<this>.
DEFAULT_CLIENT_ID = "7c464570619a417080b300076e163289"

LOGIN_URL = "https://auth.gbm.com/api/v1/session/user"
CHALLENGE_URL = "https://auth.gbm.com/api/v1/session/user/challenge"

# CDMX downtown (Zócalo) — used when IP-based detection fails.
DEFAULT_LATITUDE = 19.4326
DEFAULT_LONGITUDE = -99.1332

TotpProvider = Callable[[], str]
"""Callable that returns a 6-digit TOTP code as a string."""


def detect_geo(timeout: float = 5.0) -> tuple[float, float]:
    """Look up an approximate (latitude, longitude) for the public IP.

    Uses the free ``ipapi.co`` service. On any failure (network, parsing,
    rate limit) falls back to CDMX coordinates. Never raises.
    """
    try:
        r = httpx.get("https://ipapi.co/json/", timeout=timeout)
        r.raise_for_status()
        data = r.json()
        lat = data.get("latitude")
        lon = data.get("longitude")
        if lat is not None and lon is not None:
            return float(lat), float(lon)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass
    return DEFAULT_LATITUDE, DEFAULT_LONGITUDE


def _resolve_geo(latitude: float | None, longitude: float | None) -> tuple[float, float]:
    """Fill in missing coordinates from detect_geo().

    `... or ...` would treat 0.0 (the equator / Greenwich meridian) as
    "missing" and overwrite a valid user-provided value — so this tests
    explicit None instead. Shared by start_login / complete_mfa / login,
    which used to carry three identical copies of this logic.
    """
    if latitude is not None and longitude is not None:
        return latitude, longitude
    lat, lon = detect_geo()
    return (
        lat if latitude is None else latitude,
        lon if longitude is None else longitude,
    )


def start_login(
    email: str,
    password: str,
    *,
    client_id: str = DEFAULT_CLIENT_ID,
    latitude: float | None = None,
    longitude: float | None = None,
) -> Session:
    """Start the login flow.

    Returns a fully usable :class:`Session` if the account does NOT have 2FA
    enabled (rare). Raises :class:`MfaRequired` otherwise — the caller must
    pass the resulting challenge state to :func:`complete_mfa`.

    Raises:
        AuthError: on 401/403 (bad credentials).
        ApiError: on other 4xx/5xx.
        MfaRequired: when 2FA is required (the common case).
    """
    latitude, longitude = _resolve_geo(latitude, longitude)

    try:
        with HttpClient(latitude=latitude, longitude=longitude) as http:
            body = http.post(
                LOGIN_URL,
                json={"clientid": client_id, "user": email, "password": password},
            )
    except AuthError as e:
        # The transport raises a bare AuthError for a 401/403 (e.g. a WAF
        # block) with no stage and a URL in its message. Tag it so callers
        # don't mistake a block at the login step for an MFA failure, and can
        # show a fixed message instead of leaking the raw URL.
        if e.stage is None:
            e.stage = "blocked"
        raise
    except ApiError as e:
        # GBM returns HTTP 422 NotAuthorizedException for bad credentials,
        # not the conventional 401. Reclassify so callers (and the
        # dashboard UI) can treat it as an auth failure rather than a
        # generic API error.
        if _looks_like_auth_failure(e):
            raise AuthError(
                _auth_error_message(e),
                status_code=e.status_code,
                body=e.body,
                request_id=e.request_id,
                stage="credentials",
            ) from e
        raise

    if not isinstance(body, dict):
        raise ApiError(
            f"Unexpected login response shape: {type(body).__name__}",
            status_code=200,
            body=body,
        )

    # Path A: no MFA — token included directly.
    if "accessToken" in body:
        return _session_from_response(body, client_id, latitude, longitude)

    # Path B: MFA required — surface challenge state to caller.
    if body.get("id") == "ChallengeRequired":
        info = body.get("challengeInfo") or {}
        return _raise_mfa_required(info)

    raise ApiError("Login response did not contain token or challenge.", status_code=200, body=body)


def complete_mfa(
    challenge: MfaRequired,
    code: str,
    *,
    client_id: str = DEFAULT_CLIENT_ID,
    latitude: float | None = None,
    longitude: float | None = None,
) -> Session:
    """Submit the TOTP ``code`` to complete a pending MFA challenge.

    Raises:
        AuthError: on 401/403 (wrong code, expired session).
        ApiError: on other failures.
    """
    if not (isinstance(code, str) and code.isdigit() and len(code) == 6):
        raise ValueError("TOTP code must be a 6-digit string.")

    latitude, longitude = _resolve_geo(latitude, longitude)

    try:
        with HttpClient(latitude=latitude, longitude=longitude) as http:
            body = http.post(
                CHALLENGE_URL,
                json={
                    "clientid": client_id,
                    "user": challenge.user,
                    "session": challenge.session,
                    "code": code,
                    "challengeType": challenge.challenge_type,
                },
            )
    except RateLimited:
        # GBM throttled the challenge (HTTP 429). This is NOT a wrong code —
        # let it propagate as RateLimited so the caller can tell the user to
        # wait instead of re-prompting for a code that will also be rejected.
        raise
    except ApiError as e:
        # Tag as an MFA-stage failure ONLY the statuses that actually mean the
        # challenge itself rejected us: 422 (wrong/expired code, bad body),
        # 401/403 (block). A 5xx or an unexpected 4xx is GBM being broken, not
        # a wrong code — let it propagate as the original ApiError so the caller
        # reports a service error instead of telling the user to re-enter a
        # code (which would burn another TOTP against a dead backend).
        if e.status_code in (401, 403, 422):
            raise AuthError(
                _auth_error_message(e),
                status_code=e.status_code,
                body=e.body,
                request_id=e.request_id,
                stage="mfa",
            ) from e
        raise

    if not isinstance(body, dict) or "accessToken" not in body:
        raise AuthError(
            "MFA response did not contain an access token.",
            status_code=200,
            body=body,
        )

    return _session_from_response(body, client_id, latitude, longitude)


def login(
    email: str,
    password: str,
    *,
    totp_provider: TotpProvider,
    client_id: str = DEFAULT_CLIENT_ID,
    latitude: float | None = None,
    longitude: float | None = None,
) -> Session:
    """High-level: do the full login flow, asking ``totp_provider`` for the code.

    ``totp_provider`` is called only if the account has 2FA enabled. It must
    return a string of exactly 6 digits.

    Example:

        from gbm_mx_api.auth import login

        session = login(
            email="...",
            password="...",
            totp_provider=lambda: input("TOTP: ").strip(),
        )
        session.save()
    """
    latitude, longitude = _resolve_geo(latitude, longitude)

    try:
        return start_login(
            email,
            password,
            client_id=client_id,
            latitude=latitude,
            longitude=longitude,
        )
    except MfaRequired as challenge:
        code = totp_provider()
        return complete_mfa(
            challenge,
            code,
            client_id=client_id,
            latitude=latitude,
            longitude=longitude,
        )


# ----------------------------------------------------------------------
# Internals
# ----------------------------------------------------------------------
# Known GBM error IDs that mean "credentials / TOTP rejected" — we treat
# these as AuthError so callers can react with a re-login UI instead of
# a generic API failure dialog.
_AUTH_FAILURE_IDS = frozenset({"NotAuthorizedException", "InvalidParameterException"})

# Human-friendly fallbacks for the rare case GBM returns a known error `id`
# but no `message`. GBM normally includes its own Spanish `message`, which
# takes precedence; this map only fills the gap.
#
# OBSERVED in the wild: only `CodeMismatchException` (code 203, wrong/expired
# TOTP). The other ids are ASSUMED — they follow Cognito's conventional names
# and GBM fronts a Cognito pool, but we have not captured them from GBM itself.
# They are safe as a best-effort message; do not treat their presence here as
# proof GBM emits them.
_AUTH_ERROR_BY_ID = {
    "CodeMismatchException": "El código que ingresaste es incorrecto o expiró.",
    "ExpiredCodeException": "El código expiró; genera uno nuevo e intenta de nuevo.",
    "NotAuthorizedException": "GBM rechazó las credenciales o el código.",
    "LimitExceededException": "Demasiados intentos; espera unos minutos antes de reintentar.",
    "TooManyRequestsException": "Demasiados intentos; espera unos minutos antes de reintentar.",
}


def _looks_like_auth_failure(error: ApiError) -> bool:
    """True if an ApiError from auth.gbm.com is really an auth failure.

    GBM uses HTTP 422 with id=NotAuthorizedException for wrong
    credentials and wrong/expired TOTP codes — not the conventional 401.
    """
    if not isinstance(error.body, dict):
        return False
    return error.body.get("id") in _AUTH_FAILURE_IDS


def _auth_error_message(error: ApiError) -> str:
    """Best human-friendly message we can pull from a GBM auth error body.

    Preference order: GBM's own ``message`` (user-facing Spanish), then a
    fallback keyed on the error ``id``, then a generic string.
    """
    if isinstance(error.body, dict):
        msg = error.body.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg
        err_id = error.body.get("id")
        if isinstance(err_id, str):
            by_id = _AUTH_ERROR_BY_ID.get(err_id)
            if by_id is not None:
                return by_id
    # Neutral final fallback: this helper serves both the credentials and the
    # MFA stage, so it must not assert which one failed.
    return "GBM rechazó la solicitud."


def _session_from_response(
    body: dict[str, Any],
    client_id: str,
    latitude: float,
    longitude: float,
) -> Session:
    return Session(
        access_token=body["accessToken"],
        identity_token=body.get("identityToken") or body.get("idToken"),
        refresh_token=body.get("refreshToken"),
        token_type=body.get("tokenType", "Bearer"),
        expires_in=int(body.get("expiresIn", 3600)),
        latitude=latitude,
        longitude=longitude,
        client_id=client_id,
    )


def _raise_mfa_required(info: dict[str, Any]) -> Session:
    """Always raises MfaRequired — return type is a lie for the caller's flow."""
    challenge_type = info.get("challengeType", "SOFTWARE_TOKEN_MFA")
    session = info.get("session")
    user = info.get("user")
    if not (isinstance(session, str) and isinstance(user, str)):
        raise ApiError(
            "Challenge response missing session/user fields.",
            status_code=200,
            body=info,
        )
    raise MfaRequired(challenge_type=challenge_type, session=session, user=user)
