"""Crash-safe content-scoped intents and cheap local dispatch through the Stage 9 builder."""

import logging
from uuid import UUID

from sqlalchemy import literal_column, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAsset,
    ContentRepresentation,
)
from app.content.representation import (
    REPRESENTATION_VERSION,
    SCHEMA_VERSION,
    RepresentationInputsNotReadyError,
    RepresentationProvenanceError,
)
from app.content.representation_assembly import (
    InvalidRepresentationAssemblyError,
    RepresentationAssemblyInput,
    RepresentationAssemblyResult,
)
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.content_representations import (
    BuildContentRepresentation,
    RepresentationInputIds,
    StaleRepresentationSourceError,
    prepare_representation_inputs,
)
from app.infrastructure.persistence.runtime_state import OutboxEvent

REPRESENTATION_ASSEMBLY_REQUESTED = "media.representation_assembly.requested"
logger = logging.getLogger(__name__)


async def ensure_representation_assembly(
    session: AsyncSession, asset_id: UUID
) -> RepresentationAssemblyResult:
    """Caller owns the artifact transaction. Asset lock serializes all completion hooks.

    Missing required facts are waiting, never an execution failure. Optional arrivals
    select a new immutable input fingerprint, leaving earlier representations intact.
    """
    asset = await session.scalar(
        select(ContentMediaAsset).where(ContentMediaAsset.id == asset_id).with_for_update()
    )
    if (
        asset is not None
        and await session.scalar(
            select(ContentItem.kind).where(ContentItem.id == asset.content_item_id)
        )
        != ContentKind.SHORT_VIDEO
    ):
        return RepresentationAssemblyResult("NOT_READY")
    # Maintain an existing Decision currentness fence in the same Level-1 fact
    # transaction, including the gap before a new representation is assembled.
    if asset is not None:
        from app.infrastructure.persistence.decision_refresh import (
            DecisionRefresh,
            ensure_current_decision_refresh,
        )

        has_decision = await session.scalar(
            select(DecisionRefresh.id)
            .join(ContentItem, ContentItem.social_account_id == DecisionRefresh.account_id)
            .where(
                ContentItem.id == asset.content_item_id,
                DecisionRefresh.decision_id.is_not(None),
            )
            .limit(1)
        )
        if has_decision is not None:
            await ensure_current_decision_refresh(
                session, asset.content_item_id, only_if_changed=True
            )
    plan = await prepare_representation_inputs(session, asset_id, asset)
    if plan.status == "NOT_READY":
        logger.info("representation not ready", extra={"asset_id": str(asset_id)})
        return RepresentationAssemblyResult("NOT_READY")
    # INVALID retains exact canonical inputs: delivery invokes Stage 9 again and
    # parks the deterministic validation failure through the existing outbox path.
    assert (
        asset is not None
        and asset.sha256 is not None
        and plan.inputs is not None
        and plan.input_sha256 is not None
    )
    inputs, fingerprint = plan.inputs, plan.input_sha256
    existing = await session.scalar(
        select(ContentRepresentation.id).where(
            ContentRepresentation.media_asset_id == asset_id,
            ContentRepresentation.source_sha256 == asset.sha256,
            ContentRepresentation.representation_version == REPRESENTATION_VERSION,
            ContentRepresentation.input_sha256 == fingerprint,
        )
    )
    if existing is not None:
        logger.info("assembly already exists", extra={"asset_id": str(asset_id)})
        return RepresentationAssemblyResult("EXISTING", existing)
    key = (
        f"representation:{asset_id}:r{asset.source_revision}"
        f":s{SCHEMA_VERSION}:v{REPRESENTATION_VERSION}:{fingerprint}"
    )
    # Under the asset lock, also recognize dispatched/parked delivery. A fresh
    # optional input set gets its own identity; repeated hooks never grow the outbox.
    prior = await session.scalar(
        select(OutboxEvent.id)
        .where(
            OutboxEvent.event_type == REPRESENTATION_ASSEMBLY_REQUESTED,
            OutboxEvent.aggregate_id == asset_id,
            OutboxEvent.event_type.like(literal_column("'media.%'")),
            OutboxEvent.deduplication_key == key,
        )
        .limit(1)
    )
    if prior is None:
        data = RepresentationAssemblyInput(
            asset_id=asset_id,
            source_revision=asset.source_revision,
            source_sha256=asset.sha256,
            schema_version=SCHEMA_VERSION,
            representation_version=REPRESENTATION_VERSION,
            video_analysis_id=inputs.video_analysis_id,
            transcript_id=inputs.transcript_id,
            audio_analysis_id=inputs.audio_analysis_id,
            ocr_analysis_id=inputs.ocr_analysis_id,
        )
        await session.execute(
            insert(OutboxEvent)
            .values(
                event_type=REPRESENTATION_ASSEMBLY_REQUESTED,
                aggregate_id=asset_id,
                payload=data.model_dump(mode="json"),
                deduplication_key=key,
            )
            .on_conflict_do_nothing(
                index_elements=[OutboxEvent.event_type, OutboxEvent.deduplication_key],
                index_where=OutboxEvent.dispatched_at.is_(None),
            )
        )
        logger.info("assembly scheduled", extra={"asset_id": str(asset_id)})
    return RepresentationAssemblyResult("QUEUED")


class DispatchRepresentationAssembly:
    """No media/provider calls. Existing outbox leases own retry and crash recovery."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._builder = BuildContentRepresentation(sessions)

    async def start(self, data: RepresentationAssemblyInput) -> RepresentationAssemblyResult:
        try:
            row = await self._builder.execute(
                data.asset_id,
                source_revision=data.source_revision,
                source_sha256=data.source_sha256,
                inputs=RepresentationInputIds(
                    video_analysis_id=data.video_analysis_id,
                    transcript_id=data.transcript_id,
                    audio_analysis_id=data.audio_analysis_id,
                    ocr_analysis_id=data.ocr_analysis_id,
                ),
            )
        except StaleRepresentationSourceError:
            logger.info("stale source ignored", extra={"asset_id": str(data.asset_id)})
            return RepresentationAssemblyResult("STALE")
        except (RepresentationInputsNotReadyError, RepresentationProvenanceError) as error:
            logger.warning(
                "assembly failed",
                extra={"asset_id": str(data.asset_id), "category": "invalid_prerequisites"},
            )
            raise InvalidRepresentationAssemblyError("invalid canonical prerequisites") from error
        except Exception:
            logger.warning(
                "assembly failed", extra={"asset_id": str(data.asset_id), "category": "transient"}
            )
            raise
        logger.info(
            "assembly completed",
            extra={"asset_id": str(data.asset_id), "representation_id": str(row.id)},
        )
        return RepresentationAssemblyResult("COMPLETE", row.id)
