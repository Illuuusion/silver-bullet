"""Short transactions around pure semantic inference and immutable persistence."""

from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.models import (
    ContentDataset,
    ContentDatasetMember,
    ContentMediaAsset,
    ContentRepresentation,
    ContentSemanticAnnotation,
)
from app.content.semantic_annotations import (
    EMPTY_PAYLOAD,
    SemanticAnnotationError,
    SemanticAnnotationPayloadV1,
    SemanticAnnotationProvider,
    annotation_identity,
    bounded_payload_bytes,
    build_semantic_input,
    input_fingerprint,
    representation_fingerprint,
    validate_and_resolve,
)
from app.infrastructure.database import SessionLocal


class AnnotateContentRepresentation:
    def __init__(
        self,
        provider: SemanticAnnotationProvider,
        session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
    ) -> None:
        self._provider = provider
        self._session_factory = session_factory

    async def execute(self, representation_id: UUID) -> ContentSemanticAnnotation:
        producer = self._provider.producer
        if producer.annotation_schema_version != 1:
            raise SemanticAnnotationError("unsupported annotation schema version")
        # Phase A: select exact immutable source and check existing artifact.
        async with self._session_factory() as session:
            source = await session.get(ContentRepresentation, representation_id)
            if source is None:
                raise SemanticAnnotationError("representation does not exist")
            fingerprint = representation_fingerprint(source)
            input_data = build_semantic_input(source)
            identity = annotation_identity(representation_id, fingerprint, producer)
            existing = await session.scalar(
                select(ContentSemanticAnnotation).where(
                    ContentSemanticAnnotation.identity_sha256 == identity
                )
            )
            if existing is not None:
                return existing

        # Phase B: no session or transaction spans inference.
        has_semantic_text = any(
            item.get("kind") != "cut" and bool(item.get("text")) for item in input_data.evidence
        )
        if has_semantic_text:
            proposed = SemanticAnnotationPayloadV1.model_validate(
                await self._provider.annotate(input_data)
            )
            resolved = validate_and_resolve(proposed, input_data)
            status = "completed"
        else:
            resolved = EMPTY_PAYLOAD
            status = "insufficient_evidence"
        payload = resolved.model_dump(mode="json")
        payload_bytes = bounded_payload_bytes(resolved)

        # Phase C: revalidate the selected source; a newer source may coexist.
        async with self._session_factory() as session, session.begin():
            source = await session.get(ContentRepresentation, representation_id)
            if source is None or representation_fingerprint(source) != fingerprint:
                raise SemanticAnnotationError("source representation changed")
            if build_semantic_input(source) != input_data:
                raise SemanticAnnotationError("source evidence mapping changed")
            await session.scalar(
                insert(ContentSemanticAnnotation)
                .values(
                    id=uuid4(),
                    representation_id=representation_id,
                    representation_fingerprint=fingerprint,
                    annotation_schema_version=producer.annotation_schema_version,
                    provider=producer.provider,
                    model=producer.model,
                    runtime_version=producer.runtime_version,
                    prompt_template_version=producer.prompt_template_version,
                    config_version=producer.config_version,
                    input_fingerprint=input_fingerprint(fingerprint, input_data, producer),
                    identity_sha256=identity,
                    output_fingerprint=sha256(payload_bytes).hexdigest(),
                    status=status,
                    payload=payload,
                )
                .on_conflict_do_nothing(constraint="content_semantic_annotation_identity")
                .returning(ContentSemanticAnnotation.id)
            )
            result = await session.scalar(
                select(ContentSemanticAnnotation).where(
                    ContentSemanticAnnotation.identity_sha256 == identity
                )
            )
            assert result is not None
            if (
                result.representation_fingerprint != fingerprint
                or result.input_fingerprint != input_fingerprint(fingerprint, input_data, producer)
            ):
                raise SemanticAnnotationError("annotation identity has conflicting input")
            from app.infrastructure.persistence.decision_refresh import (
                ensure_current_decision_refresh,
            )

            item_id = await session.scalar(
                select(ContentMediaAsset.content_item_id).where(
                    ContentMediaAsset.id == source.media_asset_id
                )
            )
            if item_id is not None:
                await ensure_current_decision_refresh(session, item_id, only_if_changed=True)
            return result


class ContentSemanticAnnotationReads:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def get(self, annotation_id: UUID) -> ContentSemanticAnnotation | None:
        async with self._session_factory() as session:
            return await session.get(ContentSemanticAnnotation, annotation_id)

    async def get_exact(self, identity_sha256: str) -> ContentSemanticAnnotation | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(ContentSemanticAnnotation).where(
                    ContentSemanticAnnotation.identity_sha256 == identity_sha256
                )
            )

    async def get_for_representation(
        self, representation_id: UUID, identity_sha256: str
    ) -> ContentSemanticAnnotation | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(ContentSemanticAnnotation).where(
                    ContentSemanticAnnotation.representation_id == representation_id,
                    ContentSemanticAnnotation.identity_sha256 == identity_sha256,
                )
            )


async def evaluate_semantic_dataset(
    dataset_id: UUID,
    annotator: AnnotateContentRepresentation,
    session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
) -> dict[str, object]:
    """Run exact frozen members; report structural completion, never accuracy."""
    async with session_factory() as session:
        dataset = await session.get(ContentDataset, dataset_id)
        if dataset is None or not dataset.is_frozen:
            raise ValueError("frozen dataset required")
        members = tuple(
            (
                await session.scalars(
                    select(ContentDatasetMember)
                    .where(ContentDatasetMember.dataset_id == dataset_id)
                    .order_by(ContentDatasetMember.ordinal)
                )
            ).all()
        )
        if len(members) != dataset.member_count:
            raise ValueError("dataset membership mismatch")
        exact_members = tuple((row.ordinal, row.representation_id) for row in members)
    results: list[dict[str, object]] = []
    for ordinal, representation_id in exact_members:
        try:
            annotation = await annotator.execute(representation_id)
            results.append(
                {
                    "ordinal": ordinal,
                    "representation_id": str(representation_id),
                    "annotation_id": str(annotation.id),
                    "status": annotation.status,
                    "schema_valid": True,
                    "evidence_valid": True,
                    "input_fingerprint": annotation.input_fingerprint,
                    "output_fingerprint": annotation.output_fingerprint,
                }
            )
        except Exception as error:
            results.append(
                {
                    "ordinal": ordinal,
                    "representation_id": str(representation_id),
                    "annotation_id": None,
                    "status": "failed",
                    "schema_valid": False,
                    "evidence_valid": False,
                    "error_type": type(error).__name__,
                }
            )
    total = len(exact_members)
    completed = sum(row["status"] == "completed" for row in results)
    insufficient = sum(row["status"] == "insufficient_evidence" for row in results)
    failed = sum(row["status"] == "failed" for row in results)
    schema_valid = sum(row["schema_valid"] is True for row in results)
    evidence_valid = sum(row["evidence_valid"] is True for row in results)
    return {
        "evaluator_version": 1,
        "dataset_id": str(dataset_id),
        "member_count": total,
        "completed_count": completed,
        "insufficient_evidence_count": insufficient,
        "failed_count": failed,
        "completion_rate": completed / total,
        "schema_valid_rate": schema_valid / total,
        "evidence_reference_valid_rate": evidence_valid / total,
        "members": results,
    }
