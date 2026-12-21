"""Cookie-authenticated workspace reads and existing Decision actions."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import select
from starlette.responses import Response

from app.api.account_scope import AccountCreator
from app.api.creator_auth import Session
from app.api.routes.decisions import LinkContentRequest, Service, TrialNumber
from app.api.session_auth import SessionCreator, SessionMutation
from app.config import Settings, get_settings
from app.content.analysis_retry import (
    AnalysisRetryResult,
    RetryCurrentContentAnalysis,
    RetryOutcome,
)
from app.creators.workspace import CreatorWorkspace
from app.decision.outcome import DispositionStatus
from app.decision.presentation import CreatorDecisionViewV1
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.analysis_retry import SqlAlchemyAnalysisRetry
from app.infrastructure.persistence.creator_decision_views import (
    CreatorDecisionConflict,
    CreatorDecisionNotFound,
)
from app.infrastructure.persistence.creator_drafts import CreatorDraft, CreatorDrafts, SaveDraft
from app.infrastructure.persistence.creator_workspace import GetCreatorWorkspace
from app.infrastructure.read_only_media import LocalImageSnapshot
from app.infrastructure.reel_thumbnails import ReadReelThumbnail
from app.planning.draft_publication import DraftPublication, LinkDraftPublication
from app.planning.reel_briefs import PrepareBrief, PreparedBrief, ReelReferenceCandidate
from app.social.application.browser_connections import ConnectionActor
from app.social.models import SocialAccount

router = APIRouter(prefix="/api/v1/workspace", tags=["workspace"])


def get_workspace() -> GetCreatorWorkspace:
    if get_settings().temporary_pilot_enabled:
        # execute_pilot never inspects provider scopes or constructs a connector.
        return GetCreatorWorkspace(basic_scope="", insights_scope="")
    from app.infrastructure.platforms.instagram.oauth import INSTAGRAM_REELS_INSIGHTS_SCOPES

    return GetCreatorWorkspace(
        basic_scope=INSTAGRAM_REELS_INSIGHTS_SCOPES[0],
        insights_scope=INSTAGRAM_REELS_INSIGHTS_SCOPES[1],
    )


def get_analysis_retry() -> RetryCurrentContentAnalysis:
    return RetryCurrentContentAnalysis(SqlAlchemyAnalysisRetry())


def get_reel_thumbnail() -> ReadReelThumbnail:
    settings = get_settings()
    if settings.read_only_enabled:
        return ReadReelThumbnail(LocalImageSnapshot(settings.read_only_media_root))
    return ReadReelThumbnail(
        S3ObjectStorage(
            endpoint_url=settings.s3_endpoint_url,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            bucket=settings.s3_bucket,
        ),
        provider_covers=settings.closed_team_test_enabled,
    )


@router.get("/content/{content_id}/thumbnail")
async def reel_thumbnail(
    content_id: UUID,
    principal: AccountCreator,
    service: Annotated[ReadReelThumbnail, Depends(get_reel_thumbnail)],
) -> Response:
    result = await service.execute(principal.creator.id, content_id, principal.social_account_id)
    if result is None:
        raise HTTPException(404, "Preview unavailable")
    data, content_type = result
    return Response(
        data,
        media_type=content_type,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/status", response_model=CreatorWorkspace)
async def workspace_status(
    request: Request,
    principal: AccountCreator,
    service: Annotated[GetCreatorWorkspace, Depends(get_workspace)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CreatorWorkspace:
    if request.query_params:
        raise HTTPException(400, "Invalid status request")
    execute = service.execute_pilot if settings.temporary_pilot_enabled else service.execute
    return await execute(
        ConnectionActor(
            user_id=principal.principal.user.id,
            session_id=principal.principal.session.id,
            creator_id=principal.creator.id,
            social_account_id=principal.social_account_id,
        )
    )


async def owned_account(
    principal: SessionCreator,
    session: Session,
    x_social_account_id: Annotated[UUID, Header()],
) -> UUID:
    if (
        await session.scalar(
            select(SocialAccount.id).where(
                SocialAccount.id == x_social_account_id,
                SocialAccount.creator_id == principal.creator.id,
            )
        )
        is None
    ):
        raise HTTPException(404, "Account or Decision not found")
    return x_social_account_id


Account = Annotated[UUID, Depends(owned_account)]


@router.get("/insights")
async def pilot_insights(principal: SessionCreator, account: Account) -> object:
    if not get_settings().real_user_pilot_enabled:
        raise HTTPException(404, "Unavailable")
    from app.infrastructure.pilot_insights import ReadPilotInsights

    return await ReadPilotInsights().execute(principal.creator.id, account)


@router.post("/ideas/prepare", status_code=204)
async def prepare_neutral_pilot_idea(
    request: Request, principal: SessionMutation, account: Account
) -> None:
    if not get_settings().real_user_pilot_enabled:
        raise HTTPException(404, "Unavailable")
    if request.query_params or await request.body():
        raise HTTPException(400, "This action has no request parameters")
    from app.infrastructure.pilot_ideas import PreparePilotIdea

    try:
        await PreparePilotIdea().execute(principal.creator.id, account)
    except (CreatorDecisionConflict, ValueError):
        raise HTTPException(409, "Idea unavailable; refresh workspace") from None


@router.post("/content/{content_id}/retry-analysis", response_model=AnalysisRetryResult)
async def retry_analysis(
    content_id: UUID,
    request: Request,
    principal: SessionMutation,
    account: Account,
    service: Annotated[RetryCurrentContentAnalysis, Depends(get_analysis_retry)],
    if_match: Annotated[str, Header(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")],
) -> AnalysisRetryResult:
    if request.query_params or await request.body():
        raise HTTPException(400, "Invalid retry request")
    result = await service.execute(principal.creator.id, account, content_id, if_match)
    if result.outcome == RetryOutcome.NOT_FOUND:
        raise HTTPException(404, "Content not found")
    return result


def get_drafts() -> CreatorDrafts:
    return CreatorDrafts()


DraftService = Annotated[CreatorDrafts, Depends(get_drafts)]


@router.post("/decisions/{decision_id}/use", response_model=CreatorDraft)
async def use_idea(
    decision_id: UUID, principal: SessionMutation, account: Account, service: DraftService
) -> CreatorDraft:
    try:
        return await service.use(principal.creator.id, account, decision_id)
    except CreatorDecisionNotFound:
        raise HTTPException(404, "Decision not found") from None
    except CreatorDecisionConflict:
        raise HTTPException(409, "Idea unavailable; refresh workspace") from None


@router.get("/drafts", response_model=tuple[CreatorDraft, ...])
async def drafts(
    principal: SessionCreator, account: Account, service: DraftService
) -> tuple[CreatorDraft, ...]:
    return await service.list(principal.creator.id, account)


@router.get("/drafts/{brief_id}", response_model=CreatorDraft)
async def draft(
    brief_id: UUID, principal: SessionCreator, account: Account, service: DraftService
) -> CreatorDraft:
    try:
        return await service.get(principal.creator.id, account, brief_id)
    except CreatorDecisionNotFound:
        raise HTTPException(404, "Draft not found") from None


@router.post("/drafts/{brief_id}/prepare", response_model=PreparedBrief)
async def prepare_draft(
    brief_id: UUID,
    body: PrepareBrief,
    principal: SessionMutation,
    account: Account,
    service: DraftService,
) -> PreparedBrief:
    try:
        return await service.prepare(principal.creator.id, account, brief_id, body)
    except CreatorDecisionNotFound:
        raise HTTPException(404, "Draft not found") from None
    except CreatorDecisionConflict:
        raise HTTPException(409, "Draft changed; reload before preparing") from None


@router.post("/drafts/{brief_id}/save", response_model=CreatorDraft)
async def save_draft(
    brief_id: UUID,
    body: SaveDraft,
    principal: SessionMutation,
    account: Account,
    service: DraftService,
) -> CreatorDraft:
    try:
        return await service.save(principal.creator.id, account, brief_id, body)
    except CreatorDecisionNotFound:
        raise HTTPException(404, "Draft not found") from None
    except CreatorDecisionConflict:
        raise HTTPException(409, "Draft changed; reload before saving") from None


@router.get("/drafts/{brief_id}/references", response_model=tuple[ReelReferenceCandidate, ...])
async def draft_references(
    brief_id: UUID,
    principal: SessionCreator,
    account: Account,
    service: DraftService,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
) -> tuple[ReelReferenceCandidate, ...]:
    try:
        return await service.references(principal.creator.id, account, brief_id, offset=offset)
    except CreatorDecisionNotFound:
        raise HTTPException(404, "Draft not found") from None


@router.get("/drafts/{brief_id}/publications", response_model=tuple[DraftPublication, ...])
async def draft_publications(
    brief_id: UUID,
    principal: SessionCreator,
    account: Account,
    service: DraftService,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
) -> tuple[DraftPublication, ...]:
    try:
        return await service.publications(principal.creator.id, account, brief_id, offset=offset)
    except CreatorDecisionNotFound:
        raise HTTPException(404, "Draft not found") from None


@router.post("/drafts/{brief_id}/link-publication", response_model=CreatorDraft)
async def link_draft_publication(
    brief_id: UUID,
    body: LinkDraftPublication,
    principal: SessionMutation,
    account: Account,
    service: DraftService,
) -> CreatorDraft:
    try:
        return await service.link(principal.creator.id, account, brief_id, body)
    except CreatorDecisionNotFound:
        raise HTTPException(404, "Draft or publication not found") from None
    except CreatorDecisionConflict:
        raise HTTPException(409, "Draft or publication changed; reload") from None


@router.post("/decisions/{decision_id}/{action}", response_model=CreatorDecisionViewV1)
async def disposition(
    decision_id: UUID,
    action: str,
    principal: SessionMutation,
    account: Account,
    service: Service,
) -> CreatorDecisionViewV1:
    statuses = {"accept": DispositionStatus.ACCEPTED, "reject": DispositionStatus.REJECTED}
    if action not in {*statuses, "abandon"}:
        raise HTTPException(404, "Action unavailable")
    try:
        now = await service.database_now()
        if action in statuses:
            return await service.dispose(
                decision_id, principal.creator.id, account, statuses[action], now
            )
        return await service.abandon(decision_id, principal.creator.id, account, now)
    except CreatorDecisionNotFound:
        raise HTTPException(404, "Decision not found") from None
    except CreatorDecisionConflict:
        raise HTTPException(409, "Action unavailable") from None


@router.get("/decisions/{decision_id}/trials/{trial_number}/candidate-content")
async def candidates(
    decision_id: UUID,
    trial_number: TrialNumber,
    principal: SessionCreator,
    account: Account,
    service: Service,
    limit: Annotated[int, Query(ge=1, le=50)] = 50,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
):
    try:
        return await service.candidates(
            decision_id,
            trial_number,
            principal.creator.id,
            account,
            await service.database_now(),
            limit=limit,
            offset=offset,
        )
    except CreatorDecisionNotFound:
        raise HTTPException(404, "Decision not found") from None
    except CreatorDecisionConflict:
        raise HTTPException(409, "Action unavailable") from None


@router.post(
    "/decisions/{decision_id}/trials/{trial_number}/link-content",
    response_model=CreatorDecisionViewV1,
)
async def link(
    decision_id: UUID,
    trial_number: TrialNumber,
    body: LinkContentRequest,
    principal: SessionMutation,
    account: Account,
    service: Service,
) -> CreatorDecisionViewV1:
    try:
        return await service.link_content(
            decision_id,
            trial_number,
            body.content_item_id,
            principal.creator.id,
            account,
            await service.database_now(),
        )
    except CreatorDecisionNotFound:
        raise HTTPException(404, "Decision not found") from None
    except CreatorDecisionConflict:
        raise HTTPException(409, "Action unavailable") from None
