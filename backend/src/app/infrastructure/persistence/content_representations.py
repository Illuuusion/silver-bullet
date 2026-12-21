"""Selection, exact provenance checks, and short PostgreSQL write for Level 2."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.models import (
    ContentAudioAnalysis,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentRepresentation,
    ContentTranscript,
    ContentTranscriptSegment,
    ContentVideoAnalysis,
    ContentVideoCut,
    ContentVisualOcrAnalysis,
    ContentVisualOcrFrame,
)
from app.content.representation import (
    REPRESENTATION_VERSION,
    SCHEMA_VERSION,
    RepresentationInputsNotReadyError,
    RepresentationProvenanceError,
    build_evidence,
    input_sha256,
)
from app.content.visual_ocr import (
    FRAME_SAMPLING_VERSION,
    OCR_CONFIG_VERSION,
    OCR_LANGUAGE,
    OCR_RUNTIME_ID,
    OCR_VERSION,
)
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.representation_transcripts import (
    select_representation_transcript,
)
from app.infrastructure.persistence.social_content import provider_media_slot_advisory_keys

# Shared bounded upstream winner probes for Stage 9 and workspace/recovery reads.
CURRENT_REPRESENTATION_INPUTS_SQL = """
        SELECT c.id, a.id AS asset_id, a.sha256, a.acquisition_state,
               v.id AS video_id, au.id AS audio_id, o.id AS ocr_id,
               ml.language AS manual_language, sl.language AS stt_language,
               ml2.language AS manual_second, sl2.language AS stt_second,
               mt.id AS manual_id, st.id AS stt_id, et.id AS empty_id
        FROM content_items c
        LEFT JOIN LATERAL (
            SELECT * FROM content_media_assets WHERE content_item_id = c.id
            AND media_kind = 'video' ORDER BY created_at DESC, id DESC LIMIT 1
        ) a ON true
        LEFT JOIN LATERAL (
            SELECT id FROM content_video_analyses WHERE media_asset_id = a.id
            AND source_sha256 = a.sha256 AND schema_version = 1
            AND measurement_version = 3 AND config_version = 'scene-0.30'
            ORDER BY created_at DESC, id DESC LIMIT 1
        ) v ON true
        LEFT JOIN LATERAL (
            SELECT id FROM content_audio_analyses WHERE media_asset_id = a.id
            AND source_sha256 = a.sha256 AND schema_version = 1
            AND measurement_version = 1
            AND config_version = 'first-audio-samples-silence-50db-0.25s'
            ORDER BY created_at DESC, id DESC LIMIT 1
        ) au ON true
        LEFT JOIN LATERAL (
            SELECT id FROM content_visual_ocr_analyses WHERE media_asset_id = a.id
            AND source_sha256 = a.sha256 AND schema_version = 1
            AND frame_sampling_version IN (1, :sampling) AND ocr_version = :ocr_version
            AND ocr_runtime_id = :runtime AND ocr_config_version = :config
            AND language = :language
            ORDER BY frame_sampling_version DESC, created_at DESC, id DESC LIMIT 1
        ) o ON true
        LEFT JOIN LATERAL (
            SELECT language FROM content_transcripts WHERE media_asset_id = a.id
            AND origin = 'manual' ORDER BY language LIMIT 1
        ) ml ON true
        LEFT JOIN LATERAL (
            SELECT language FROM content_transcripts WHERE media_asset_id = a.id
            AND origin = 'manual' AND language > ml.language ORDER BY language LIMIT 1
        ) ml2 ON true
        LEFT JOIN LATERAL (
            SELECT language FROM content_transcripts WHERE media_asset_id = a.id
            AND origin = 'stt' AND text != '' ORDER BY language LIMIT 1
        ) sl ON true
        LEFT JOIN LATERAL (
            SELECT language FROM content_transcripts WHERE media_asset_id = a.id
            AND origin = 'stt' AND text != '' AND language > sl.language
            ORDER BY language LIMIT 1
        ) sl2 ON true
        LEFT JOIN LATERAL (
            SELECT id FROM content_transcripts WHERE media_asset_id = a.id
            AND origin = 'manual' AND language = COALESCE(ml.language, sl.language)
            ORDER BY created_at DESC, id DESC LIMIT 1
        ) mt ON true
        LEFT JOIN LATERAL (
            SELECT id FROM content_transcripts WHERE media_asset_id = a.id
            AND origin = 'stt' AND text != '' AND language = COALESCE(ml.language, sl.language)
            ORDER BY stt_version DESC, model_id DESC, config_version DESC, id DESC LIMIT 1
        ) st ON true
        LEFT JOIN LATERAL (
            SELECT id FROM content_transcripts WHERE media_asset_id = a.id
            AND origin = 'stt' AND text = ''
            ORDER BY stt_version DESC, model_id DESC, config_version DESC, id DESC LIMIT 1
        ) et ON true
        WHERE c.id = ANY(:ids)
    """

CURRENT_REPRESENTATION_INPUT_PARAMETERS = {
    "sampling": FRAME_SAMPLING_VERSION,
    "ocr_version": OCR_VERSION,
    "runtime": OCR_RUNTIME_ID,
    "config": OCR_CONFIG_VERSION,
    "language": OCR_LANGUAGE,
}


class StaleRepresentationSourceError(ValueError):
    """A delayed intent no longer names the current canonical source."""


@dataclass(frozen=True, kw_only=True)
class RepresentationInputIds:
    video_analysis_id: UUID
    transcript_id: UUID | None = None
    audio_analysis_id: UUID | None = None
    ocr_analysis_id: UUID | None = None


class ContentRepresentationInputSelector:
    """V1 pins current producer identities, then applies shared transcript evidence policy."""

    async def select(self, session: AsyncSession, asset_id: UUID) -> RepresentationInputIds:
        source = await session.scalar(
            select(ContentMediaAsset.sha256).where(ContentMediaAsset.id == asset_id)
        )
        video = await session.scalar(
            select(ContentVideoAnalysis)
            .where(
                ContentVideoAnalysis.media_asset_id == asset_id,
                ContentVideoAnalysis.source_sha256 == source,
                ContentVideoAnalysis.schema_version == 1,
                ContentVideoAnalysis.measurement_version == 3,
                ContentVideoAnalysis.config_version == "scene-0.30",
            )
            .order_by(ContentVideoAnalysis.created_at.desc(), ContentVideoAnalysis.id.desc())
            .limit(1)
        )
        if video is None:
            raise RepresentationInputsNotReadyError("current video analysis is not available")
        audio = await session.scalar(
            select(ContentAudioAnalysis)
            .where(
                ContentAudioAnalysis.media_asset_id == asset_id,
                ContentAudioAnalysis.source_sha256 == source,
                ContentAudioAnalysis.schema_version == 1,
                ContentAudioAnalysis.measurement_version == 1,
                ContentAudioAnalysis.config_version == "first-audio-samples-silence-50db-0.25s",
            )
            .order_by(ContentAudioAnalysis.created_at.desc(), ContentAudioAnalysis.id.desc())
            .limit(1)
        )
        ocr = await session.scalar(
            select(ContentVisualOcrAnalysis)
            .where(
                ContentVisualOcrAnalysis.media_asset_id == asset_id,
                ContentVisualOcrAnalysis.source_sha256 == source,
                ContentVisualOcrAnalysis.schema_version == 1,
                ContentVisualOcrAnalysis.frame_sampling_version.in_((1, FRAME_SAMPLING_VERSION)),
                ContentVisualOcrAnalysis.ocr_version == OCR_VERSION,
                ContentVisualOcrAnalysis.ocr_runtime_id == OCR_RUNTIME_ID,
                ContentVisualOcrAnalysis.ocr_config_version == OCR_CONFIG_VERSION,
                ContentVisualOcrAnalysis.language == OCR_LANGUAGE,
            )
            .order_by(
                ContentVisualOcrAnalysis.frame_sampling_version.desc(),
                ContentVisualOcrAnalysis.created_at.desc(),
                ContentVisualOcrAnalysis.id.desc(),
            )
            .limit(1)
        )
        transcript_id = await select_representation_transcript(session, asset_id)
        return RepresentationInputIds(
            video_analysis_id=video.id,
            transcript_id=transcript_id,
            audio_analysis_id=audio.id if audio else None,
            ocr_analysis_id=ocr.id if ocr else None,
        )


async def select_current_representation(
    session: AsyncSession, content_item_id: UUID
) -> tuple[ContentMediaAsset | None, ContentRepresentation | None]:
    """Read-only currentness authority: exact Stage 9 inputs, never insert order."""
    asset = await session.scalar(
        select(ContentMediaAsset)
        .where(
            ContentMediaAsset.content_item_id == content_item_id,
            ContentMediaAsset.media_kind == ContentMediaKind.VIDEO,
        )
        .order_by(ContentMediaAsset.created_at.desc(), ContentMediaAsset.id.desc())
        .limit(1)
    )
    if (
        asset is None
        or asset.acquisition_state != ContentMediaAcquisitionState.STORED
        or not asset.sha256
    ):
        return asset, None
    try:
        ids = await ContentRepresentationInputSelector().select(session, asset.id)
    except (RepresentationInputsNotReadyError, RepresentationProvenanceError):
        return asset, None
    fingerprint = input_sha256(
        asset.id,
        asset.sha256,
        ids.video_analysis_id,
        ids.transcript_id,
        ids.audio_analysis_id,
        ids.ocr_analysis_id,
    )
    representation = await session.scalar(
        select(ContentRepresentation).where(
            ContentRepresentation.media_asset_id == asset.id,
            ContentRepresentation.source_sha256 == asset.sha256,
            ContentRepresentation.input_sha256 == fingerprint,
            ContentRepresentation.schema_version == SCHEMA_VERSION,
            ContentRepresentation.representation_version == REPRESENTATION_VERSION,
        )
    )
    return asset, representation


async def select_current_representations(
    session: AsyncSession, content_item_ids: list[UUID]
) -> dict[UUID, tuple[ContentMediaAsset | None, ContentRepresentation | None]]:
    """Batch the Stage 9 winner probes; each lateral probe reads at most two rows."""
    if not content_item_ids:
        return {}
    rows = (
        (
            await session.execute(
                text(CURRENT_REPRESENTATION_INPUTS_SQL),
                {
                    "ids": content_item_ids,
                    "sampling": FRAME_SAMPLING_VERSION,
                    "ocr_version": OCR_VERSION,
                    "runtime": OCR_RUNTIME_ID,
                    "config": OCR_CONFIG_VERSION,
                    "language": OCR_LANGUAGE,
                },
            )
        )
        .mappings()
        .all()
    )
    assets = {
        asset.id: asset
        for asset in (
            await session.scalars(
                select(ContentMediaAsset).where(
                    ContentMediaAsset.id.in_(
                        [row.asset_id for row in rows if row.asset_id is not None]
                    )
                )
            )
        ).all()
    }
    fingerprints: dict[UUID, str] = {}
    for row in rows:
        if (
            row.asset_id is None
            or row.acquisition_state != "stored"
            or not row.sha256
            or row.video_id is None
            or row.manual_second is not None
            or row.stt_second is not None
            or (
                row.manual_language is not None
                and row.stt_language is not None
                and row.manual_language != row.stt_language
            )
        ):
            continue
        transcript = (
            row.manual_id or row.stt_id
            if row.manual_language is not None or row.stt_language is not None
            else row.empty_id
        )
        fingerprints[row.id] = input_sha256(
            row.asset_id, row.sha256, row.video_id, transcript, row.audio_id, row.ocr_id
        )
    reps = {
        rep.input_sha256: rep
        for rep in (
            await session.scalars(
                select(ContentRepresentation).where(
                    ContentRepresentation.input_sha256.in_(list(fingerprints.values())),
                    ContentRepresentation.schema_version == SCHEMA_VERSION,
                    ContentRepresentation.representation_version == REPRESENTATION_VERSION,
                )
            )
        ).all()
    }
    return {
        row.id: (assets.get(row.asset_id), reps.get(fingerprints.get(row.id, ""))) for row in rows
    }


@dataclass(frozen=True, kw_only=True)
class RepresentationBuildPlan:
    status: Literal["READY", "NOT_READY", "INVALID"]
    inputs: RepresentationInputIds | None = None
    input_sha256: str | None = None
    duration_seconds: Decimal | None = None
    evidence: dict[str, object] | None = None
    error: ValueError | None = None


async def prepare_representation_inputs(
    session: AsyncSession,
    asset_id: UUID,
    asset: ContentMediaAsset | None,
    *,
    inputs: RepresentationInputIds | None = None,
    selector: ContentRepresentationInputSelector | None = None,
) -> RepresentationBuildPlan:
    """Canonical Stage 9 selection and validation, shared by build and orchestration.

    The caller fences/locks its source. Only the selected transcript body is loaded;
    missing prerequisites and invalid evidence retain the canonical error types.
    """
    selected: RepresentationInputIds | None = None
    fingerprint: str | None = None
    try:
        if (
            asset is None
            or asset.acquisition_state != ContentMediaAcquisitionState.STORED
            or asset.media_kind != ContentMediaKind.VIDEO
            or asset.sha256 is None
        ):
            raise RepresentationInputsNotReadyError("canonical stored video asset is required")
        selected = inputs or await (selector or ContentRepresentationInputSelector()).select(
            session, asset_id
        )
        fingerprint = input_sha256(
            asset_id,
            asset.sha256,
            selected.video_analysis_id,
            selected.transcript_id,
            selected.audio_analysis_id,
            selected.ocr_analysis_id,
        )
        video = await session.get(
            ContentVideoAnalysis, selected.video_analysis_id, with_for_update=True
        )
        transcript = (
            await session.get(ContentTranscript, selected.transcript_id, with_for_update=True)
            if selected.transcript_id
            else None
        )
        audio = (
            await session.get(
                ContentAudioAnalysis, selected.audio_analysis_id, with_for_update=True
            )
            if selected.audio_analysis_id
            else None
        )
        ocr = (
            await session.get(
                ContentVisualOcrAnalysis, selected.ocr_analysis_id, with_for_update=True
            )
            if selected.ocr_analysis_id
            else None
        )
        if video is None:
            raise RepresentationInputsNotReadyError("selected video analysis is missing")
        for name, row in (("video", video), ("audio", audio), ("OCR", ocr)):
            if row is not None and (
                row.media_asset_id != asset_id or row.source_sha256 != asset.sha256
            ):
                raise RepresentationProvenanceError(f"{name} source does not match canonical asset")
        if transcript is not None and transcript.media_asset_id != asset_id:
            raise RepresentationProvenanceError("transcript belongs to another asset")
        if selected.transcript_id is not None and transcript is None:
            raise RepresentationInputsNotReadyError("selected transcript is missing")
        if selected.audio_analysis_id is not None and audio is None:
            raise RepresentationInputsNotReadyError("selected audio analysis is missing")
        if selected.ocr_analysis_id is not None and ocr is None:
            raise RepresentationInputsNotReadyError("selected OCR analysis is missing")
        cuts = tuple(
            (
                await session.scalars(
                    select(ContentVideoCut)
                    .where(ContentVideoCut.video_analysis_id == video.id)
                    .order_by(ContentVideoCut.ordinal)
                )
            ).all()
        )
        segments = (
            tuple(
                (
                    await session.scalars(
                        select(ContentTranscriptSegment)
                        .where(ContentTranscriptSegment.transcript_id == transcript.id)
                        .order_by(ContentTranscriptSegment.ordinal)
                    )
                ).all()
            )
            if transcript
            else ()
        )
        frames = (
            tuple(
                (
                    await session.scalars(
                        select(ContentVisualOcrFrame)
                        .where(ContentVisualOcrFrame.ocr_analysis_id == ocr.id)
                        .order_by(ContentVisualOcrFrame.ordinal)
                    )
                ).all()
            )
            if ocr
            else ()
        )
        evidence = build_evidence(video, cuts, transcript, segments, audio, ocr, frames)
        return RepresentationBuildPlan(
            status="READY",
            inputs=selected,
            input_sha256=fingerprint,
            duration_seconds=video.duration_seconds,
            evidence=evidence,
        )
    except RepresentationInputsNotReadyError as error:
        return RepresentationBuildPlan(status="NOT_READY", error=error)
    except RepresentationProvenanceError as error:
        return RepresentationBuildPlan(
            status="INVALID",
            inputs=selected,
            input_sha256=fingerprint,
            error=error,
        )


class BuildContentRepresentation:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
        selector: ContentRepresentationInputSelector | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._selector = selector or ContentRepresentationInputSelector()

    async def execute(
        self,
        asset_id: UUID,
        *,
        inputs: RepresentationInputIds | None = None,
        source_revision: int | None = None,
        source_sha256: str | None = None,
    ) -> ContentRepresentation:
        async with self._session_factory() as session, session.begin():
            if source_revision is not None:
                item_id = await session.scalar(
                    select(ContentMediaAsset.content_item_id).where(
                        ContentMediaAsset.id == asset_id
                    )
                )
                if item_id is None:
                    raise StaleRepresentationSourceError("source removed")
                one, two = provider_media_slot_advisory_keys(item_id, ContentMediaKind.VIDEO)
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:one, :two)"), {"one": one, "two": two}
                )
                current_id = await session.scalar(
                    select(ContentMediaAsset.id)
                    .where(
                        ContentMediaAsset.content_item_id == item_id,
                        ContentMediaAsset.media_kind == ContentMediaKind.VIDEO,
                    )
                    .order_by(ContentMediaAsset.created_at.desc(), ContentMediaAsset.id.desc())
                    .limit(1)
                )
                if current_id != asset_id:
                    raise StaleRepresentationSourceError("source superseded")
            asset = await session.scalar(
                select(ContentMediaAsset).where(ContentMediaAsset.id == asset_id).with_for_update()
            )
            if source_revision is not None and (
                asset is None
                or asset.source_revision != source_revision
                or asset.sha256 != source_sha256
                or asset.acquisition_state != ContentMediaAcquisitionState.STORED
            ):
                raise StaleRepresentationSourceError("source revision changed")
            plan = await prepare_representation_inputs(
                session, asset_id, asset, inputs=inputs, selector=self._selector
            )
            if plan.error is not None:
                raise plan.error
            assert asset is not None and plan.inputs is not None
            selected = plan.inputs
            evidence, fingerprint = plan.evidence, plan.input_sha256
            values = dict(
                id=uuid4(),
                media_asset_id=asset_id,
                source_sha256=asset.sha256,
                schema_version=SCHEMA_VERSION,
                representation_version=REPRESENTATION_VERSION,
                input_sha256=fingerprint,
                video_analysis_id=selected.video_analysis_id,
                transcript_id=selected.transcript_id,
                audio_analysis_id=selected.audio_analysis_id,
                ocr_analysis_id=selected.ocr_analysis_id,
                duration_seconds=plan.duration_seconds,
                evidence=evidence,
            )
            statement = (
                insert(ContentRepresentation)
                .values(**values)
                .on_conflict_do_nothing(constraint="content_representation_identity")
                .returning(ContentRepresentation.id)
            )
            created_id = await session.scalar(statement)
            row = await session.scalar(
                select(ContentRepresentation).where(
                    ContentRepresentation.media_asset_id == asset_id,
                    ContentRepresentation.source_sha256 == asset.sha256,
                    ContentRepresentation.representation_version == REPRESENTATION_VERSION,
                    ContentRepresentation.input_sha256 == fingerprint,
                )
            )
            assert row is not None
            if created_id is None and (
                row.video_analysis_id != selected.video_analysis_id
                or row.transcript_id != selected.transcript_id
                or row.audio_analysis_id != selected.audio_analysis_id
                or row.ocr_analysis_id != selected.ocr_analysis_id
                or row.evidence != evidence
            ):
                raise RepresentationProvenanceError(
                    "representation identity has conflicting evidence"
                )
            from app.infrastructure.persistence.decision_refresh import (
                ensure_current_decision_refresh,
            )

            await ensure_current_decision_refresh(session, asset.content_item_id)
            return row


class SqlAlchemyContentRepresentationReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def get(self, representation_id: UUID) -> ContentRepresentation | None:
        async with self._session_factory() as session:
            return await session.get(ContentRepresentation, representation_id)

    async def get_exact(
        self, asset_id: UUID, source_sha256: str, inputs: RepresentationInputIds
    ) -> ContentRepresentation | None:
        fingerprint = input_sha256(
            asset_id,
            source_sha256,
            inputs.video_analysis_id,
            inputs.transcript_id,
            inputs.audio_analysis_id,
            inputs.ocr_analysis_id,
        )
        async with self._session_factory() as session:
            return await session.scalar(
                select(ContentRepresentation).where(
                    ContentRepresentation.media_asset_id == asset_id,
                    ContentRepresentation.source_sha256 == source_sha256,
                    ContentRepresentation.representation_version == REPRESENTATION_VERSION,
                    ContentRepresentation.input_sha256 == fingerprint,
                )
            )
