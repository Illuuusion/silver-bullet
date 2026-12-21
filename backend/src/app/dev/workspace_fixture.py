"""Explicit synthetic fixture transitions for isolated mock development accounts only.

This is not an analyzer. Never import it from API, worker or production composition.
"""

import argparse
import asyncio
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.content.models import (
    ContentItem,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentVideoAnalysis,
)
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.representation_assembly import (
    DispatchRepresentationAssembly,
    ensure_representation_assembly,
)
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.analysis_status import AnalysisStatusInput
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.outbox import ContentPageSyncOutboxDispatcher


async def transition_fixture(
    account_id: UUID,
    state: str,
    *,
    completed: int = 0,
    sessions: async_sessionmaker[AsyncSession] = SessionLocal,
) -> None:
    settings = get_settings()
    if settings.environment != "development" or settings.instagram_integration_mode != "mock":
        raise ValueError("Synthetic workspace fixtures require development and mock mode")
    if state not in {"running", "failed", "completed"} or not 0 <= completed <= 50:
        raise ValueError("Invalid fixture transition")
    async with sessions() as session:
        account = await session.get(SocialAccount, account_id)
        if (
            account is None
            or account.platform != SocialPlatform.INSTAGRAM
            or not account.external_account_id.startswith("mock-")
        ):
            raise ValueError("Only isolated mock accounts may use synthetic fixtures")
        assets = list(
            (
                await session.scalars(
                    select(ContentMediaAsset)
                    .join(ContentItem)
                    .where(
                        ContentItem.social_account_id == account_id,
                        ContentMediaAsset.media_kind == "video",
                    )
                    .order_by(ContentItem.published_at.desc(), ContentItem.id.desc())
                    .limit(50)
                )
            ).all()
        )
        if any(
            asset.source_url is None
            or urlsplit(asset.source_url).hostname != "media.example.invalid"
            for asset in assets
        ):
            raise ValueError("Only unavailable mock media references may be simulated")
    marker = AnalysisStatusActivities(sessions)
    for n, asset in enumerate(assets):
        key = f"development-fixture:{asset.id}:r{asset.source_revision}"
        await marker.record_analysis_execution(
            AnalysisStatusInput(key, asset.id, "acquisition", "running", asset.source_revision)
        )
        if state == "failed" and n >= completed:
            await marker.record_analysis_execution(
                AnalysisStatusInput(key, asset.id, "acquisition", "failed", asset.source_revision)
            )
        if state == "completed" or n < completed:
            # Synthetic canonical facts, explicitly labelled and confined to mock
            # fixtures. No unavailable bytes are passed to real analysis services.
            async with sessions.begin() as session:
                current = await session.get(ContentMediaAsset, asset.id, with_for_update=True)
                assert current is not None
                current.acquisition_state = ContentMediaAcquisitionState.STORED
                current.storage_key = f"development-synthetic-fixture/{asset.id}"
                current.content_type, current.byte_size = "video/mp4", 1
                current.sha256 = "a" * 64
                existing = await session.scalar(
                    select(ContentVideoAnalysis.id).where(
                        ContentVideoAnalysis.media_asset_id == asset.id,
                        ContentVideoAnalysis.source_sha256 == "a" * 64,
                        ContentVideoAnalysis.measurement_version == 3,
                        ContentVideoAnalysis.config_version == "scene-0.30",
                    )
                )
                if existing is None:
                    session.add(
                        ContentVideoAnalysis(
                            media_asset_id=asset.id,
                            source_sha256="a" * 64,
                            schema_version=1,
                            measurement_version=3,
                            config_version="scene-0.30",
                            status="observed",
                            duration_seconds=Decimal(4),
                            width=800,
                            height=240,
                            frame_rate="25/1",
                            has_video_stream=True,
                            has_audio_stream=False,
                            cut_count=0,
                            cuts_per_minute=Decimal(0),
                        )
                    )
                await session.flush()
                await ensure_representation_assembly(session, asset.id)
            # Drain only this fixture asset's production assembly intents. No direct
            # representation build command is part of the synthetic happy path.
            dispatcher = ContentPageSyncOutboxDispatcher(
                _NoPageSync(),
                aggregate_id=asset.id,
                session_factory=sessions,
                representation_assembly=DispatchRepresentationAssembly(sessions),
            )
            while await dispatcher.dispatch_once():
                pass
            await marker.record_analysis_execution(
                AnalysisStatusInput(
                    key, asset.id, "acquisition", "completed", asset.source_revision
                )
            )


class _NoPageSync:
    async def start(self, data: object) -> str:
        raise RuntimeError("Fixture dispatcher cannot launch provider work")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Synthetic workspace fixture; mock development only"
    )
    parser.add_argument("account_id", type=UUID)
    parser.add_argument("state", choices=["running", "completed", "failed"])
    parser.add_argument("--completed", type=int, default=0)
    args = parser.parse_args()
    asyncio.run(transition_fixture(args.account_id, args.state, completed=args.completed))


if __name__ == "__main__":
    main()
