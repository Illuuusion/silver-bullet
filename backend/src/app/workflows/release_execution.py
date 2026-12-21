"""Явный локальный профиль исполнения: reviewed intents, без legacy очередей и sync."""

import argparse
import asyncio
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import and_, false, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import (
    ActivityInboundInterceptor,
    ExecuteActivityInput,
    Interceptor,
    Worker,
)

from app.content.models import ContentItem, ContentMediaAsset
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.social.models import SocialAccount
from app.workflows.analysis_status import AnalysisStatusInput
from app.workflows.media_outbox import video_analysis_requests
from app.workflows.outbox import (
    ContentPageSyncOutboxDispatcher,
    MediaLauncher,
    _workflow_input,  # pyright: ignore[reportPrivateUsage]
    run_dispatcher,
)

QUEUE = "silver-bullet-reviewed-media-v1"
EventType = Literal[
    "media.video_measurement.requested",
    "media.audio_measurement.requested",
    "media.transcription.requested",
    "media.ocr.requested",
]
STAGES = {
    "video": "media.video_measurement.requested",
    "audio": "media.audio_measurement.requested",
    "transcript": "media.transcription.requested",
    "ocr": "media.ocr.requested",
}
ACTIVITIES = {
    "measure_stored_video_technical": STAGES["video"],
    "measure_stored_audio_technical": STAGES["audio"],
    "transcribe_stored_content": STAGES["transcript"],
    "observe_stored_video_text": STAGES["ocr"],
}


class MediaGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: UUID
    event_type: EventType
    owner_id: UUID
    account_id: UUID
    asset_id: UUID
    generation: int = Field(strict=True, ge=1)
    source_revision: int = Field(strict=True, ge=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    def identity(self) -> tuple[str, dict[str, object]]:
        base, producer = {
            event: (key, identity)
            for event, key, identity in video_analysis_requests(self.asset_id)
        }[self.event_type]
        return f"{base}:retry{self.generation}", {
            "asset_id": str(self.asset_id),
            **producer,
            "generation": self.generation,
            "source_revision": self.source_revision,
            "source_sha256": self.source_sha256,
        }

    def predicate(self) -> ColumnElement[bool]:
        key, payload = self.identity()
        newer = aliased(ContentMediaAsset)
        later_intent = aliased(OutboxEvent)
        current = (
            select(ContentMediaAsset.id)
            .join(ContentItem, ContentItem.id == ContentMediaAsset.content_item_id)
            .join(SocialAccount, SocialAccount.id == ContentItem.social_account_id)
            .join(Creator, Creator.id == SocialAccount.creator_id)
            .where(
                ContentMediaAsset.id == self.asset_id,
                ContentMediaAsset.acquisition_state == "stored",
                ContentMediaAsset.media_kind == "video",
                ContentMediaAsset.source_revision == self.source_revision,
                ContentMediaAsset.sha256 == self.source_sha256,
                SocialAccount.id == self.account_id,
                Creator.owner_user_id == self.owner_id,
                ~select(newer.id)
                .where(
                    newer.content_item_id == ContentItem.id,
                    newer.media_kind == "video",
                    tuple_(newer.created_at, newer.id)
                    > tuple_(ContentMediaAsset.created_at, ContentMediaAsset.id),
                )
                .correlate(ContentItem, ContentMediaAsset)
                .exists(),
                ~select(AnalysisExecution.execution_key)
                .where(
                    AnalysisExecution.asset_id == self.asset_id,
                    AnalysisExecution.generation > self.generation,
                )
                .exists(),
                ~select(later_intent.id)
                .where(
                    later_intent.aggregate_id == self.asset_id,
                    func.jsonb_typeof(later_intent.payload["generation"]) == "number",
                    later_intent.payload["generation"] > func.to_jsonb(self.generation),
                )
                .exists(),
            )
            .exists()
        )
        return and_(
            OutboxEvent.id == self.event_id,
            OutboxEvent.event_type == self.event_type,
            OutboxEvent.aggregate_id == self.asset_id,
            OutboxEvent.deduplication_key == key,
            OutboxEvent.payload == payload,
            current,
        )


class MediaExecutionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    not_before: AwareDatetime
    expires_at: AwareDatetime
    grants: tuple[MediaGrant, ...] = Field(max_length=100)

    def predicate(self, now: datetime) -> ColumnElement[bool]:
        if not self.not_before <= now < self.expires_at or not self.grants:
            return false()
        return and_(
            OutboxEvent.created_at >= self.not_before,
            or_(*(grant.predicate() for grant in self.grants)),
        )


def load_policy(path: Path) -> MediaExecutionPolicy:
    # Не следовать symlink и не принимать изменяемый другими пользователями файл.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        import stat

        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o777 != 0o600
            or info.st_size > 128 * 1024
        ):
            raise ValueError("Нужен приватный regular policy-файл 0600")
        document = os.read(fd, 128 * 1024 + 1)
        if len(document) > 128 * 1024:
            raise ValueError("Превышен размер policy")
        return MediaExecutionPolicy.model_validate_json(document)
    finally:
        os.close(fd)


class ReleaseActivityFence(Interceptor):
    def __init__(
        self, path: Path, sessions: async_sessionmaker[AsyncSession] = SessionLocal
    ) -> None:
        self.path, self.sessions = path, sessions

    async def authorize(self, name: str, data: object) -> None:
        # Ошибки чтения policy/БД не превращаются в разрешение. Каждый retry
        # повторяет проверку; данные и диагностика исключений не журналируются.
        policy = load_policy(self.path)
        event_type = ACTIVITIES.get(name)
        if name == "record_analysis_execution" and isinstance(data, AnalysisStatusInput):
            event_type = STAGES.get(data.stage)
        async with self.sessions() as session:
            now = await session.scalar(select(func.clock_timestamp()))
            assert now is not None
            events = await session.scalars(select(OutboxEvent).where(policy.predicate(now)))
            for event in events:
                if event.event_type != event_type:
                    continue
                expected = _workflow_input(event.event_type, event.payload)
                if name == "record_analysis_execution" and isinstance(data, AnalysisStatusInput):
                    if (
                        data.asset_id == event.aggregate_id
                        and data.generation == event.payload["generation"]
                        and data.source_revision == event.payload["source_revision"]
                        and data.source_sha256 == event.payload["source_sha256"]
                    ):
                        return
                elif type(data) is type(expected) and data == expected:
                    return
        raise ApplicationError(
            "Исполнение не разрешено release policy",
            type="ReleaseExecutionDenied",
            non_retryable=True,
        )

    def intercept_activity(self, next: ActivityInboundInterceptor) -> ActivityInboundInterceptor:
        fence = self

        class Inbound(ActivityInboundInterceptor):
            async def execute_activity(self, input: ExecuteActivityInput) -> Any:
                if len(input.args) != 1:
                    raise ApplicationError("Недопустимый Activity input", non_retryable=True)
                await fence.authorize(activity.info().activity_type, input.args[0])
                return await super().execute_activity(input)

        return Inbound(next)


async def run(path: Path, role: str) -> None:
    # Проверить policy до соединения с Temporal. Общие owner queues не слушаются.
    policy = load_policy(path)
    if not policy.grants:
        raise ValueError("Пустая policy не разрешает запуск")
    from app.infrastructure.temporal import (
        TemporalAudioMeasurementLauncher,
        TemporalContentPageSyncLauncher,
        TemporalContentTranscriptionLauncher,
        TemporalMediaMeasurementLauncher,
        TemporalVisualOcrLauncher,
        get_temporal_client,
    )
    from app.workflows.analysis_status_activities import AnalysisStatusActivities
    from app.workflows.audio_measurement import AudioMeasurementWorkflow
    from app.workflows.audio_measurement_activities import MeasureStoredAudioActivities
    from app.workflows.content_transcription import ContentTranscriptionWorkflow
    from app.workflows.content_transcription_activities import ContentTranscriptionActivities
    from app.workflows.media_measurement import MediaMeasurementWorkflow
    from app.workflows.media_measurement_activities import MeasureStoredVideoTechnicalActivities
    from app.workflows.visual_ocr import VisualOcrWorkflow
    from app.workflows.visual_ocr_activities import VisualOcrActivities

    client = await get_temporal_client()
    if role == "dispatcher":
        launchers: dict[str, MediaLauncher] = {
            STAGES["video"]: TemporalMediaMeasurementLauncher(client, task_queue=QUEUE),
            STAGES["audio"]: TemporalAudioMeasurementLauncher(client, task_queue=QUEUE),
            STAGES["transcript"]: TemporalContentTranscriptionLauncher(client, task_queue=QUEUE),
            STAGES["ocr"]: TemporalVisualOcrLauncher(client, task_queue=QUEUE),
        }
        await run_dispatcher(
            ContentPageSyncOutboxDispatcher(
                TemporalContentPageSyncLauncher(client),
                media_launchers=launchers,
                eligibility=lambda now: load_policy(path).predicate(now),
            )
        )
    else:
        workflows: list[type] = []
        activities: list[Any] = [AnalysisStatusActivities().record_analysis_execution]
        types = {grant.event_type for grant in policy.grants}
        if STAGES["video"] in types:
            workflows.append(MediaMeasurementWorkflow)
            activities.append(
                MeasureStoredVideoTechnicalActivities().measure_stored_video_technical
            )
        if STAGES["audio"] in types:
            workflows.append(AudioMeasurementWorkflow)
            activities.append(MeasureStoredAudioActivities().measure_stored_audio_technical)
        if STAGES["transcript"] in types:
            workflows.append(ContentTranscriptionWorkflow)
            activities.append(ContentTranscriptionActivities().transcribe_stored_content)
        if STAGES["ocr"] in types:
            workflows.append(VisualOcrWorkflow)
            activities.append(VisualOcrActivities().observe_stored_video_text)
        await Worker(
            client,
            task_queue=QUEUE,
            workflows=workflows,
            activities=activities,
            interceptors=[ReleaseActivityFence(path)],
            max_concurrent_activities=1,
        ).run()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--role", choices=("dispatcher", "worker"), required=True)
    args = parser.parse_args()
    asyncio.run(run(args.policy, args.role))


if __name__ == "__main__":
    main()
