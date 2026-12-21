"""Manual admission only. No public provisioning, passwords, mail or OAuth."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.api.session_auth import set_session_cookie, validate_origin
from app.config import Settings, get_settings
from app.identity.contracts import AuthenticationFailed
from app.identity.security import new_secret, valid_secret
from app.infrastructure.persistence.pilot_access import PilotAccess
from app.infrastructure.pilot_limits import PilotLimits

router = APIRouter(prefix="/api/v1/auth")


def get_pilot_access() -> PilotAccess:
    return PilotAccess()


class PilotProof(BaseModel):
    model_config = ConfigDict(extra="forbid")
    handle: str = Field(min_length=3, max_length=64, pattern=r"^[a-z0-9_-]+$")
    secret: str = Field(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$")


@router.get("/pilot-availability")
async def pilot_availability(
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, str | bool | None]:
    return {
        **({"legal_onboarding": True} if settings.legal_onboarding_enabled else {}),
        **({"read_only": True} if settings.read_only_enabled else {}),
        **({"canary_auth": True} if settings.canary_auth_enabled else {}),
        "mode": "real-user-pilot-v1"
        if settings.real_user_pilot_enabled
        else "temporary-synthetic-pilot-v1"
        if settings.temporary_pilot_enabled
        else None,
    }


@router.post("/pilot/{action}")
async def pilot_auth(
    action: str,
    body: PilotProof,
    request: Request,
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
    access: Annotated[PilotAccess, Depends(get_pilot_access)],
) -> dict[str, str | None]:
    if not settings.restricted_pilot_enabled or action not in {"redeem", "login"}:
        raise HTTPException(404, "Request unavailable")
    validate_origin(request, settings)
    key = settings.pilot_rate_key
    assert key is not None
    limiter = PilotLimits(key.get_secret_value(), access.sessions)
    # Network counter commits independently; rejected proofs cannot roll it back.
    if not await limiter.allow("auth-network", "loopback-proxy", 30, 600):
        raise HTTPException(429, "Request unavailable", headers={"Retry-After": "600"})
    if settings.canary_auth_enabled:
        from app.infrastructure.persistence.canary_access import CanaryAccess

        binding_name = "__Host-sb_canary_binding"
        binding = request.cookies.get(binding_name, "")
        if action == "redeem" and not valid_secret(binding):
            binding = new_secret()
        try:
            issued = await CanaryAccess(access.sessions).authenticate(
                body.handle, body.secret, binding, start=action == "redeem"
            )
        except AuthenticationFailed:
            raise HTTPException(401, "Request unavailable") from None
        if issued is None:
            response.set_cookie(binding_name, binding, max_age=600, httponly=True,
                                secure=True, samesite="lax", path="/")
        else:
            set_session_cookie(response, issued, settings)
            response.delete_cookie(
                binding_name, httponly=True, secure=True, samesite="lax", path="/"
            )
        return {"login_code": None}
    async with access.sessions() as session:
        known = await session.scalar(
            text("SELECT handle FROM pilot_access WHERE handle=:handle"), {"handle": body.handle}
        )
    # Only admitted identities allocate a bucket. Guessed handles share one key,
    # so arbitrary unauthenticated strings cannot grow the limiter table.
    if not await limiter.allow("auth-identity", str(known or "unknown"), 10, 600):
        raise HTTPException(401, "Request unavailable")
    try:
        issued, credential = await access.authenticate(
            body.handle, body.secret, redeem=action == "redeem"
        )
    except AuthenticationFailed:
        raise HTTPException(401, "Request unavailable") from None
    set_session_cookie(response, issued, settings)
    response.headers["Cache-Control"] = "private, no-store"
    return {"login_code": credential}
