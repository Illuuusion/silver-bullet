"""Session-authenticated discovery. Saving delegates to existing Studio authorization."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.routes.creator_studio import Service, StudioMutation
from app.api.session_auth import SessionCreator, SessionMutation
from app.config import get_settings
from app.creator_studio.contracts import StudioConflict, StudioUnavailable
from app.identity.contracts import AuthenticatedCreator
from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider
from app.infrastructure.instagram_manual_search import ManualInstagramSearch
from app.infrastructure.persistence.trend_library import TrendLibrary
from app.infrastructure.trend_providers import (
    discovery_service,
    fresh_feed,
    hashtag_provider,
    manual_instagram_search,
)
from app.infrastructure.trend_workspace import StudioIdeaWorkspace
from app.trends.contracts import Mode, SaveIdea, Source
from app.trends.fresh import FreshFeed
from app.trends.hashtag import HashtagSearch
from app.trends.library import Category, EditTrend, Platform, SaveTrend, TrendIdea
from app.trends.service import TrendDiscoveryService

router = APIRouter(prefix="/api/v1/workspace/trends", tags=["trends"])


def get_discovery() -> TrendDiscoveryService:
    return discovery_service()


Discovery = Annotated[TrendDiscoveryService, Depends(get_discovery)]


async def get_library() -> AsyncGenerator[TrendLibrary]:
    try:
        yield TrendLibrary()
    except StudioConflict:
        raise HTTPException(
            409, "Trend already saved or note changed; reload the library"
        ) from None
    except StudioUnavailable:
        raise HTTPException(404, "Workspace or trend unavailable") from None


async def library_mutation(principal: SessionMutation) -> AuthenticatedCreator:
    if get_settings().read_only_enabled:
        raise HTTPException(403, "Read-only mode")
    return principal


Library = Annotated[TrendLibrary, Depends(get_library)]
LibraryMutation = Annotated[AuthenticatedCreator, Depends(library_mutation)]
Hashtags = Annotated[InstagramHashtagTrendProvider, Depends(hashtag_provider)]
ManualSearch = Annotated[ManualInstagramSearch, Depends(manual_instagram_search)]


@router.get("/instagram-search")
async def manual_search_status(principal: SessionCreator, service: ManualSearch) -> dict[str, Any]:
    return await service.status(principal.principal.user.id, datetime.now(UTC))


@router.post("/instagram-search")
async def manual_search(
    body: HashtagSearch, principal: LibraryMutation, service: ManualSearch
) -> dict[str, Any]:
    return await service.search(principal.principal.user.id, body, datetime.now(UTC))


@router.get("/instagram-hashtags")
async def hashtag_status(principal: SessionCreator, provider: Hashtags) -> dict[str, Any]:
    return await provider.current(principal.principal.user.id, datetime.now(UTC))


@router.post("/instagram-hashtags/search")
async def hashtag_search(
    body: HashtagSearch, principal: LibraryMutation, provider: Hashtags
) -> dict[str, Any]:
    return await provider.search(principal.principal.user.id, body, datetime.now(UTC))


@router.get("/library")
async def library_list(
    principal: SessionCreator,
    library: Library,
    search: Annotated[str, Query(max_length=200)] = "",
    category: Category | None = None,
    platform: Platform | None = None,
    order: Literal["newest", "oldest"] = "newest",
    offset: Annotated[int, Query(ge=0, le=100000)] = 0,
    limit: Annotated[int, Query(ge=1, le=50)] = 24,
) -> dict[str, Any]:
    return await library.listing(
        principal,
        search=search,
        category=category,
        platform=platform,
        order=order,
        offset=offset,
        limit=limit,
    )


@router.post("/library", status_code=201)
async def library_save(
    body: SaveTrend, principal: LibraryMutation, library: Library
) -> dict[str, Any]:
    return await library.create(principal, body)


@router.post("/library/{item_id}/save")
async def library_edit(
    item_id: UUID, body: EditTrend, principal: LibraryMutation, library: Library
) -> dict[str, Any]:
    return await library.edit(principal, item_id, body)


@router.post("/library/{item_id}/delete", status_code=204)
async def library_delete(item_id: UUID, principal: LibraryMutation, library: Library) -> None:
    await library.delete(principal, item_id)


@router.post("/library/{item_id}/ideas", status_code=201)
async def library_idea(
    item_id: UUID, body: TrendIdea, principal: StudioMutation, studio: Service, library: Library
) -> dict[str, object]:
    return await library.idea(
        principal, item_id, body.version, body.language, StudioIdeaWorkspace(studio, principal)
    )


@router.get("")
async def feed(
    principal: SessionCreator,
    discovery: Discovery,
    category: Annotated[str, Query(max_length=32)] = "all",
    tag: Annotated[str, Query(max_length=64)] = "",
    mode: Mode = "fresh",
    days: Annotated[int, Query(ge=0, le=30)] = 7,
    metrics_only: bool = False,
    source: Source = "all",
    youtube_consent: bool = False,
) -> dict[str, object]:
    try:
        return await discovery.feed(
            datetime.now(UTC),
            category=category,
            tag=tag,
            mode=mode,
            days=days,
            metrics_only=metrics_only,
            source=source,
            youtube_consent=youtube_consent,
        )
    except ValueError:
        raise HTTPException(400, "Invalid discovery filter") from None


@router.post("/ideas", status_code=201)
async def save_idea(
    body: SaveIdea, principal: StudioMutation, studio: Service, discovery: Discovery
) -> dict[str, object]:
    try:
        return await discovery.save_idea(
            body.item_id,
            body.language,
            datetime.now(UTC),
            StudioIdeaWorkspace(studio, principal),
            youtube_consent=body.youtube_consent,
        )
    except ValueError:
        raise HTTPException(404, "Idea unavailable") from None


@router.get("/fresh-videos")
async def fresh_videos(
    principal: SessionCreator,
    feed: Annotated[FreshFeed, Depends(fresh_feed)],
    category: Category = "study",
    tag: Annotated[str, Query(max_length=100)] = "",
) -> dict[str, Any]:
    try:
        return await feed.read(datetime.now(UTC), category, tag)
    except ValueError:
        raise HTTPException(400, "Invalid hashtag") from None
