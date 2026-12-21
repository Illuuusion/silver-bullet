"""Flush-only writes and explicit-identity reads for Level-1 media analyses."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.media_analysis_artifacts import (
    AudioAnalysisInput,
    AudioAnalysisRecord,
    MediaAnalysisIdentityConflictError,
    MediaAnalysisSourceChangedError,
    VideoAnalysisInput,
    VideoAnalysisRecord,
    VisualOcrAnalysisInput,
    VisualOcrAnalysisRecord,
    VisualOcrFrameRecord,
    decimal_value,
    ocr_frames,
)
from app.content.models import (
    ContentAudioAnalysis,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentVideoAnalysis,
    ContentVideoCut,
    ContentVisualOcrAnalysis,
    ContentVisualOcrFrame,
)
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.media_source_fence import lock_current_media
from app.infrastructure.persistence.representation_assembly import ensure_representation_assembly


class SqlAlchemyMediaAnalysisRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _lock_source(
        self,
        asset_id: UUID,
        source_sha256: str,
        content_item_id: UUID | None = None,
        *,
        source_revision: int | None = None,
    ) -> None:
        if source_revision is not None:
            await lock_current_media(
                self._session, asset_id, revision=source_revision, sha256=source_sha256
            )
        asset = await self._session.scalar(
            select(ContentMediaAsset).where(ContentMediaAsset.id == asset_id).with_for_update()
        )
        if (
            asset is None
            or asset.acquisition_state != ContentMediaAcquisitionState.STORED
            or asset.media_kind != ContentMediaKind.VIDEO
            or asset.sha256 != source_sha256
            or (content_item_id is not None and asset.content_item_id != content_item_id)
        ):
            raise MediaAnalysisSourceChangedError("stored video source identity changed")

    async def persist_video(self, data: VideoAnalysisInput) -> VideoAnalysisRecord:
        technical, cuts = data.technical, data.cuts
        await self._lock_source(
            technical.asset_id, data.source_sha256, source_revision=data.source_revision
        )
        existing = await self._session.scalar(
            _video_identity(
                technical.asset_id,
                data.source_sha256,
                technical.schema_version,
                data.measurement_version,
                data.config_version,
            )
        )
        if existing is not None:
            record = await self.video_record(existing)
            if record != _expected_video(record, data):
                raise MediaAnalysisIdentityConflictError("video identity has conflicting output")
            await ensure_representation_assembly(self._session, technical.asset_id)
            return record
        model = ContentVideoAnalysis(
            media_asset_id=technical.asset_id,
            source_sha256=data.source_sha256,
            schema_version=technical.schema_version,
            measurement_version=data.measurement_version,
            config_version=data.config_version,
            status="observed" if technical.has_video_stream else "no_video",
            duration_seconds=decimal_value(technical.duration_seconds),
            width=technical.width,
            height=technical.height,
            frame_rate=technical.frame_rate,
            has_video_stream=technical.has_video_stream,
            has_audio_stream=technical.has_audio_stream,
            cut_count=cuts.cut_count,
            cuts_per_minute=decimal_value(cuts.cuts_per_minute),
        )
        self._session.add(model)
        await self._session.flush()
        self._session.add_all(
            ContentVideoCut(
                video_analysis_id=model.id,
                ordinal=ordinal,
                timestamp_seconds=decimal_value(timestamp),
            )
            for ordinal, timestamp in enumerate(cuts.cut_timestamps_seconds)
        )
        await self._session.flush()
        await ensure_representation_assembly(self._session, technical.asset_id)
        return _expected_video(_video_record(model), data)

    async def video_record(self, model: ContentVideoAnalysis) -> VideoAnalysisRecord:
        rows = await self._session.scalars(
            select(ContentVideoCut)
            .where(ContentVideoCut.video_analysis_id == model.id)
            .order_by(ContentVideoCut.ordinal)
        )
        return _video_record(model, tuple(row.timestamp_seconds for row in rows))

    async def persist_audio(self, data: AudioAnalysisInput) -> AudioAnalysisRecord:
        measured = data.measured
        await self._lock_source(
            measured.asset_id, data.source_sha256, source_revision=data.source_revision
        )
        existing = await self._session.scalar(
            _audio_identity(
                measured.asset_id,
                data.source_sha256,
                measured.schema_version,
                data.measurement_version,
                data.config_version,
            )
        )
        if existing is not None:
            record = _audio_record(existing)
            if record != _expected_audio(record, data):
                raise MediaAnalysisIdentityConflictError("audio identity has conflicting output")
            await ensure_representation_assembly(self._session, measured.asset_id)
            return record
        model = ContentAudioAnalysis(
            media_asset_id=measured.asset_id,
            source_sha256=data.source_sha256,
            schema_version=measured.schema_version,
            measurement_version=data.measurement_version,
            config_version=data.config_version,
            status="observed" if measured.audio_duration_seconds is not None else "no_audio",
            audio_duration_seconds=decimal_value(measured.audio_duration_seconds),
            rms_dbfs=decimal_value(measured.rms_dbfs),
            peak_dbfs=decimal_value(measured.peak_dbfs),
            silence_fraction=decimal_value(measured.silence_fraction),
            active_audio_fraction=decimal_value(measured.active_audio_fraction),
        )
        self._session.add(model)
        await self._session.flush()
        await ensure_representation_assembly(self._session, measured.asset_id)
        return _audio_record(model)

    async def persist_ocr(self, data: VisualOcrAnalysisInput) -> VisualOcrAnalysisRecord:
        result = data.result
        await self._lock_source(
            result.asset_id,
            data.source_sha256,
            result.content_item_id,
            source_revision=data.source_revision,
        )
        existing = await self._session.scalar(
            _ocr_identity(
                result.asset_id,
                data.source_sha256,
                result.schema_version,
                result.frame_sampling_version,
                result.ocr_version,
                result.ocr_runtime_id,
                result.ocr_config_version,
                result.language,
            )
        )
        if existing is not None:
            record = await self.ocr_record(existing)
            if record != _expected_ocr(record, data):
                raise MediaAnalysisIdentityConflictError("OCR identity has conflicting output")
            await ensure_representation_assembly(self._session, result.asset_id)
            return record
        model = ContentVisualOcrAnalysis(
            media_asset_id=result.asset_id,
            source_sha256=data.source_sha256,
            schema_version=result.schema_version,
            frame_sampling_version=result.frame_sampling_version,
            ocr_version=result.ocr_version,
            ocr_runtime_id=result.ocr_runtime_id,
            ocr_config_version=result.ocr_config_version,
            language=result.language,
            status=result.status,
        )
        self._session.add(model)
        await self._session.flush()
        self._session.add_all(
            ContentVisualOcrFrame(
                ocr_analysis_id=model.id,
                ordinal=frame.ordinal,
                requested_timestamp_seconds=decimal_value(frame.timestamp_seconds),
                recognized_text=frame.recognized_text,
            )
            for frame in result.frames
        )
        await self._session.flush()
        await ensure_representation_assembly(self._session, result.asset_id)
        return _expected_ocr(
            VisualOcrAnalysisRecord(
                id=model.id,
                media_asset_id=model.media_asset_id,
                source_sha256=model.source_sha256,
                schema_version=model.schema_version,
                frame_sampling_version=model.frame_sampling_version,
                ocr_version=model.ocr_version,
                ocr_runtime_id=model.ocr_runtime_id,
                ocr_config_version=model.ocr_config_version,
                language=model.language,
                status=model.status,
                frames=(),
                created_at=model.created_at,
            ),
            data,
        )

    async def ocr_record(self, model: ContentVisualOcrAnalysis) -> VisualOcrAnalysisRecord:
        rows = await self._session.scalars(
            select(ContentVisualOcrFrame)
            .where(ContentVisualOcrFrame.ocr_analysis_id == model.id)
            .order_by(ContentVisualOcrFrame.ordinal)
        )
        return VisualOcrAnalysisRecord(
            id=model.id,
            media_asset_id=model.media_asset_id,
            source_sha256=model.source_sha256,
            schema_version=model.schema_version,
            frame_sampling_version=model.frame_sampling_version,
            ocr_version=model.ocr_version,
            ocr_runtime_id=model.ocr_runtime_id,
            ocr_config_version=model.ocr_config_version,
            language=model.language,
            status=model.status,
            frames=tuple(
                VisualOcrFrameRecord(
                    ordinal=row.ordinal,
                    requested_timestamp_seconds=row.requested_timestamp_seconds,
                    recognized_text=row.recognized_text,
                )
                for row in rows
            ),
            created_at=model.created_at,
        )


class SqlAlchemyMediaAnalysisReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def video(
        self,
        asset_id: UUID,
        source_sha256: str,
        schema_version: int,
        measurement_version: int,
        config_version: str,
    ) -> VideoAnalysisRecord | None:
        async with self._session_factory() as session:
            row = await session.scalar(
                _video_identity(
                    asset_id,
                    source_sha256,
                    schema_version,
                    measurement_version,
                    config_version,
                )
            )
            return (
                await SqlAlchemyMediaAnalysisRepository(session).video_record(row)
                if row is not None
                else None
            )

    async def audio(
        self,
        asset_id: UUID,
        source_sha256: str,
        schema_version: int,
        measurement_version: int,
        config_version: str,
    ) -> AudioAnalysisRecord | None:
        async with self._session_factory() as session:
            row = await session.scalar(
                _audio_identity(
                    asset_id,
                    source_sha256,
                    schema_version,
                    measurement_version,
                    config_version,
                )
            )
            return _audio_record(row) if row is not None else None

    async def ocr(
        self,
        asset_id: UUID,
        source_sha256: str,
        schema_version: int,
        frame_sampling_version: int,
        ocr_version: int,
        ocr_runtime_id: str,
        ocr_config_version: str,
        language: str,
    ) -> VisualOcrAnalysisRecord | None:
        async with self._session_factory() as session:
            row = await session.scalar(
                _ocr_identity(
                    asset_id,
                    source_sha256,
                    schema_version,
                    frame_sampling_version,
                    ocr_version,
                    ocr_runtime_id,
                    ocr_config_version,
                    language,
                )
            )
            return (
                await SqlAlchemyMediaAnalysisRepository(session).ocr_record(row)
                if row is not None
                else None
            )


def _video_identity(
    asset_id: UUID,
    source_sha256: str,
    schema_version: int,
    measurement_version: int,
    config_version: str,
):
    return select(ContentVideoAnalysis).where(
        ContentVideoAnalysis.media_asset_id == asset_id,
        ContentVideoAnalysis.source_sha256 == source_sha256,
        ContentVideoAnalysis.schema_version == schema_version,
        ContentVideoAnalysis.measurement_version == measurement_version,
        ContentVideoAnalysis.config_version == config_version,
    )


def _audio_identity(
    asset_id: UUID,
    source_sha256: str,
    schema_version: int,
    measurement_version: int,
    config_version: str,
):
    return select(ContentAudioAnalysis).where(
        ContentAudioAnalysis.media_asset_id == asset_id,
        ContentAudioAnalysis.source_sha256 == source_sha256,
        ContentAudioAnalysis.schema_version == schema_version,
        ContentAudioAnalysis.measurement_version == measurement_version,
        ContentAudioAnalysis.config_version == config_version,
    )


def _ocr_identity(
    asset_id: UUID,
    source_sha256: str,
    schema_version: int,
    frame_sampling_version: int,
    ocr_version: int,
    ocr_runtime_id: str,
    ocr_config_version: str,
    language: str,
):
    return select(ContentVisualOcrAnalysis).where(
        ContentVisualOcrAnalysis.media_asset_id == asset_id,
        ContentVisualOcrAnalysis.source_sha256 == source_sha256,
        ContentVisualOcrAnalysis.schema_version == schema_version,
        ContentVisualOcrAnalysis.frame_sampling_version == frame_sampling_version,
        ContentVisualOcrAnalysis.ocr_version == ocr_version,
        ContentVisualOcrAnalysis.ocr_runtime_id == ocr_runtime_id,
        ContentVisualOcrAnalysis.ocr_config_version == ocr_config_version,
        ContentVisualOcrAnalysis.language == language,
    )


def _video_record(
    model: ContentVideoAnalysis, timestamps: tuple[Decimal, ...] = ()
) -> VideoAnalysisRecord:
    return VideoAnalysisRecord(
        id=model.id,
        media_asset_id=model.media_asset_id,
        source_sha256=model.source_sha256,
        schema_version=model.schema_version,
        measurement_version=model.measurement_version,
        config_version=model.config_version,
        status=model.status,
        duration_seconds=model.duration_seconds,
        width=model.width,
        height=model.height,
        frame_rate=model.frame_rate,
        has_video_stream=model.has_video_stream,
        has_audio_stream=model.has_audio_stream,
        cut_count=model.cut_count,
        cuts_per_minute=model.cuts_per_minute,
        created_at=model.created_at,
        cut_timestamps_seconds=timestamps,
    )


def _audio_record(model: ContentAudioAnalysis) -> AudioAnalysisRecord:
    return AudioAnalysisRecord(
        id=model.id,
        media_asset_id=model.media_asset_id,
        source_sha256=model.source_sha256,
        schema_version=model.schema_version,
        measurement_version=model.measurement_version,
        config_version=model.config_version,
        status=model.status,
        audio_duration_seconds=model.audio_duration_seconds,
        rms_dbfs=model.rms_dbfs,
        peak_dbfs=model.peak_dbfs,
        silence_fraction=model.silence_fraction,
        active_audio_fraction=model.active_audio_fraction,
        created_at=model.created_at,
    )


def _expected_video(record: VideoAnalysisRecord, data: VideoAnalysisInput) -> VideoAnalysisRecord:
    technical, cuts = data.technical, data.cuts
    return VideoAnalysisRecord(
        id=record.id,
        media_asset_id=technical.asset_id,
        source_sha256=data.source_sha256,
        schema_version=technical.schema_version,
        measurement_version=data.measurement_version,
        config_version=data.config_version,
        status="observed" if technical.has_video_stream else "no_video",
        duration_seconds=decimal_value(technical.duration_seconds),
        width=technical.width,
        height=technical.height,
        frame_rate=technical.frame_rate,
        has_video_stream=technical.has_video_stream,
        has_audio_stream=technical.has_audio_stream,
        cut_count=cuts.cut_count,
        cuts_per_minute=decimal_value(cuts.cuts_per_minute),
        created_at=record.created_at,
        cut_timestamps_seconds=tuple(Decimal(value) for value in cuts.cut_timestamps_seconds),
    )


def _expected_audio(record: AudioAnalysisRecord, data: AudioAnalysisInput) -> AudioAnalysisRecord:
    value = data.measured
    return AudioAnalysisRecord(
        id=record.id,
        media_asset_id=value.asset_id,
        source_sha256=data.source_sha256,
        schema_version=value.schema_version,
        measurement_version=data.measurement_version,
        config_version=data.config_version,
        status="observed" if value.audio_duration_seconds is not None else "no_audio",
        audio_duration_seconds=decimal_value(value.audio_duration_seconds),
        rms_dbfs=decimal_value(value.rms_dbfs),
        peak_dbfs=decimal_value(value.peak_dbfs),
        silence_fraction=decimal_value(value.silence_fraction),
        active_audio_fraction=decimal_value(value.active_audio_fraction),
        created_at=record.created_at,
    )


def _expected_ocr(
    record: VisualOcrAnalysisRecord,
    data: VisualOcrAnalysisInput,
) -> VisualOcrAnalysisRecord:
    value = data.result
    return VisualOcrAnalysisRecord(
        id=record.id,
        media_asset_id=value.asset_id,
        source_sha256=data.source_sha256,
        schema_version=value.schema_version,
        frame_sampling_version=value.frame_sampling_version,
        ocr_version=value.ocr_version,
        ocr_runtime_id=value.ocr_runtime_id,
        ocr_config_version=value.ocr_config_version,
        language=value.language,
        status=value.status,
        frames=ocr_frames(value.frames),
        created_at=record.created_at,
    )
