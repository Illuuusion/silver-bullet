"""Exact Stage 9C/10 joins and atomic Stage 11 association persistence."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.content_performance_associations import (
    ASSOCIATION_POLICY_VERSION,
    ASSOCIATION_SCHEMA_VERSION,
    MINIMUM_ELIGIBLE_COHORT,
    AssociationAnalysisDefinitionV1,
    AssociationObservation,
    SemanticFeature,
    UnavailableAssociation,
    association_fingerprint,
    association_id,
    cohort_fingerprint,
    ordered_observations,
    summarize_groups,
)
from app.content.models import (
    ComparablePerformanceEvidence,
    ContentItem,
    ContentMediaAsset,
    ContentPerformanceAssociation,
    ContentPerformanceAssociationMember,
    ContentRepresentation,
    ContentSemanticAnnotation,
)
from app.content.semantic_annotations import SemanticAnnotationPayloadV1
from app.infrastructure.database import SessionLocal
from app.social.models import SocialAccount


def _feature_value(annotation: ContentSemanticAnnotation, feature: SemanticFeature) -> str | None:
    if annotation.status != "completed":
        return None
    payload = SemanticAnnotationPayloadV1.model_validate(annotation.payload)
    if feature == SemanticFeature.PRIMARY_TOPIC:
        return payload.primary_topic.text if payload.primary_topic is not None else None
    presence = payload.hook if feature == SemanticFeature.HOOK_PRESENT else payload.call_to_action
    return "true" if presence.present else "false"


class BuildContentPerformanceAssociation:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
        *,
        representation_ids: tuple[UUID, ...] | None = None,
        performance_ids: tuple[UUID, ...] | None = None,
    ) -> None:
        self._sessions = session_factory
        self._representation_ids = representation_ids
        self._performance_ids = performance_ids

    async def execute(
        self, definition: AssociationAnalysisDefinitionV1
    ) -> ContentPerformanceAssociation | UnavailableAssociation:
        producer = definition.semantic_producer
        async with self._sessions() as session:
            account = await session.get(SocialAccount, definition.social_account_id)
            if (
                account is None
                or account.creator_id != definition.creator_id
                or account.platform.value != definition.provider
            ):
                raise ValueError("social account is absent or outside analysis scope")
            rows = (
                await session.execute(
                    select(ContentItem, ContentRepresentation, ContentSemanticAnnotation)
                    .join(ContentMediaAsset, ContentMediaAsset.content_item_id == ContentItem.id)
                    .join(
                        ContentRepresentation,
                        ContentRepresentation.media_asset_id == ContentMediaAsset.id,
                    )
                    .join(
                        ContentSemanticAnnotation,
                        ContentSemanticAnnotation.representation_id == ContentRepresentation.id,
                    )
                    .where(
                        ContentRepresentation.id.in_(self._representation_ids)
                        if self._representation_ids is not None
                        else true(),
                        ContentItem.social_account_id == definition.social_account_id,
                        ContentItem.platform == definition.provider,
                        ContentItem.kind == definition.content_kind,
                        ContentItem.published_at.is_not(None),
                        ContentItem.published_at <= definition.analysis_cutoff_published_at,
                        ContentRepresentation.representation_version == 1,
                        ContentSemanticAnnotation.annotation_schema_version
                        == producer.annotation_schema_version,
                        ContentSemanticAnnotation.provider == producer.provider,
                        ContentSemanticAnnotation.model == producer.model,
                        ContentSemanticAnnotation.runtime_version == producer.runtime_version,
                        ContentSemanticAnnotation.prompt_template_version
                        == producer.prompt_template_version,
                        ContentSemanticAnnotation.config_version == producer.config_version,
                    )
                )
            ).all()
            # One exact annotation/representation per content. Newer compatible
            # representation wins; UUIDs resolve equal timestamps deterministically.
            candidates: dict[
                UUID, tuple[ContentItem, ContentRepresentation, ContentSemanticAnnotation]
            ] = {}
            for item, representation, annotation in rows:
                prior = candidates.get(item.id)
                if prior is None or (
                    representation.created_at,
                    representation.id,
                    annotation.id,
                ) > (prior[1].created_at, prior[1].id, prior[2].id):
                    candidates[item.id] = (item, representation, annotation)
            representation_ids = [representation.id for _, representation, _ in candidates.values()]
            evidence_rows: list[ComparablePerformanceEvidence] = []
            for start in range(0, len(representation_ids), 500):
                evidence_rows.extend(
                    (
                        await session.scalars(
                            select(ComparablePerformanceEvidence).where(
                                ComparablePerformanceEvidence.id.in_(self._performance_ids)
                                if self._performance_ids is not None
                                else true(),
                                ComparablePerformanceEvidence.representation_id.in_(
                                    representation_ids[start : start + 500]
                                ),
                                ComparablePerformanceEvidence.creator_id == definition.creator_id,
                                ComparablePerformanceEvidence.social_account_id
                                == definition.social_account_id,
                                ComparablePerformanceEvidence.provider == definition.provider,
                                ComparablePerformanceEvidence.content_kind
                                == definition.content_kind,
                                ComparablePerformanceEvidence.metric_name == definition.metric_name,
                                ComparablePerformanceEvidence.metric_unit == definition.metric_unit,
                                ComparablePerformanceEvidence.horizon == definition.horizon,
                                ComparablePerformanceEvidence.schema_version
                                == definition.performance_schema_version,
                                ComparablePerformanceEvidence.horizon_policy_version
                                == definition.horizon_policy_version,
                                ComparablePerformanceEvidence.comparison_policy_version
                                == definition.comparison_policy_version,
                                ComparablePerformanceEvidence.metric_formula_version
                                == definition.metric_formula_version,
                                ComparablePerformanceEvidence.is_frozen.is_(True),
                            )
                        )
                    ).all()
                )
            evidence_by_representation: dict[UUID, ComparablePerformanceEvidence] = {}
            for evidence in evidence_rows:
                assert evidence.representation_id is not None
                prior = evidence_by_representation.get(evidence.representation_id)
                if prior is None or (evidence.created_at, evidence.id) > (
                    prior.created_at,
                    prior.id,
                ):
                    evidence_by_representation[evidence.representation_id] = evidence

            observations: list[AssociationObservation] = []
            missing_feature = missing_performance = 0
            for item, representation, annotation in candidates.values():
                feature_value = _feature_value(annotation, definition.feature)
                if feature_value is None:
                    missing_feature += 1
                    continue
                evidence = evidence_by_representation.get(representation.id)
                if (
                    evidence is None
                    or evidence.target_content_item_id != item.id
                    or evidence.target_published_at != item.published_at
                    or evidence.ratio_to_median is None
                ):
                    missing_performance += 1
                    continue
                performance_value = Decimal(evidence.ratio_to_median)
                if not performance_value.is_finite() or performance_value < 0:
                    raise ValueError("invalid Stage 10 performance signal")
                assert item.published_at is not None
                observations.append(
                    AssociationObservation(
                        item.id,
                        item.published_at,
                        representation.id,
                        annotation.id,
                        evidence.id,
                        feature_value,
                        performance_value,
                    )
                )
        members = ordered_observations(observations)
        if len(members) < MINIMUM_ELIGIBLE_COHORT:
            return UnavailableAssociation(
                "insufficient_cohort",
                len(candidates),
                len(members),
                missing_feature,
                missing_performance,
            )
        try:
            summary, sparse_count = summarize_groups(definition.feature, members)
        except ValueError as error:
            if str(error) not in {
                "insufficient_group_size",
                "too_many_groups",
                "summary_too_large",
            }:
                raise
            return UnavailableAssociation(
                str(error), len(candidates), len(members), missing_feature, missing_performance
            )
        fingerprint = association_fingerprint(
            definition, members, len(candidates), missing_feature, missing_performance
        )
        identity = association_id(fingerprint)
        async with self._sessions() as session, session.begin():
            inserted = await session.scalar(
                insert(ContentPerformanceAssociation)
                .values(
                    id=identity,
                    fingerprint=fingerprint,
                    cohort_fingerprint=cohort_fingerprint(members),
                    creator_id=definition.creator_id,
                    social_account_id=definition.social_account_id,
                    provider=definition.provider,
                    content_kind=definition.content_kind,
                    feature=definition.feature.value,
                    metric_name=definition.metric_name,
                    metric_unit=definition.metric_unit,
                    horizon=definition.horizon,
                    performance_signal=definition.performance_signal.value,
                    analysis_cutoff_published_at=definition.analysis_cutoff_published_at,
                    schema_version=ASSOCIATION_SCHEMA_VERSION,
                    association_policy_version=ASSOCIATION_POLICY_VERSION,
                    definition=definition.canonical(),
                    summary=summary,
                    candidate_count=len(candidates),
                    eligible_count=len(members),
                    excluded_missing_feature=missing_feature,
                    excluded_missing_performance=missing_performance,
                    sparse_group_count=sparse_count,
                    member_count=len(members),
                )
                .on_conflict_do_nothing(constraint="content_performance_association_fingerprint")
                .returning(ContentPerformanceAssociation.id)
            )
            if inserted is not None:
                session.add_all(
                    [
                        ContentPerformanceAssociationMember(
                            association_id=identity,
                            ordinal=ordinal,
                            representation_id=member.representation_id,
                            annotation_id=member.annotation_id,
                            performance_evidence_id=member.performance_evidence_id,
                            content_item_id=member.content_item_id,
                            published_at=member.published_at,
                            feature_value=member.feature_value,
                            performance_value=member.performance_value,
                        )
                        for ordinal, member in enumerate(members)
                    ]
                )
                await session.flush()
                await session.execute(
                    update(ContentPerformanceAssociation)
                    .where(ContentPerformanceAssociation.id == identity)
                    .values(is_frozen=True)
                )
                from app.infrastructure.persistence.decision_refresh import (
                    ensure_account_decision_refresh,
                )

                await ensure_account_decision_refresh(
                    session, definition.social_account_id, only_if_changed=True
                )
            result = await session.get(ContentPerformanceAssociation, identity)
            assert result is not None and result.is_frozen
            return result


class ContentPerformanceAssociationReads:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = session_factory

    async def by_id(self, association_id: UUID) -> ContentPerformanceAssociation | None:
        async with self._sessions() as session:
            return await session.get(ContentPerformanceAssociation, association_id)

    async def members(
        self, association_id: UUID
    ) -> tuple[ContentPerformanceAssociationMember, ...]:
        async with self._sessions() as session:
            return tuple(
                (
                    await session.scalars(
                        select(ContentPerformanceAssociationMember)
                        .where(ContentPerformanceAssociationMember.association_id == association_id)
                        .order_by(ContentPerformanceAssociationMember.ordinal)
                    )
                ).all()
            )
