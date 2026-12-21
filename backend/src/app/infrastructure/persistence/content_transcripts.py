from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.models import ContentItem, ContentMediaAcquisitionState, ContentMediaAsset
from app.content.models import ContentTranscript as Model
from app.content.models import ContentTranscriptSegment as SegmentModel
from app.content.transcripts import (
    ContentTranscript,
    GeneratedTranscriptArtifactV1,
    GeneratedTranscriptConflictError,
    GeneratedTranscriptInput,
    RegisterContentTranscriptInput,
    TranscriptSegmentV1,
)
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.media_source_fence import lock_current_media
from app.infrastructure.persistence.representation_assembly import ensure_representation_assembly
from app.infrastructure.persistence.transcript_evidence_selection import (
    selected_transcript_predicate,
)
from app.social.models import SocialAccount


class SqlAlchemyContentTranscriptRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def register(self, data: RegisterContentTranscriptInput) -> ContentTranscript | None:
        owned = await self._session.scalar(
            select(ContentMediaAsset.id)
            .join(ContentItem)
            .join(SocialAccount)
            .where(
                ContentMediaAsset.id == data.media_asset_id,
                ContentMediaAsset.content_item_id == data.content_item_id,
                ContentMediaAsset.acquisition_state == ContentMediaAcquisitionState.STORED,
                SocialAccount.creator_id == data.creator_id,
            )
            .with_for_update()
        )
        if owned is None:
            return None
        model = await self._session.scalar(
            select(Model).where(
                Model.media_asset_id == data.media_asset_id,
                Model.origin == "manual",
                Model.language == data.language,
                Model.sha256 == data.sha256,
            )
        )
        if model is None:
            model = Model(
                media_asset_id=data.media_asset_id,
                language=data.language,
                text=data.text,
                sha256=data.sha256,
            )
            self._session.add(model)
            await self._session.flush()
        await ensure_representation_assembly(self._session, data.media_asset_id)
        return _dto(model)

    async def register_generated(
        self, data: GeneratedTranscriptInput, content_sha256: str
    ) -> GeneratedTranscriptArtifactV1 | None:
        if data.source_revision is not None:
            await lock_current_media(
                self._session,
                data.asset_id,
                revision=data.source_revision,
                sha256=data.media_source_sha256,
            )
        asset = await self._session.scalar(
            select(ContentMediaAsset.id)
            .where(
                ContentMediaAsset.id == data.asset_id,
                ContentMediaAsset.acquisition_state == ContentMediaAcquisitionState.STORED,
            )
            .with_for_update()
        )
        if asset is None:
            return None
        model = await self._session.scalar(
            select(Model).where(
                Model.media_asset_id == data.asset_id,
                Model.origin == "stt",
                Model.stt_version == data.stt_version,
                Model.model_id == data.model_id,
                Model.config_version == data.config_version,
            )
        )
        if model is not None:
            segments = await self._load_segments(model.id)
            if (
                model.sha256 != content_sha256
                or model.text != data.text
                or model.language != data.language
                or segments != data.segments
            ):
                raise GeneratedTranscriptConflictError("STT identity has conflicting output")
            await ensure_representation_assembly(self._session, data.asset_id)
            return GeneratedTranscriptArtifactV1(
                schema_version=1, transcript=_dto(model), segments=segments
            )
        model = Model(
            media_asset_id=data.asset_id,
            origin="stt",
            language=data.language,
            text=data.text,
            sha256=content_sha256,
            stt_version=data.stt_version,
            model_id=data.model_id,
            config_version=data.config_version,
        )
        self._session.add(model)
        await self._session.flush()
        self._session.add_all(
            SegmentModel(
                transcript_id=model.id,
                ordinal=segment.ordinal,
                start_seconds=segment.start_seconds,
                end_seconds=segment.end_seconds,
                text=segment.text,
            )
            for segment in data.segments
        )
        await self._session.flush()
        await ensure_representation_assembly(self._session, data.asset_id)
        return GeneratedTranscriptArtifactV1(
            schema_version=1, transcript=_dto(model), segments=data.segments
        )

    async def _load_segments(self, transcript_id: UUID) -> tuple[TranscriptSegmentV1, ...]:
        rows = await self._session.scalars(
            select(SegmentModel)
            .where(SegmentModel.transcript_id == transcript_id)
            .order_by(SegmentModel.ordinal)
        )
        return tuple(
            TranscriptSegmentV1(
                ordinal=row.ordinal,
                start_seconds=row.start_seconds,
                end_seconds=row.end_seconds,
                text=row.text,
            )
            for row in rows
        )


class SqlAlchemyContentTranscriptReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def get_generated(
        self, asset_id: UUID, stt_version: int, model_id: str, config_version: str
    ) -> GeneratedTranscriptArtifactV1 | None:
        async with self._session_factory() as session:
            model = await session.scalar(
                select(Model).where(
                    Model.media_asset_id == asset_id,
                    Model.origin == "stt",
                    Model.stt_version == stt_version,
                    Model.model_id == model_id,
                    Model.config_version == config_version,
                )
            )
            if model is None:
                return None
            rows = await session.scalars(
                select(SegmentModel)
                .where(SegmentModel.transcript_id == model.id)
                .order_by(SegmentModel.ordinal)
            )
            segments = tuple(
                TranscriptSegmentV1(
                    ordinal=row.ordinal,
                    start_seconds=row.start_seconds,
                    end_seconds=row.end_seconds,
                    text=row.text,
                )
                for row in rows
            )
            return GeneratedTranscriptArtifactV1(
                schema_version=1, transcript=_dto(model), segments=segments
            )

    async def list_for_creator(
        self, creator_id: UUID, content_item_id: UUID, media_asset_id: UUID, limit: int
    ) -> tuple[ContentTranscript, ...] | None:
        async with self._session_factory() as session:
            owned = await session.scalar(
                select(ContentMediaAsset.id)
                .join(ContentItem)
                .join(SocialAccount)
                .where(
                    ContentMediaAsset.id == media_asset_id,
                    ContentMediaAsset.content_item_id == content_item_id,
                    ContentMediaAsset.acquisition_state == ContentMediaAcquisitionState.STORED,
                    SocialAccount.creator_id == creator_id,
                )
            )
            if owned is None:
                return None
            rows = (
                await session.scalars(
                    select(Model)
                    .where(Model.media_asset_id == media_asset_id)
                    .order_by(Model.created_at.desc(), Model.id.desc())
                    .limit(limit)
                )
            ).all()
        return tuple(_dto(row) for row in rows)

    async def get_for_creator(
        self, creator_id: UUID, content_item_id: UUID, media_asset_id: UUID, transcript_id: UUID
    ) -> ContentTranscript | None:
        async with self._session_factory() as session:
            model = await session.scalar(
                select(Model)
                .join(ContentMediaAsset)
                .join(ContentItem)
                .join(SocialAccount)
                .where(
                    Model.id == transcript_id,
                    Model.media_asset_id == media_asset_id,
                    ContentMediaAsset.content_item_id == content_item_id,
                    ContentMediaAsset.acquisition_state == ContentMediaAcquisitionState.STORED,
                    SocialAccount.creator_id == creator_id,
                )
            )
        return None if model is None else _dto(model)

    async def list_for_content(
        self, creator_id: UUID, content_item_id: UUID, limit: int
    ) -> tuple[ContentTranscript, ...] | None:
        async with self._session_factory() as session:
            owned = await session.scalar(
                select(ContentItem.id)
                .join(SocialAccount)
                .where(
                    ContentItem.id == content_item_id,
                    SocialAccount.creator_id == creator_id,
                )
            )
            if owned is None:
                return None
            rows = (
                await session.scalars(
                    select(Model)
                    .join(ContentMediaAsset)
                    .where(
                        ContentMediaAsset.content_item_id == content_item_id,
                        ContentMediaAsset.acquisition_state == ContentMediaAcquisitionState.STORED,
                        selected_transcript_predicate(),
                    )
                    .order_by(Model.created_at.desc(), Model.id.desc())
                    .limit(limit)
                )
            ).all()
        return tuple(_dto(row) for row in rows)


def _dto(model: Model) -> ContentTranscript:
    return ContentTranscript(
        model.id,
        model.media_asset_id,
        model.language,
        model.text,
        model.sha256,
        model.created_at,
        model.origin,
        model.stt_version,
        model.model_id,
        model.config_version,
    )
