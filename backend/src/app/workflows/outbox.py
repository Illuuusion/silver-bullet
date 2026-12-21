"""Minimal PostgreSQL transactional outbox for bounded content-page workflow dispatch."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.content.representation_assembly import (
    InvalidRepresentationAssemblyError,
    RepresentationAssemblyInput,
)
from app.decision.refresh import (
    DECISION_REFRESH_REQUESTED,
    DecisionRefreshInput,
    InvalidDecisionRefresh,
    RefreshResult,
)
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.representation_assembly import REPRESENTATION_ASSEMBLY_REQUESTED
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.workflows.audio_measurement import AudioMeasurementWorkflowInput
from app.workflows.content_metrics_sync import (
    SyncSocialAccountContentMetricsWorkflowInput,
    content_metrics_sync_workflow_id,
)
from app.workflows.content_page_sync import (
    SyncSocialAccountContentPageWorkflowInput,
    content_page_sync_workflow_id,
)
from app.workflows.content_transcription import ContentTranscriptionWorkflowInput
from app.workflows.creator_studio import StudioInput
from app.workflows.credential_refresh import REFRESH_REQUESTED, CredentialRefreshInput
from app.workflows.credential_upgrade import UPGRADE_REQUESTED, CredentialUpgradeInput
from app.workflows.incremental_content_sync import (
    IncrementalSocialAccountContentSyncWorkflowInput,
    incremental_content_sync_workflow_id,
)
from app.workflows.initial_content_sync import (
    InitialSocialAccountContentSyncWorkflowInput,
    initial_content_sync_workflow_id,
)
from app.workflows.media_acquisition import MediaAcquisitionWorkflowInput
from app.workflows.media_measurement import MediaMeasurementWorkflowInput
from app.workflows.media_outbox import (
    MEDIA_ACQUISITION_REQUESTED,
    MEDIA_AUDIO_MEASUREMENT_REQUESTED,
    MEDIA_EVENT_TYPES,
    MEDIA_OCR_REQUESTED,
    MEDIA_TRANSCRIPTION_REQUESTED,
    MEDIA_VIDEO_MEASUREMENT_REQUESTED,
)
from app.workflows.metric_horizon_collection import (
    METRIC_HORIZON_COLLECTION_REQUESTED,
    MetricHorizonCollectionWorkflowInput,
)
from app.workflows.recent_import import RecentImportInput
from app.workflows.visual_ocr import VisualOcrWorkflowInput

CONTENT_PAGE_SYNC_REQUESTED = "social.content_page_sync.requested"
INITIAL_CONTENT_SYNC_REQUESTED = "social.initial_content_sync.requested"
INCREMENTAL_CONTENT_SYNC_REQUESTED = "social.incremental_content_sync.requested"
CONTENT_METRICS_SYNC_REQUESTED = "social.content_metrics_sync.requested"
RECENT_IMPORT_REQUESTED = "social.recent_import.requested"
MAX_DISPATCH_RETRY_DELAY = timedelta(seconds=60)


class ContentPageSyncLauncher(Protocol):
    async def start(self, data: SyncSocialAccountContentPageWorkflowInput) -> str: ...


class InitialContentSyncLauncher(Protocol):
    async def start(self, data: InitialSocialAccountContentSyncWorkflowInput) -> str: ...


class IncrementalContentSyncLauncher(Protocol):
    async def start(self, data: IncrementalSocialAccountContentSyncWorkflowInput) -> str: ...


class ContentMetricsSyncLauncher(Protocol):
    async def start(self, data: SyncSocialAccountContentMetricsWorkflowInput) -> str: ...


class MediaLauncher(Protocol):
    async def start(self, data: Any) -> object: ...


@dataclass(frozen=True, kw_only=True)
class OutboxEventRecord:
    id: UUID
    claim_token: UUID
    event_type: str
    workflow_input: (
        SyncSocialAccountContentPageWorkflowInput
        | InitialSocialAccountContentSyncWorkflowInput
        | IncrementalSocialAccountContentSyncWorkflowInput
        | SyncSocialAccountContentMetricsWorkflowInput
        | MediaAcquisitionWorkflowInput
        | MediaMeasurementWorkflowInput
        | ContentTranscriptionWorkflowInput
        | AudioMeasurementWorkflowInput
        | VisualOcrWorkflowInput
        | RecentImportInput
        | RepresentationAssemblyInput
        | DecisionRefreshInput
        | CredentialUpgradeInput
        | CredentialRefreshInput
        | MetricHorizonCollectionWorkflowInput
        | StudioInput
    )


class ContentPageSyncOutboxWriter:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def write(self, data: SyncSocialAccountContentPageWorkflowInput) -> UUID:
        async with self._session_factory() as session:
            try:
                event = await self.write_in_session(session, data)
                await session.commit()
            except IntegrityError:
                await session.rollback()
                existing = await session.scalar(
                    select(OutboxEvent.id).where(
                        OutboxEvent.event_type == CONTENT_PAGE_SYNC_REQUESTED,
                        OutboxEvent.deduplication_key == content_page_sync_workflow_id(data),
                        OutboxEvent.dispatched_at.is_(None),
                    )
                )
                if existing is None:
                    raise
                return existing
            return event.id

    async def write_in_session(
        self, session: AsyncSession, data: SyncSocialAccountContentPageWorkflowInput
    ) -> OutboxEvent:
        """Stage the event for the caller-owned transaction; do not commit here."""

        event = OutboxEvent(
            event_type=CONTENT_PAGE_SYNC_REQUESTED,
            aggregate_id=data.social_account_id,
            payload={
                "creator_id": str(data.creator_id),
                "social_account_id": str(data.social_account_id),
                "cursor": data.cursor,
                "page_size": data.page_size,
            },
            deduplication_key=content_page_sync_workflow_id(data),
        )
        session.add(event)
        await session.flush()
        return event

    async def write_or_get_in_session(
        self, session: AsyncSession, data: SyncSocialAccountContentPageWorkflowInput
    ) -> UUID:
        """Stage one request in a caller-owned transaction, coalescing an existing page."""

        try:
            async with session.begin_nested():
                return (await self.write_in_session(session, data)).id
        except IntegrityError:
            existing = await session.scalar(
                select(OutboxEvent.id).where(
                    OutboxEvent.event_type == CONTENT_PAGE_SYNC_REQUESTED,
                    OutboxEvent.deduplication_key == content_page_sync_workflow_id(data),
                    OutboxEvent.dispatched_at.is_(None),
                )
            )
            if existing is None:
                raise
            return existing


class InitialContentSyncOutboxWriter:
    """Write a bounded initial-account-sync intent in a caller-owned transaction."""

    async def write_or_get_in_session(
        self, session: AsyncSession, data: InitialSocialAccountContentSyncWorkflowInput
    ) -> UUID:
        try:
            async with session.begin_nested():
                event = OutboxEvent(
                    event_type=INITIAL_CONTENT_SYNC_REQUESTED,
                    aggregate_id=data.social_account_id,
                    payload={
                        "creator_id": str(data.creator_id),
                        "social_account_id": str(data.social_account_id),
                        "page_size": data.page_size,
                        "max_pages": data.max_pages,
                    },
                    deduplication_key=initial_content_sync_workflow_id(data),
                )
                session.add(event)
                await session.flush()
                return event.id
        except IntegrityError:
            existing = await session.scalar(
                select(OutboxEvent.id).where(
                    OutboxEvent.event_type == INITIAL_CONTENT_SYNC_REQUESTED,
                    OutboxEvent.deduplication_key == initial_content_sync_workflow_id(data),
                    OutboxEvent.dispatched_at.is_(None),
                )
            )
            if existing is None:
                raise
            return existing


class IncrementalContentSyncOutboxWriter:
    async def write_or_get_in_session(
        self, session: AsyncSession, data: IncrementalSocialAccountContentSyncWorkflowInput
    ) -> UUID:
        try:
            async with session.begin_nested():
                event = OutboxEvent(
                    event_type=INCREMENTAL_CONTENT_SYNC_REQUESTED,
                    aggregate_id=data.social_account_id,
                    payload={
                        "creator_id": str(data.creator_id),
                        "social_account_id": str(data.social_account_id),
                        "page_size": data.page_size,
                        "max_pages": data.max_pages,
                    },
                    deduplication_key=incremental_content_sync_workflow_id(data),
                )
                session.add(event)
                await session.flush()
                return event.id
        except IntegrityError:
            existing = await session.scalar(
                select(OutboxEvent.id).where(
                    OutboxEvent.event_type == INCREMENTAL_CONTENT_SYNC_REQUESTED,
                    OutboxEvent.deduplication_key == incremental_content_sync_workflow_id(data),
                    OutboxEvent.dispatched_at.is_(None),
                )
            )
            if existing is None:
                raise
            return existing


class ContentMetricsSyncOutboxWriter:
    async def write_or_get_in_session(
        self, session: AsyncSession, data: SyncSocialAccountContentMetricsWorkflowInput
    ) -> UUID:
        try:
            async with session.begin_nested():
                event = OutboxEvent(
                    event_type=CONTENT_METRICS_SYNC_REQUESTED,
                    aggregate_id=data.social_account_id,
                    payload={
                        "creator_id": str(data.creator_id),
                        "social_account_id": str(data.social_account_id),
                        "max_items": data.max_items,
                    },
                    deduplication_key=content_metrics_sync_workflow_id(data),
                )
                session.add(event)
                await session.flush()
                return event.id
        except IntegrityError:
            existing = await session.scalar(
                select(OutboxEvent.id).where(
                    OutboxEvent.event_type == CONTENT_METRICS_SYNC_REQUESTED,
                    OutboxEvent.deduplication_key == content_metrics_sync_workflow_id(data),
                    OutboxEvent.dispatched_at.is_(None),
                )
            )
            if existing is None:
                raise
            return existing


class ContentPageSyncOutboxDispatcher:
    """Claims one event at a time with a PostgreSQL lease before calling Temporal."""

    def __init__(
        self,
        launcher: ContentPageSyncLauncher,
        initial_sync_launcher: InitialContentSyncLauncher | None = None,
        incremental_sync_launcher: IncrementalContentSyncLauncher | None = None,
        metrics_sync_launcher: ContentMetricsSyncLauncher | None = None,
        media_launchers: dict[str, MediaLauncher] | None = None,
        aggregate_id: UUID | None = None,
        session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
        claim_ttl: timedelta = timedelta(minutes=2),
        recent_import_launcher: MediaLauncher | None = None,
        representation_assembly: MediaLauncher | None = None,
        decision_refresh: MediaLauncher | None = None,
        credential_upgrade_launcher: MediaLauncher | None = None,
        credential_refresh_launcher: MediaLauncher | None = None,
        metric_horizon_launcher: MediaLauncher | None = None,
        studio_launcher: MediaLauncher | None = None,
        eligibility: Callable[[datetime], ColumnElement[bool]] | None = None,
    ) -> None:
        self._launcher = launcher
        self._initial_sync_launcher = initial_sync_launcher
        self._incremental_sync_launcher = incremental_sync_launcher
        self._metrics_sync_launcher = metrics_sync_launcher
        self._media_launchers = media_launchers or {}
        self._aggregate_id = aggregate_id
        self._session_factory = session_factory
        self._claim_ttl = claim_ttl
        self._recent_import_launcher = recent_import_launcher
        self._representation_assembly = representation_assembly
        self._decision_refresh = decision_refresh
        self._credential_upgrade_launcher = credential_upgrade_launcher
        self._credential_refresh_launcher = credential_refresh_launcher
        self._metric_horizon_launcher = metric_horizon_launcher
        self._studio_launcher = studio_launcher
        self._eligibility = eligibility

    async def dispatch_once(self) -> bool:
        claimed = await self._claim_next()
        if claimed is None:
            return False
        next_available_at = None
        try:
            if claimed.event_type == "studio.job.requested":
                assert self._studio_launcher is not None
                await self._studio_launcher.start(claimed.workflow_input)
            elif claimed.event_type == METRIC_HORIZON_COLLECTION_REQUESTED:
                assert self._metric_horizon_launcher is not None
                await self._metric_horizon_launcher.start(claimed.workflow_input)
            elif claimed.event_type == REFRESH_REQUESTED:
                assert self._credential_refresh_launcher is not None
                await self._credential_refresh_launcher.start(claimed.workflow_input)
            elif claimed.event_type == UPGRADE_REQUESTED:
                assert self._credential_upgrade_launcher is not None
                await self._credential_upgrade_launcher.start(claimed.workflow_input)
            elif claimed.event_type == DECISION_REFRESH_REQUESTED:
                assert self._decision_refresh is not None
                result = await self._decision_refresh.start(claimed.workflow_input)
                if isinstance(result, RefreshResult):
                    next_available_at = result.next_available_at
            elif claimed.event_type == REPRESENTATION_ASSEMBLY_REQUESTED:
                assert self._representation_assembly is not None
                await self._representation_assembly.start(claimed.workflow_input)
            elif claimed.event_type == RECENT_IMPORT_REQUESTED:
                assert self._recent_import_launcher is not None
                await self._recent_import_launcher.start(claimed.workflow_input)
            elif claimed.event_type == CONTENT_PAGE_SYNC_REQUESTED:
                assert isinstance(claimed.workflow_input, SyncSocialAccountContentPageWorkflowInput)
                await self._launcher.start(claimed.workflow_input)
            elif claimed.event_type == INITIAL_CONTENT_SYNC_REQUESTED:
                if self._initial_sync_launcher is None:
                    raise RuntimeError("Initial content sync launcher is not configured")
                assert isinstance(
                    claimed.workflow_input, InitialSocialAccountContentSyncWorkflowInput
                )
                await self._initial_sync_launcher.start(claimed.workflow_input)
            elif claimed.event_type == INCREMENTAL_CONTENT_SYNC_REQUESTED:
                if self._incremental_sync_launcher is None:
                    raise RuntimeError("Incremental content sync launcher is not configured")
                assert isinstance(
                    claimed.workflow_input, IncrementalSocialAccountContentSyncWorkflowInput
                )
                await self._incremental_sync_launcher.start(claimed.workflow_input)
            elif claimed.event_type == CONTENT_METRICS_SYNC_REQUESTED:
                if self._metrics_sync_launcher is None:
                    raise RuntimeError("Content metrics sync launcher is not configured")
                assert isinstance(
                    claimed.workflow_input, SyncSocialAccountContentMetricsWorkflowInput
                )
                await self._metrics_sync_launcher.start(claimed.workflow_input)
            elif claimed.event_type in MEDIA_EVENT_TYPES:
                await self._media_launchers[claimed.event_type].start(claimed.workflow_input)
            else:
                raise ValueError("Unsupported outbox event type")
        except InvalidRepresentationAssemblyError:
            await self._release(claimed, "invalid_prerequisites", permanent=True)
            return False
        except InvalidDecisionRefresh as error:
            if error.next_available_at is not None:
                await self._mark_dispatched(claimed, error.next_available_at)
            else:
                await self._release(claimed, "invalid_decision_context_or_output", permanent=True)
            return False
        except Exception as error:
            await self._release(claimed, type(error).__name__)
            return False
        await self._mark_dispatched(claimed, next_available_at)
        return True

    async def _claim_next(self) -> OutboxEventRecord | None:
        from app.infrastructure.read_only import require_execution

        require_execution()
        event_types = [CONTENT_PAGE_SYNC_REQUESTED]
        if self._studio_launcher is not None:
            event_types.append("studio.job.requested")
        if self._metric_horizon_launcher is not None:
            event_types.append(METRIC_HORIZON_COLLECTION_REQUESTED)
        if self._initial_sync_launcher is not None:
            event_types.append(INITIAL_CONTENT_SYNC_REQUESTED)
        if self._incremental_sync_launcher is not None:
            event_types.append(INCREMENTAL_CONTENT_SYNC_REQUESTED)
        if self._metrics_sync_launcher is not None:
            event_types.append(CONTENT_METRICS_SYNC_REQUESTED)
        if self._credential_upgrade_launcher is not None:
            event_types.append(UPGRADE_REQUESTED)
        if self._credential_refresh_launcher is not None:
            event_types.append(REFRESH_REQUESTED)
        event_types.extend(self._media_launchers)
        if self._representation_assembly is not None:
            event_types.append(REPRESENTATION_ASSEMBLY_REQUESTED)
        if self._decision_refresh is not None:
            event_types.append(DECISION_REFRESH_REQUESTED)
        if self._recent_import_launcher is not None:
            event_types.append(RECENT_IMPORT_REQUESTED)
        async with self._session_factory() as session:
            # Eligibility and leases share the database clock with persisted intents.
            now = cast(datetime, await session.scalar(select(func.clock_timestamp())))
            statement = (
                select(OutboxEvent)
                .where(
                    OutboxEvent.event_type.in_(event_types),
                    OutboxEvent.dispatched_at.is_(None),
                    OutboxEvent.available_at <= now,
                    or_(OutboxEvent.claimed_until.is_(None), OutboxEvent.claimed_until <= now),
                )
                .order_by(OutboxEvent.created_at, OutboxEvent.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if self._aggregate_id is not None:
                statement = statement.where(OutboxEvent.aggregate_id == self._aggregate_id)
            if self._eligibility is not None:
                # Apply the release fence before claiming or mutating any intent.
                statement = statement.where(self._eligibility(now))
            event = await session.scalar(statement)
            if event is None:
                return None
            claim_token = uuid4()
            event.claim_token = claim_token
            event.claimed_until = now + self._claim_ttl
            event.attempt_count += 1
            event.last_error = None
            try:
                workflow_input = _workflow_input(event.event_type, event.payload)
            except (TypeError, ValueError):
                if event.event_type not in (
                    *MEDIA_EVENT_TYPES,
                    REPRESENTATION_ASSEMBLY_REQUESTED,
                    DECISION_REFRESH_REQUESTED,
                    UPGRADE_REQUESTED,
                    REFRESH_REQUESTED,
                    METRIC_HORIZON_COLLECTION_REQUESTED,
                    "studio.job.requested",
                ):
                    raise
                event.claim_token = None
                event.claimed_until = None
                event.last_error = "permanent:invalid_media_payload"
                event.available_at = datetime(9999, 1, 1, tzinfo=UTC)
                await session.commit()
                return None
            await session.commit()
            return OutboxEventRecord(
                id=event.id,
                claim_token=claim_token,
                event_type=event.event_type,
                workflow_input=workflow_input,
            )

    async def _mark_dispatched(
        self, claimed: OutboxEventRecord, next_available_at: datetime | None = None
    ) -> None:
        async with self._session_factory() as session:
            event = await session.get(OutboxEvent, claimed.id, with_for_update=True)
            if event is not None and event.claim_token == claimed.claim_token:
                event.dispatched_at = (
                    None
                    if next_available_at
                    else cast(datetime, await session.scalar(select(func.clock_timestamp())))
                )
                if next_available_at is not None:
                    event.available_at = next_available_at
                    event.last_error = "scheduled:availability"
                event.claimed_until = None
                event.claim_token = None
                await session.commit()

    async def _release(
        self, claimed: OutboxEventRecord, error_name: str, *, permanent: bool = False
    ) -> None:
        async with self._session_factory() as session:
            event = await session.get(OutboxEvent, claimed.id, with_for_update=True)
            if event is not None and event.claim_token == claimed.claim_token:
                event.claimed_until = None
                event.claim_token = None
                event.available_at = (
                    datetime(9999, 1, 1, tzinfo=UTC)
                    if permanent
                    else cast(datetime, await session.scalar(select(func.clock_timestamp())))
                    + _dispatch_retry_delay(event.attempt_count)
                )
                event.last_error = (
                    f"permanent:{error_name}" if permanent else f"dispatch_failed:{error_name}"
                )
                await session.commit()


async def run_dispatcher(dispatcher: ContentPageSyncOutboxDispatcher) -> None:
    while True:
        dispatched = await dispatcher.dispatch_once()
        await asyncio.sleep(0.2 if dispatched else 1.0)


def _dispatch_retry_delay(attempt_count: int) -> timedelta:
    return min(timedelta(seconds=2 ** max(attempt_count - 1, 0)), MAX_DISPATCH_RETRY_DELAY)


def _workflow_input(
    event_type: str, payload: object
) -> (
    SyncSocialAccountContentPageWorkflowInput
    | InitialSocialAccountContentSyncWorkflowInput
    | IncrementalSocialAccountContentSyncWorkflowInput
    | SyncSocialAccountContentMetricsWorkflowInput
    | MediaAcquisitionWorkflowInput
    | MediaMeasurementWorkflowInput
    | ContentTranscriptionWorkflowInput
    | AudioMeasurementWorkflowInput
    | VisualOcrWorkflowInput
    | RecentImportInput
    | RepresentationAssemblyInput
    | DecisionRefreshInput
    | CredentialUpgradeInput
    | CredentialRefreshInput
    | MetricHorizonCollectionWorkflowInput
    | StudioInput
):
    if event_type == "studio.job.requested":
        if not isinstance(payload, dict):
            raise ValueError("Invalid Studio job payload")
        payload = cast(dict[str, object], payload)
        if set(payload) != {"job_id"} or not isinstance(payload["job_id"], str):
            raise ValueError("Invalid Studio job payload")
        return StudioInput(job_id=UUID(str(payload["job_id"])))
    if event_type == METRIC_HORIZON_COLLECTION_REQUESTED:
        if not isinstance(payload, dict):
            raise ValueError("Invalid horizon payload")
        payload = cast(dict[str, object], payload)
        if set(payload) != {"creator_id", "content_item_id"} or not all(
            isinstance(value, str) for value in payload.values()
        ):
            raise ValueError("Invalid horizon payload")
        return MetricHorizonCollectionWorkflowInput(
            creator_id=UUID(str(payload["creator_id"])),
            content_item_id=UUID(str(payload["content_item_id"])),
        )
    if event_type in {UPGRADE_REQUESTED, REFRESH_REQUESTED}:
        if not isinstance(payload, dict):
            raise ValueError("Invalid credential upgrade payload")
        payload = cast(dict[str, object], payload)
        if set(payload) != {"connection_id", "owner_id", "generation"}:
            raise ValueError("Invalid credential upgrade payload")
        connection, owner, generation = (
            payload["connection_id"],
            payload["owner_id"],
            payload["generation"],
        )
        if (
            not isinstance(connection, str)
            or not isinstance(owner, str)
            or type(generation) is not int
            or generation < 1
        ):
            raise ValueError("Invalid credential upgrade payload")
        input_type = (
            CredentialRefreshInput if event_type == REFRESH_REQUESTED else CredentialUpgradeInput
        )
        return input_type(
            connection_id=UUID(connection), owner_id=UUID(owner), generation=generation
        )
    if event_type == DECISION_REFRESH_REQUESTED:
        if not isinstance(payload, dict):
            raise ValueError("Invalid refresh payload")
        refresh_payload = cast(dict[str, object], payload)
        if set(refresh_payload) - {
            "account_id",
            "currentness",
            "validated_identity",
            "validated_input",
        }:
            raise ValueError("Invalid refresh payload")
        return DecisionRefreshInput.model_validate_json(
            json.dumps({"account_id": refresh_payload.get("account_id")})
        )
    if event_type == REPRESENTATION_ASSEMBLY_REQUESTED:
        return RepresentationAssemblyInput.model_validate_json(json.dumps(payload))
    if event_type == RECENT_IMPORT_REQUESTED:
        if not isinstance(payload, dict):
            raise ValueError("Invalid import payload")
        payload = cast(dict[str, object], payload)
        import_id = payload.get("import_id")
        if set(payload) != {"import_id"} or not isinstance(import_id, str):
            raise ValueError("Invalid import payload")
        return RecentImportInput(import_id=UUID(import_id))
    if event_type in MEDIA_EVENT_TYPES:
        if not isinstance(payload, dict):
            raise ValueError("Invalid media outbox payload")
        payload = cast(dict[str, object], payload)
        asset_id = payload.get("asset_id")
        if not isinstance(asset_id, str):
            raise ValueError("Invalid media outbox payload")
        asset_uuid = UUID(asset_id)
        generation = payload.get("generation", 0)
        if type(generation) is not int or generation < 0:
            raise ValueError("Invalid recovery generation")
        revision = payload.get("source_revision")
        source_hash = payload.get("source_sha256")
        if generation and (type(revision) is not int or revision < 1):
            raise ValueError("Invalid recovery source")
        if source_hash is not None and (not isinstance(source_hash, str) or len(source_hash) != 64):
            raise ValueError("Invalid recovery source hash")
        if generation and event_type != MEDIA_ACQUISITION_REQUESTED and source_hash is None:
            raise ValueError("Invalid recovery source hash")
        if event_type == MEDIA_ACQUISITION_REQUESTED:
            revision = payload.get("source_revision")
            if type(revision) is not int or revision < 1:
                raise ValueError("Invalid media acquisition outbox payload")
            return MediaAcquisitionWorkflowInput(
                asset_id=asset_uuid,
                source_revision=revision,
                generation=generation,
                source_sha256=source_hash if isinstance(source_hash, str) else None,
            )
        if event_type == MEDIA_VIDEO_MEASUREMENT_REQUESTED:
            return MediaMeasurementWorkflowInput(
                generation=generation,
                source_revision=revision if isinstance(revision, int) else None,
                source_sha256=source_hash if isinstance(source_hash, str) else None,
                content_media_asset_id=asset_uuid,
                measurement_version=_positive_version(payload, "measurement_version"),
            )
        if event_type == MEDIA_TRANSCRIPTION_REQUESTED:
            return ContentTranscriptionWorkflowInput(
                generation=generation,
                source_revision=revision if isinstance(revision, int) else None,
                source_sha256=source_hash if isinstance(source_hash, str) else None,
                asset_id=asset_uuid,
                stt_version=_positive_version(payload, "stt_version"),
                model_id=_identity_string(payload, "model_id"),
                config_version=_identity_string(payload, "config_version"),
            )
        if event_type == MEDIA_AUDIO_MEASUREMENT_REQUESTED:
            return AudioMeasurementWorkflowInput(
                generation=generation,
                source_revision=revision if isinstance(revision, int) else None,
                source_sha256=source_hash if isinstance(source_hash, str) else None,
                content_media_asset_id=asset_uuid,
                measurement_version=_positive_version(payload, "measurement_version"),
            )
        if event_type == MEDIA_OCR_REQUESTED:
            return VisualOcrWorkflowInput(
                generation=generation,
                source_revision=revision if isinstance(revision, int) else None,
                source_sha256=source_hash if isinstance(source_hash, str) else None,
                asset_id=asset_uuid,
                frame_sampling_version=_positive_version(payload, "frame_sampling_version"),
                ocr_version=_positive_version(payload, "ocr_version"),
                ocr_runtime_id=_identity_string(payload, "ocr_runtime_id"),
                ocr_config_version=_identity_string(payload, "ocr_config_version"),
            )
        raise ValueError("Unsupported media outbox event")
    payload = cast(dict[str, object], payload)
    creator_id = payload.get("creator_id")
    social_account_id = payload.get("social_account_id")
    if not isinstance(creator_id, str) or not isinstance(social_account_id, str):
        raise ValueError("Invalid social content sync outbox payload")
    page_size = payload.get("page_size")
    if event_type == CONTENT_PAGE_SYNC_REQUESTED:
        cursor = payload.get("cursor")
        return SyncSocialAccountContentPageWorkflowInput(
            creator_id=UUID(creator_id),
            social_account_id=UUID(social_account_id),
            cursor=cursor if isinstance(cursor, str) else None,
            page_size=page_size if isinstance(page_size, int) else None,
        )
    if event_type == INITIAL_CONTENT_SYNC_REQUESTED:
        max_pages = payload.get("max_pages")
        if not isinstance(max_pages, int):
            raise ValueError("Invalid initial content sync outbox payload")
        return InitialSocialAccountContentSyncWorkflowInput(
            creator_id=UUID(creator_id),
            social_account_id=UUID(social_account_id),
            page_size=page_size if isinstance(page_size, int) else None,
            max_pages=max_pages,
        )
    if event_type == INCREMENTAL_CONTENT_SYNC_REQUESTED:
        max_pages = payload.get("max_pages")
        if not isinstance(max_pages, int):
            raise ValueError("Invalid incremental content sync outbox payload")
        return IncrementalSocialAccountContentSyncWorkflowInput(
            creator_id=UUID(creator_id),
            social_account_id=UUID(social_account_id),
            page_size=page_size if isinstance(page_size, int) else None,
            max_pages=max_pages,
        )
    if event_type == CONTENT_METRICS_SYNC_REQUESTED:
        max_items = payload.get("max_items")
        if not isinstance(max_items, int):
            raise ValueError("Invalid content metrics sync outbox payload")
        return SyncSocialAccountContentMetricsWorkflowInput(
            creator_id=UUID(creator_id),
            social_account_id=UUID(social_account_id),
            max_items=max_items,
        )
    raise ValueError("Unsupported social content sync outbox event")


def _positive_version(payload: dict[str, object], key: str) -> int:
    value = payload.get(key)
    if type(value) is not int or value < 1:
        raise ValueError("Invalid media workflow identity")
    return value


def _identity_string(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError("Invalid media workflow identity")
    return value
