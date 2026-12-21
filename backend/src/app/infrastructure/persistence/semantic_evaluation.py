"""Creator-scoped, conflict-safe human semantic label recording."""

from collections import Counter
from dataclasses import dataclass
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.models import (
    ContentItem,
    ContentMediaAsset,
    ContentRepresentation,
    ContentSemanticAnnotation,
    SemanticHumanLabel,
)
from app.content.semantic_annotations import SemanticAnnotationPayloadV1
from app.content.semantic_evaluation import (
    LABEL_SCHEMA_VERSION,
    BinaryEvaluation,
    HumanLabel,
    ProducerIdentity,
    SemanticPrediction,
    TopicFragmentation,
    evaluate_binary,
    topic_fragmentation,
)
from app.infrastructure.database import SessionLocal
from app.social.models import SocialAccount


class RecordSemanticHumanLabel:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = session_factory

    async def execute(self, *, creator_id: UUID, label: HumanLabel) -> SemanticHumanLabel:
        identity = uuid5(NAMESPACE_URL, f"semantic-human-label-v1:{label.fingerprint}")
        async with self._sessions() as session, session.begin():
            owner = await session.scalar(
                select(SocialAccount.creator_id)
                .join(ContentItem, ContentItem.social_account_id == SocialAccount.id)
                .join(ContentMediaAsset, ContentMediaAsset.content_item_id == ContentItem.id)
                .join(
                    ContentRepresentation,
                    ContentRepresentation.media_asset_id == ContentMediaAsset.id,
                )
                .where(ContentRepresentation.id == label.representation_id)
            )
            if owner != creator_id:
                raise ValueError("representation is absent or outside creator scope")
            if label.annotation_id is not None:
                annotation = await session.get(ContentSemanticAnnotation, label.annotation_id)
                if (
                    annotation is None
                    or annotation.representation_id != label.representation_id
                    or annotation.status != "completed"
                ):
                    raise ValueError("annotation does not belong to representation")
            await session.execute(
                insert(SemanticHumanLabel)
                .values(
                    id=identity,
                    fingerprint=label.fingerprint,
                    representation_id=label.representation_id,
                    annotation_id=label.annotation_id,
                    field=label.field,
                    label=label.label,
                    reviewer_id=label.reviewer_id,
                    notes=label.notes,
                    schema_version=LABEL_SCHEMA_VERSION,
                )
                .on_conflict_do_nothing(index_elements=["fingerprint"])
            )
            row = await session.get(SemanticHumanLabel, identity)
            from app.infrastructure.persistence.decision_refresh import (
                ensure_current_decision_refresh,
            )

            item_id = await session.scalar(
                select(ContentMediaAsset.content_item_id)
                .join(
                    ContentRepresentation,
                    ContentRepresentation.media_asset_id == ContentMediaAsset.id,
                )
                .where(ContentRepresentation.id == label.representation_id)
            )
            if item_id is not None:
                await ensure_current_decision_refresh(session, item_id, only_if_changed=True)
            assert row is not None
            return row


@dataclass(frozen=True)
class SemanticEvaluationReport:
    creator_id: UUID
    social_account_id: UUID
    human_label_count: int
    producer_counts: dict[ProducerIdentity, int]
    binary: tuple[BinaryEvaluation, ...]
    topics: tuple[TopicFragmentation, ...]
    topic_agreement_categories: dict[ProducerIdentity, dict[str, int]]


class SemanticEvaluationReads:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = session_factory

    async def report(
        self, *, creator_id: UUID, social_account_id: UUID
    ) -> SemanticEvaluationReport:
        async with self._sessions() as session:
            account = await session.get(SocialAccount, social_account_id)
            if account is None or account.creator_id != creator_id:
                raise ValueError("account is absent or outside creator scope")
            representations = tuple(
                (
                    await session.scalars(
                        select(ContentRepresentation.id)
                        .join(
                            ContentMediaAsset,
                            ContentRepresentation.media_asset_id == ContentMediaAsset.id,
                        )
                        .join(ContentItem, ContentMediaAsset.content_item_id == ContentItem.id)
                        .where(ContentItem.social_account_id == social_account_id)
                    )
                ).all()
            )
            labels = tuple(
                (
                    await session.scalars(
                        select(SemanticHumanLabel)
                        .where(SemanticHumanLabel.representation_id.in_(representations))
                        .order_by(SemanticHumanLabel.representation_id, SemanticHumanLabel.id)
                    )
                ).all()
            )
            annotations = tuple(
                (
                    await session.scalars(
                        select(ContentSemanticAnnotation)
                        .where(
                            ContentSemanticAnnotation.representation_id.in_(representations),
                            ContentSemanticAnnotation.status == "completed",
                        )
                        .order_by(
                            ContentSemanticAnnotation.representation_id,
                            ContentSemanticAnnotation.id,
                        )
                    )
                ).all()
            )
        human = tuple(
            HumanLabel(
                row.representation_id,
                row.field,
                row.label,
                row.reviewer_id,
                row.notes,
                row.annotation_id,
            )
            for row in labels
        )
        predictions: list[SemanticPrediction] = []
        producer_by_annotation: dict[UUID, ProducerIdentity] = {}
        for row in annotations:
            payload = SemanticAnnotationPayloadV1.model_validate(row.payload)
            producer: ProducerIdentity = (
                row.provider,
                row.model,
                row.runtime_version,
                row.config_version,
                row.prompt_template_version,
                row.annotation_schema_version,
            )
            producer_by_annotation[row.id] = producer
            predictions.append(
                SemanticPrediction(
                    row.representation_id,
                    producer,
                    payload.hook.present,
                    payload.call_to_action.present,
                    payload.primary_topic.text if payload.primary_topic else None,
                )
            )
        counts = Counter(row.producer for row in predictions)
        topic_categories: dict[ProducerIdentity, Counter[str]] = {}
        for label in human:
            if label.field == "primary_topic_agreement" and label.annotation_id is not None:
                label_producer = producer_by_annotation.get(label.annotation_id)
                if label_producer is not None:
                    topic_categories.setdefault(label_producer, Counter())[label.label] += 1
        return SemanticEvaluationReport(
            creator_id,
            social_account_id,
            len(human),
            dict(sorted(counts.items())),
            evaluate_binary(human, tuple(predictions)),
            topic_fragmentation(tuple(predictions)),
            {
                producer: dict(sorted(counts.items()))
                for producer, counts in sorted(topic_categories.items())
            },
        )
