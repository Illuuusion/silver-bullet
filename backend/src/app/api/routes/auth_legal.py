"""Public review copies; authenticated confirmations only for the current user."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.instagram_legal import PendingPrincipal, pending_cookie, pending_cookie_name
from app.api.session_auth import (
    SessionCreator,
    SessionMutation,
    set_session_cookie,
    validate_csrf,
    validate_origin,
)
from app.config import Settings, get_settings
from app.identity.application import IdentityService
from app.identity.contracts import AuthenticationFailed
from app.identity.legal import ConsentAction, LegalAcceptance, LegalUnavailable
from app.identity.security import csrf_token
from app.infrastructure.database import get_session
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository
from app.infrastructure.persistence.legal import (
    LegalDocument,
    LegalEvidence,
    accept,
    active_documents,
    authorize_confirmation,
    change_consent,
    draft_documents,
    has_current_agreement,
    projection,
)

router = APIRouter(prefix="/api/v1/auth/legal", tags=["legal"])
Session = Annotated[AsyncSession, Depends(get_session)]
Configuration = Annotated[Settings, Depends(get_settings)]


@router.get("/pending")
async def pending_status(
    request: Request,
    principal: PendingPrincipal,
    settings: Configuration,
) -> dict[str, object]:
    return {
        "required": True,
        "csrf_token": csrf_token(request.cookies[pending_cookie_name(settings)]),
        "expires_at": principal.principal.session.expires_at,
    }


@router.post("/pending/accept", status_code=204)
async def pending_accept(
    body: LegalAcceptance,
    request: Request,
    principal: PendingPrincipal,
    session: Session,
    settings: Configuration,
) -> Response:
    validate_origin(request, settings)
    validate_csrf(request, principal)
    try:
        await authorize_confirmation(
            session, principal.principal.user.id, principal.principal.session.id
        )
        await accept(session, principal.principal.user.id, body, "account_confirmation")
        service = IdentityService(SqlAlchemyIdentityRepository(session))
        # Revoke capability and issue app cookie atomically; concurrent POST loses.
        await service.revoke_current_session(principal)
        issued = await service.issue_session(principal.principal.user.id)
        await session.commit()
    except AuthenticationFailed:
        raise HTTPException(401, "OAuth verification expired") from None
    except LegalUnavailable:
        raise HTTPException(428, "legal_documents_changed") from None
    response = Response(status_code=204)
    pending_cookie(response, settings, None)
    set_session_cookie(response, issued, settings)
    return response


@router.post("/pending/cancel", status_code=204)
async def pending_cancel(
    request: Request,
    principal: PendingPrincipal,
    session: Session,
    settings: Configuration,
) -> Response:
    validate_origin(request, settings)
    validate_csrf(request, principal)
    try:
        await authorize_confirmation(
            session, principal.principal.user.id, principal.principal.session.id
        )
        await IdentityService(SqlAlchemyIdentityRepository(session)).revoke_current_session(
            principal
        )
    except AuthenticationFailed:
        raise HTTPException(401, "OAuth verification expired") from None
    await session.commit()
    response = Response(status_code=204)
    pending_cookie(response, settings, None)
    return response


@router.get("/documents")
async def documents(session: Session, settings: Configuration) -> dict[str, object]:
    copies = (
        [projection(row) for row in await active_documents(session)] or draft_documents()
        if (settings.legal_onboarding_enabled)
        else draft_documents()
    )
    return {"enabled": settings.legal_onboarding_enabled, "documents": copies}


@router.get("/documents/{document_id}/{version}/{language}")
async def document(
    document_id: str, version: str, language: str, session: Session, settings: Configuration
) -> dict[str, object]:
    if settings.legal_onboarding_enabled:
        record = await session.get(LegalDocument, (document_id, version, language))
        if record is not None and record.status in {"active", "retired"}:
            return projection(record)
    for row in draft_documents() + draft_documents(archived=True):
        if (row["document_id"], row["version"], row["language"]) == (
            document_id,
            version,
            language,
        ):
            return row
    raise HTTPException(404, "document_unavailable")


@router.get("/status")
async def status(
    principal: SessionCreator, session: Session, settings: Configuration
) -> dict[str, object]:
    if not settings.legal_onboarding_enabled:
        return {"required": False, "history": []}
    rows = (
        await session.scalars(
            select(LegalEvidence)
            .where(LegalEvidence.user_id == principal.principal.user.id)
            .order_by(LegalEvidence.occurred_at, LegalEvidence.id)
        )
    ).all()
    return {
        "required": not await has_current_agreement(session, principal.principal.user.id),
        "history": [
            {
                key: getattr(r, key)
                for key in ("document_id", "version", "language", "action", "method", "occurred_at")
            }
            for r in rows
        ],
    }


@router.post("/accept", status_code=204)
async def confirm(
    body: LegalAcceptance, principal: SessionMutation, session: Session, settings: Configuration
) -> None:
    if not settings.legal_onboarding_enabled:
        raise HTTPException(409, "legal_onboarding_disabled")
    try:
        await authorize_confirmation(
            session, principal.principal.user.id, principal.principal.session.id
        )
        await accept(session, principal.principal.user.id, body, "account_confirmation")
    except AuthenticationFailed:
        raise HTTPException(401, "Authentication required") from None
    except LegalUnavailable:
        raise HTTPException(428, "legal_documents_changed") from None
    await session.commit()


@router.post("/consent", status_code=204)
async def consent(
    body: ConsentAction, principal: SessionMutation, session: Session, settings: Configuration
) -> None:
    if not settings.legal_onboarding_enabled:
        raise HTTPException(409, "legal_onboarding_disabled")
    try:
        await authorize_confirmation(
            session, principal.principal.user.id, principal.principal.session.id
        )
        await change_consent(session, principal.principal.user.id, body)
    except AuthenticationFailed:
        raise HTTPException(401, "Authentication required") from None
    except LegalUnavailable:
        raise HTTPException(409, "consent_unavailable") from None
    await session.commit()
