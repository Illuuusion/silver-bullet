"""Create a deterministic local-only Strategy Draft demo dataset."""

import asyncio
import hashlib
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import delete, select

from app.analytics.content_feature_baselines import BuildContentFeatureBaseline
from app.analytics.creator_profile_baselines import BuildCreatorProfileBaseline
from app.analytics.performance_evidence import CreatorPerformanceEvidence
from app.config import get_settings
from app.content.media_assets import RegisterContentMediaAsset, RegisterContentMediaAssetInput
from app.content.models import ContentItem, ContentKind, MetricSnapshot
from app.content.transcripts import RegisterContentTranscript, RegisterContentTranscriptInput
from app.content.visual_observations import (
    RegisterContentVisualObservation,
    RegisterContentVisualObservationInput,
)
from app.creators.models import Creator
from app.dev.demo_media import DEMO_MEDIA_FIXTURES, fixture_metadata, fixture_storage_key
from app.infrastructure.database import SessionLocal, close_database
from app.infrastructure.ffmpeg_media_intelligence import (
    FfmpegMediaStructureAnalyzer,
    LocalFilesystemMediaAssetSource,
)
from app.infrastructure.persistence.content_feature_baseline_uow import (
    SqlAlchemyContentFeatureBaselineUnitOfWork,
)
from app.infrastructure.persistence.content_media_asset_uow import (
    SqlAlchemyContentMediaAssetUnitOfWork,
)
from app.infrastructure.persistence.content_transcript_uow import (
    SqlAlchemyContentTranscriptUnitOfWork,
)
from app.infrastructure.persistence.content_visual_observation_uow import (
    SqlAlchemyContentVisualObservationUnitOfWork,
)
from app.infrastructure.persistence.creator_profile_baseline_uow import (
    SqlAlchemyCreatorProfileBaselineUnitOfWork,
)
from app.infrastructure.persistence.performance_evidence import (
    SqlAlchemyContentPerformanceEvidenceRepository,
)
from app.infrastructure.persistence.strategy_proposal_uow import (
    SqlAlchemyCreatorStrategyProposalUnitOfWork,
)
from app.planning.models import CreatorStrategyProposal
from app.planning.strategy_proposals import (
    CreateCreatorStrategyProposal,
    CreateCreatorStrategyProposalInput,
)
from app.social.models import ProviderPayload, ProviderResourceType, SocialAccount, SocialPlatform

DEMO_CREATOR_ID = UUID("d0000000-0000-4000-8000-000000000001")
DEMO_ACCOUNT_ID = UUID("d0000000-0000-4000-8000-000000000002")
DEMO_NOW = datetime(2026, 10, 1, tzinfo=UTC)
DEMO_FIRST_PUBLISHED_AT = datetime(2026, 7, 28, tzinfo=UTC)
DEMO_SEED_VERSION = "demo-seed-v4"
DEMO_METRIC_OBSERVATION_AGES_DAYS = (7, 14)
METRICS = (
    "views",
    "reach",
    "likes",
    "comments",
    "shares",
    "saves",
    "watch_time_total_ms",
    "watch_time_average_ms",
)
METRIC_VALUES_AT_7_DAYS = (
    (210, 218, 195, 120, 175, 240, 6000, 295),
    (350, 125, 128, 195, 253, 310, 3700, 192),
    (290, 280, 225, 161, 166, 209, 8100, 345),
    (190, 190, 173, 137, 208, 242, 5600, 268),
    (270, 250, 212, 212, 268, 178, 7100, 300),
    (195, 192, 165, 131, 187, 222, 5000, 244),
    (300, 300, 233, 169, 145, 172, 5900, 282),
    (235, 221, 184, 143, 190, 210, 5600, 312),
    (290, 246, 202, 133, 199, 258, 6100, 260),
)
METRIC_CHANGES = (
    (160, 82, 45, 10, 15, 20, 3600, -12),
    (80, 55, 22, 5, 7, 10, 1500, 18),
    (190, 120, 50, 9, 14, 11, 4400, 35),
    (110, 70, 32, 8, 27, 33, 2300, -10),
    (140, 90, 43, 8, 12, 17, 4200, 40),
    (75, 48, 20, 4, 23, 28, 1800, 16),
    (210, 130, 57, 11, 5, 8, 3500, -8),
    (95, 64, 36, 7, 15, 20, 4900, 38),
    (100, 69, 28, 5, 26, 32, 2600, 20),
)


@dataclass(frozen=True)
class DemoSeedResult:
    creator_id: UUID
    creator_profile_baseline_id: UUID
    strategy_proposal_id: UUID


def demo_metric_observed_at(published_at: datetime, observation_index: int) -> datetime:
    return published_at + timedelta(days=DEMO_METRIC_OBSERVATION_AGES_DAYS[observation_index])


def demo_published_at(index: int) -> datetime:
    return DEMO_FIRST_PUBLISHED_AT + timedelta(days=index * 5)


def demo_metric_value(index: int, metric_index: int, observation_index: int) -> Decimal:
    value = METRIC_VALUES_AT_7_DAYS[index][metric_index]
    if observation_index == 1:
        value += METRIC_CHANGES[index][metric_index]
    return Decimal(value)


async def seed_demo() -> DemoSeedResult:
    if get_settings().environment != "development":
        raise RuntimeError("Demo seed is available only when APP_ENVIRONMENT=development")
    media_root = get_settings().media_analysis_local_root
    if media_root is None:
        raise RuntimeError(
            "Demo media root is required. Run `make demo-seed` so fixtures are generated "
            "and configured."
        )
    async with SessionLocal() as session:
        account = await session.get(SocialAccount, DEMO_ACCOUNT_ID)
        existing = await session.scalar(
            select(CreatorStrategyProposal)
            .where(CreatorStrategyProposal.creator_id == DEMO_CREATOR_ID)
            .order_by(CreatorStrategyProposal.created_at.desc())
            .limit(1)
        )
        if existing is not None:
            if account is None or account.provider_api_version != DEMO_SEED_VERSION:
                raise RuntimeError(
                    "An older Strategy Draft demo seed exists. "
                    "Run `make demo-seed-reset` to rebuild only demo-owned data."
                )
            return DemoSeedResult(
                DEMO_CREATOR_ID, existing.source_creator_profile_baseline_id, existing.id
            )
        creator = Creator(id=DEMO_CREATOR_ID, display_name="Strategy Draft Demo Creator")
        account = SocialAccount(
            id=DEMO_ACCOUNT_ID,
            creator_id=DEMO_CREATOR_ID,
            platform=SocialPlatform.INSTAGRAM,
            external_account_id="demo-strategy-draft-account",
            handle="demo_creator",
            display_name="Strategy Draft Demo",
            account_type="creator",
            raw_payload={"demo": True},
            provider_api_version=DEMO_SEED_VERSION,
            fetched_at=DEMO_NOW,
        )
        session.add_all((creator, account))
        await session.flush()
        content_items: list[ContentItem] = []
        for index in range(9):
            item = ContentItem(
                social_account_id=DEMO_ACCOUNT_ID,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=f"demo-reel-{index + 1}",
                kind=ContentKind.SHORT_VIDEO,
                caption=(
                    f"A practical creator workflow #{'planning' if index % 2 else 'strategy'} @demo"
                ),
                permalink=f"https://example.invalid/demo-reel-{index + 1}",
                published_at=demo_published_at(index),
                duration_seconds=Decimal(str(DEMO_MEDIA_FIXTURES[index].duration_seconds)),
                raw_payload={"demo": True},
                provider_api_version="demo-v1",
                fetched_at=DEMO_NOW,
            )
            session.add(item)
            content_items.append(item)
        await session.flush()
        for index, item in enumerate(content_items):
            payload = ProviderPayload(
                platform=SocialPlatform.INSTAGRAM,
                resource_type=ProviderResourceType.METRICS,
                external_id=f"demo-metrics-{index + 1}",
                social_account_id=DEMO_ACCOUNT_ID,
                content_item_id=item.id,
                payload_sha256=_sha(f"payload-{index}"),
                payload={"demo": True},
                provider_api_version=DEMO_SEED_VERSION,
                fetched_at=DEMO_NOW,
            )
            session.add(payload)
            await session.flush()
            for metric_index, metric in enumerate(METRICS):
                for observation_index in range(2):
                    session.add(
                        MetricSnapshot(
                            content_item_id=item.id,
                            provider_payload_id=payload.id,
                            metric_name=metric,
                            metric_value=demo_metric_value(index, metric_index, observation_index),
                            observed_at=demo_metric_observed_at(
                                demo_published_at(index), observation_index
                            ),
                            fetched_at=DEMO_NOW,
                        )
                    )
        await session.commit()
    analyzer = FfmpegMediaStructureAnalyzer(LocalFilesystemMediaAssetSource(media_root))
    for index, item in enumerate(content_items):
        asset_sha256, asset_byte_size = fixture_metadata(media_root, index)
        asset = await RegisterContentMediaAsset(SqlAlchemyContentMediaAssetUnitOfWork()).execute(
            RegisterContentMediaAssetInput(
                DEMO_CREATOR_ID,
                item.id,
                fixture_storage_key(index),
                "video",
                "video/mp4",
                asset_byte_size,
                asset_sha256,
            )
        )
        if index != 7:
            transcript_text = (
                f"Demo transcript {index + 1}.\n" * (1 + index % 4)
                + "Share a concrete planning step and invite creator reflection."
            )
            await RegisterContentTranscript(SqlAlchemyContentTranscriptUnitOfWork()).execute(
                RegisterContentTranscriptInput(
                    DEMO_CREATOR_ID, item.id, asset.id, "en", transcript_text, _sha(transcript_text)
                )
            )
        if index != 8:
            for observation_index, kind in enumerate(
                ("on_screen_text", "scene_change")[: 1 + index % 2]
            ):
                await RegisterContentVisualObservation(
                    SqlAlchemyContentVisualObservationUnitOfWork()
                ).execute(
                    RegisterContentVisualObservationInput(
                        DEMO_CREATOR_ID,
                        item.id,
                        asset.id,
                        1000 + observation_index * 1200,
                        kind,
                        "A synthetic visual cue is visible.",
                        _sha(f"visual-{index}-{kind}"),
                    )
                )
        await BuildContentFeatureBaseline(
            SqlAlchemyContentFeatureBaselineUnitOfWork(), analyzer
        ).execute(DEMO_CREATOR_ID, item.id)
    profile = await BuildCreatorProfileBaseline(
        CreatorPerformanceEvidence(SqlAlchemyContentPerformanceEvidenceRepository()),
        SqlAlchemyCreatorProfileBaselineUnitOfWork(),
    ).execute(DEMO_CREATOR_ID)
    proposal = await CreateCreatorStrategyProposal(
        SqlAlchemyCreatorStrategyProposalUnitOfWork()
    ).execute(
        DEMO_CREATOR_ID,
        CreateCreatorStrategyProposalInput(
            profile.id,
            "Short instructional reels have sufficient evidence for a focused planning experiment.",
            "Test a consistent opening planning prompt across the next short-form series.",
        ),
    )
    return DemoSeedResult(DEMO_CREATOR_ID, profile.id, proposal.id)


async def reset_demo() -> None:
    if get_settings().environment != "development":
        raise RuntimeError("Demo seed is available only when APP_ENVIRONMENT=development")
    async with SessionLocal() as session:
        await session.execute(delete(Creator).where(Creator.id == DEMO_CREATOR_ID))
        await session.execute(
            delete(ProviderPayload).where(
                ProviderPayload.external_id.in_(f"demo-metrics-{index}" for index in range(1, 10)),
                ProviderPayload.payload.contains({"demo": True}),
            )
        )
        await session.commit()


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _print(result: DemoSeedResult) -> None:
    print("Demo seed ready")
    print()
    print(f"creator_id: {result.creator_id}")
    print(f"creator_profile_baseline_id: {result.creator_profile_baseline_id}")
    print(f"strategy_proposal_id: {result.strategy_proposal_id}")
    print()
    print("Swagger:")
    print(f"X-Development-Creator-Id: {result.creator_id}")
    print()
    print("Generate draft:")
    print(f"POST /api/v1/creator/strategy-proposals/{result.strategy_proposal_id}/drafts")


async def _main() -> None:
    try:
        if "--reset" in sys.argv[1:]:
            await reset_demo()
        _print(await seed_demo())
    finally:
        await close_database()


if __name__ == "__main__":
    asyncio.run(_main())
