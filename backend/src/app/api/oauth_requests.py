"""Shared bounded OAuth request parsing and sanitized errors."""

import re
from typing import cast

from fastapi import HTTPException, Request

from app.social.application.errors import (
    OAuthProviderError,
    OAuthStateError,
    OAuthStateStoreUnavailableError,
    PersistenceConflictError,
)

SAFE_PROVIDER_ERRORS = frozenset(
    {
        "timeout",
        "network_failure",
        "provider_unavailable",
        "rate_limited",
        "invalid_token",
        "permission_denied",
        "missing_profile_permission",
        "invalid_authorization_code",
        "account_restricted",
        "authentication_or_permission_failure",
    }
)
SAFE_OAUTH_ERRORS = SAFE_PROVIDER_ERRORS | {
    "session_conflict",
    "session_expired",
    "invalid_state",
    "connection_conflict",
    "provider_failure",
}


async def oauth_body(request: Request, *, complete: bool) -> dict[str, str]:
    if request.query_params:
        raise HTTPException(400, "Invalid authorization request")
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "Invalid authorization request") from None
    keys = {"state", "code"} if complete else {"state"}
    if not isinstance(body, dict):
        raise HTTPException(400, "Invalid authorization request")
    body = cast(dict[str, object], body)
    if set(body) != keys:
        raise HTTPException(400, "Invalid authorization request")
    result: dict[str, str] = {}
    for key in keys:
        value = body[key]
        pattern = r"[A-Za-z0-9_-]{43}" if key == "state" else r"[A-Za-z0-9_.~-]{1,2048}"
        if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
            raise HTTPException(400, "Invalid authorization request")
        result[key] = value
    return result


def oauth_failure(error: Exception) -> HTTPException:
    if isinstance(error, OAuthStateError):
        if str(error) == "Session unavailable":
            return HTTPException(409, "session_conflict")
        return HTTPException(
            409 if "superseded" in str(error) else 400,
            "connection_conflict" if "superseded" in str(error) else "invalid_state",
        )
    if isinstance(error, PersistenceConflictError):
        return HTTPException(409, "connection_conflict")
    if isinstance(error, OAuthStateStoreUnavailableError):
        return HTTPException(503, "Instagram connection is unavailable")
    if isinstance(error, OAuthProviderError):
        return HTTPException(
            502, error.kind if error.kind in SAFE_PROVIDER_ERRORS else "provider_failure"
        )
    return HTTPException(502, "provider_failure")
