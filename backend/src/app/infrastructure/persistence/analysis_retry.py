"""One current-content recovery transaction using the existing media outbox."""

import logging
from collections.abc import Mapping
from hashlib import sha256
from typing import Any, cast
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.analysis_retry import (
    AnalysisRetryResult,
    RetryFacts,
    RetryOutcome,
    retry_eligibility,
)
from app.content.models import ContentItem, ContentMediaAsset, ContentMediaKind
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.social.models import SocialAccount

logger = logging.getLogger(__name__)


def source_token(asset_id: UUID, revision: int, source_hash: str | None) -> str:
    return sha256(f"{asset_id}:{revision}:{source_hash or ''}".encode()).hexdigest()


def eligibility(row: Mapping[Any, Any]) -> RetryOutcome:
    # SQL row mappings are the sole persisted-fact projection for both GET and POST.
    return retry_eligibility(
        RetryFacts(
            complete=row["completed_at"] is not None,
            active=bool(row["active"]),
            supported=row["asset_id"] is not None and row["kind"] == "short_video",
            permanent=bool(row["permanent"]),
            recoverable=bool(row["recoverable"]),
        )
    )


class SqlAlchemyAnalysisRetry:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = sessions

    async def retry_current(
        self,
        creator_id: UUID,
        account_id: UUID,
        content_id: UUID,
        expected_source: str,
    ) -> AnalysisRetryResult:
        async with self._sessions.begin() as session:
            result = await self.in_session(
                session, creator_id, account_id, content_id, expected_source
            )
        return result

    async def in_session(
        self,
        session: AsyncSession,
        creator_id: UUID,
        account_id: UUID,
        content_id: UUID,
        expected_source: str,
    ) -> AnalysisRetryResult:
        from app.infrastructure.persistence.creator_workspace import content_status_query
        from app.infrastructure.persistence.social_content import provider_media_slot_advisory_keys
        from app.workflows.media_outbox import (
            MEDIA_ACQUISITION_REQUESTED,
            MEDIA_EVENT_TYPES,
            video_analysis_requests,
        )

        logger.info("analysis_retry_requested", extra={"content_id": str(content_id)})
        owned = await session.scalar(
            select(ContentItem.id)
            .join(SocialAccount)
            .where(
                ContentItem.id == content_id,
                ContentItem.social_account_id == account_id,
                SocialAccount.creator_id == creator_id,
            )
        )
        if owned is None:
            return AnalysisRetryResult(outcome=RetryOutcome.NOT_FOUND)
        one, two = provider_media_slot_advisory_keys(content_id, ContentMediaKind.VIDEO)
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:one, :two)"), {"one": one, "two": two}
        )
        # Registration locks ContentItem; provider refresh uses the advisory slot.
        await session.scalar(
            select(ContentItem).where(ContentItem.id == content_id).with_for_update()
        )
        asset = await session.scalar(
            select(ContentMediaAsset)
            .where(
                ContentMediaAsset.content_item_id == content_id,
                ContentMediaAsset.media_kind == ContentMediaKind.VIDEO,
            )
            .order_by(ContentMediaAsset.created_at.desc(), ContentMediaAsset.id.desc())
            .limit(1)
            .with_for_update()
        )
        if (
            asset is None
            or source_token(asset.id, asset.source_revision, asset.sha256) != expected_source
        ):
            logger.info("analysis_retry_stale", extra={"content_id": str(content_id)})
            return AnalysisRetryResult(outcome=RetryOutcome.STALE)
        row = (
            (
                await session.execute(
                    content_status_query(single=True),
                    {"account": account_id, "content": content_id},
                )
            )
            .mappings()
            .one()
        )
        outcome = eligibility(row)
        if outcome != RetryOutcome.STARTED:
            logger.info(
                "analysis_retry_not_needed"
                if outcome
                in {
                    RetryOutcome.ALREADY_COMPLETE,
                    RetryOutcome.ALREADY_IN_PROGRESS,
                }
                else "analysis_retry_rejected",
                extra={"content_id": str(content_id), "outcome": outcome},
            )
            return AnalysisRetryResult(outcome=outcome)
        # Only failed stages without a canonical artifact qualify. Producer payloads
        # use the same current producers as acquisition, never browser input.
        stages = cast(list[str], row["retry_stages"])
        for stage in stages:
            event_type = f"media.{
                dict(
                    acquisition='acquisition',
                    video='video_measurement',
                    audio='audio_measurement',
                    transcript='transcription',
                    ocr='ocr',
                )[stage]
            }.requested"
            assert event_type in MEDIA_EVENT_TYPES
            requests = {
                event: (key, identity) for event, key, identity in video_analysis_requests(asset.id)
            }
            requests[MEDIA_ACQUISITION_REQUESTED] = (
                f"media-acquisition:{asset.id}:r{asset.source_revision}",
                {},
            )
            base, identity = requests[event_type]
            generation = int(row["generation"]) + 1
            payload = {
                "asset_id": str(asset.id),
                **identity,
                "source_revision": asset.source_revision,
                "generation": generation,
            }
            if asset.sha256 is not None:
                payload["source_sha256"] = asset.sha256
            session.add(
                OutboxEvent(
                    event_type=event_type,
                    aggregate_id=asset.id,
                    payload=payload,
                    deduplication_key=f"{base}:retry{generation}",
                )
            )
        await session.flush()
        logger.info("analysis_retry_started", extra={"content_id": str(content_id)})
        return AnalysisRetryResult(outcome=RetryOutcome.STARTED)
