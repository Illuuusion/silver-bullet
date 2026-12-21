"""SQLAlchemy persistence for immutable creator strategy proposals."""

from typing import cast
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.creator_feature_performance_patterns import CreatorFeaturePerformancePatterns
from app.analytics.creator_profile_baselines import (
    CreatorProfileBaseline as ProfileBaselineEvidence,
)
from app.analytics.strategic_signals import StrategicSignal, StrategicSignalBuilder
from app.creators.models import CreatorFeaturePerformancePattern, CreatorProfileBaseline
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.content_brief_outcome_snapshots import snapshot_from_model
from app.infrastructure.persistence.creator_feature_performance_patterns import artifact_from_model
from app.planning.content_brief_outcome_learnings import (
    ContentBriefOutcomeLearning as OutcomeLearning,
)
from app.planning.models import ContentBrief as ContentBriefModel
from app.planning.models import ContentBriefOutcomeLearning as OutcomeLearningModel
from app.planning.models import ContentBriefOutcomeSnapshot as SnapshotModel
from app.planning.models import ContentBriefStatus
from app.planning.models import CreatorStrategyProposal as ProposalModel
from app.planning.strategy_proposals import (
    CreateCreatorStrategyProposalInput,
    CreatorStrategyProposal,
    CreatorStrategyProposalDetail,
    CreatorStrategyProposalSourceProfileBaseline,
    StrategyProposalContentBrief,
    StrategyProposalEvidence,
    StrategyProposalOutcomeSnapshot,
)


class SqlAlchemyCreatorStrategyProposalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self, creator_id: UUID, data: CreateCreatorStrategyProposalInput
    ) -> CreatorStrategyProposal | None:
        baseline = await self._session.scalar(
            select(CreatorProfileBaseline).where(
                CreatorProfileBaseline.id == data.source_creator_profile_baseline_id,
                CreatorProfileBaseline.creator_id == creator_id,
            )
        )
        if baseline is None:
            return None
        if data.source_outcome_learning_id is not None:
            learning = await self._session.scalar(
                select(OutcomeLearningModel.id).where(
                    OutcomeLearningModel.id == data.source_outcome_learning_id,
                    OutcomeLearningModel.creator_id == creator_id,
                )
            )
            if learning is None:
                return None
        latest_feature_performance_patterns = await self._session.scalar(
            select(CreatorFeaturePerformancePattern)
            .where(CreatorFeaturePerformancePattern.creator_id == creator_id)
            .order_by(CreatorFeaturePerformancePattern.version.desc())
            .limit(1)
        )
        model = ProposalModel(
            creator_id=creator_id,
            evidence=_proposal_evidence_payload(
                proposal_evidence_from_profile(
                    _profile_baseline_evidence(baseline),
                    (
                        None
                        if latest_feature_performance_patterns is None
                        else artifact_from_model(latest_feature_performance_patterns)
                    ),
                )
            ),
            **data.__dict__,
        )
        self._session.add(model)
        await self._session.flush()
        return _proposal(model)

    async def list_for_creator(
        self, creator_id: UUID, limit: int
    ) -> tuple[CreatorStrategyProposal, ...]:
        rows = list(
            await self._session.scalars(
                select(ProposalModel)
                .where(ProposalModel.creator_id == creator_id)
                .order_by(ProposalModel.created_at.desc(), ProposalModel.id.desc())
                .limit(limit)
            )
        )
        return tuple(_proposal(row) for row in rows)


class SqlAlchemyCreatorStrategyProposalReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def list_for_creator(
        self, creator_id: UUID, limit: int
    ) -> tuple[CreatorStrategyProposal, ...]:
        async with self._session_factory() as session:
            return await SqlAlchemyCreatorStrategyProposalRepository(session).list_for_creator(
                creator_id, limit
            )


class SqlAlchemyCreatorStrategyProposalDetailReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def get_for_creator(
        self, creator_id: UUID, strategy_proposal_id: UUID
    ) -> CreatorStrategyProposalDetail | None:
        async with self._session_factory() as session:
            proposal = await session.scalar(
                select(ProposalModel).where(
                    ProposalModel.id == strategy_proposal_id,
                    ProposalModel.creator_id == creator_id,
                )
            )
            if proposal is None:
                return None
            baseline = await session.scalar(
                select(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.id == proposal.source_creator_profile_baseline_id,
                    CreatorProfileBaseline.creator_id == creator_id,
                )
            )
            if baseline is None:
                return None
            learning = None
            if proposal.source_outcome_learning_id is not None:
                learning = await session.scalar(
                    select(OutcomeLearningModel).where(
                        OutcomeLearningModel.id == proposal.source_outcome_learning_id,
                        OutcomeLearningModel.creator_id == creator_id,
                    )
                )
                if learning is None:
                    return None
            return CreatorStrategyProposalDetail(
                strategy_proposal=_proposal(proposal),
                source_creator_profile_baseline=CreatorStrategyProposalSourceProfileBaseline(
                    id=baseline.id,
                    version=baseline.version,
                    schema_version=baseline.schema_version,
                    created_at=baseline.created_at,
                ),
                source_outcome_learning=None if learning is None else _learning(learning),
            )


class SqlAlchemyStrategyProposalContentBriefReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def list_for_creator(
        self,
        creator_id: UUID,
        strategy_proposal_id: UUID,
        limit: int,
    ) -> tuple[StrategyProposalContentBrief, ...] | None:
        async with self._session_factory() as session:
            proposal_id = await session.scalar(
                select(ProposalModel.id).where(
                    ProposalModel.id == strategy_proposal_id,
                    ProposalModel.creator_id == creator_id,
                )
            )
            if proposal_id is None:
                return None
            rows = list(
                await session.scalars(
                    select(ContentBriefModel)
                    .where(
                        ContentBriefModel.creator_id == creator_id,
                        ContentBriefModel.source_strategy_proposal_id == proposal_id,
                    )
                    .order_by(ContentBriefModel.created_at.desc(), ContentBriefModel.id.desc())
                    .limit(limit)
                )
            )
            return tuple(_content_brief(row) for row in rows)


class SqlAlchemyStrategyProposalOutcomeSnapshotReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def list_for_creator(
        self, creator_id: UUID, strategy_proposal_id: UUID, limit: int
    ) -> tuple[StrategyProposalOutcomeSnapshot, ...] | None:
        async with self._session_factory() as session:
            proposal_id = await session.scalar(
                select(ProposalModel.id).where(
                    ProposalModel.id == strategy_proposal_id,
                    ProposalModel.creator_id == creator_id,
                )
            )
            if proposal_id is None:
                return None
            latest_version = (
                select(func.max(SnapshotModel.version))
                .where(SnapshotModel.content_brief_id == ContentBriefModel.id)
                .correlate(ContentBriefModel)
                .scalar_subquery()
            )
            rows = list(
                await session.execute(
                    select(ContentBriefModel, SnapshotModel)
                    .join(SnapshotModel, SnapshotModel.content_brief_id == ContentBriefModel.id)
                    .where(
                        ContentBriefModel.creator_id == creator_id,
                        ContentBriefModel.source_strategy_proposal_id == proposal_id,
                        ContentBriefModel.status == ContentBriefStatus.PUBLISHED.value,
                        ContentBriefModel.published_content_item_id.is_not(None),
                        SnapshotModel.creator_id == creator_id,
                        SnapshotModel.published_content_item_id
                        == ContentBriefModel.published_content_item_id,
                        SnapshotModel.version == latest_version,
                    )
                    .order_by(ContentBriefModel.created_at.desc(), ContentBriefModel.id.desc())
                    .limit(limit)
                )
            )
            return tuple(
                StrategyProposalOutcomeSnapshot(
                    content_brief_id=brief.id,
                    snapshot=snapshot_from_model(snapshot),
                )
                for brief, snapshot in rows
            )


def proposal_from_model(model: ProposalModel) -> CreatorStrategyProposal:
    return CreatorStrategyProposal(
        id=model.id,
        creator_id=model.creator_id,
        source_creator_profile_baseline_id=model.source_creator_profile_baseline_id,
        source_outcome_learning_id=model.source_outcome_learning_id,
        hypothesis=model.hypothesis,
        recommended_action=model.recommended_action,
        evidence=(
            None
            if model.evidence is None
            else StrategyProposalEvidence.model_validate(model.evidence)
        ),
        created_at=model.created_at,
    )


_proposal = proposal_from_model


def proposal_evidence_from_profile(
    baseline: ProfileBaselineEvidence,
    feature_performance_patterns: CreatorFeaturePerformancePatterns | None = None,
) -> StrategyProposalEvidence:
    """Whitelist immutable, profile-level provenance without retaining the raw profile JSON."""

    profile_evidence = baseline.evidence
    return StrategyProposalEvidence.model_validate(
        {
            "schema_version": "2",
            "source_creator_profile_baseline": {
                "id": str(baseline.id),
                "version": baseline.version,
                "schema_version": baseline.schema_version,
                "created_at": baseline.created_at.isoformat(),
            },
            "metric_distributions": _metric_distributions_for_planning(baseline),
            "content_feature_evidence": profile_evidence.get("content_feature_evidence"),
            "content_understanding_evidence": profile_evidence.get(
                "content_understanding_evidence"
            ),
            "outcome_learning_evidence": profile_evidence.get("outcome_learning_evidence"),
            "strategic_signals": [
                _signal_payload(signal)
                for signal in _strategic_signals(baseline, feature_performance_patterns)
            ],
        }
    )


def _metric_distributions_for_planning(baseline: ProfileBaselineEvidence) -> object:
    """Project only the creator metric representation safe for new planning evidence."""

    if _schema_version_number(baseline.schema_version) < 7:
        return []
    return baseline.evidence.get("metric_distributions", [])


def _schema_version_number(schema_version: str) -> int:
    try:
        return int(schema_version)
    except ValueError:
        return 0


def _signal_payload(signal: StrategicSignal) -> dict[str, object]:
    payload = signal.model_dump(mode="json")
    if payload.get("feature_performance") is None:
        payload.pop("feature_performance")
    return payload


def _proposal_evidence_payload(evidence: StrategyProposalEvidence) -> dict[str, object]:
    payload = evidence.model_dump(mode="json")
    signals = cast(list[dict[str, object]], payload["strategic_signals"])
    for signal in signals:
        if signal.get("feature_performance") is None:
            signal.pop("feature_performance")
    return payload


def _strategic_signals(
    baseline: ProfileBaselineEvidence,
    feature_performance_patterns: CreatorFeaturePerformancePatterns | None = None,
) -> tuple[StrategicSignal, ...]:
    return StrategicSignalBuilder().build(
        baseline,
        feature_performance_patterns,
    )


def _profile_baseline_evidence(baseline: CreatorProfileBaseline) -> ProfileBaselineEvidence:
    return ProfileBaselineEvidence(
        id=baseline.id,
        creator_id=baseline.creator_id,
        version=baseline.version,
        schema_version=baseline.schema_version,
        evidence=baseline.evidence,
        created_at=baseline.created_at,
    )


def _learning(model: OutcomeLearningModel) -> OutcomeLearning:
    return OutcomeLearning(
        id=model.id,
        creator_id=model.creator_id,
        content_brief_id=model.content_brief_id,
        outcome_snapshot_id=model.outcome_snapshot_id,
        what_worked=model.what_worked,
        what_to_change=model.what_to_change,
        created_at=model.created_at,
    )


def _content_brief(model: ContentBriefModel) -> StrategyProposalContentBrief:
    assert model.source_strategy_proposal_id is not None
    assert model.source_creator_profile_baseline_id is not None
    return StrategyProposalContentBrief(
        id=model.id,
        status=model.status,
        source_creator_profile_baseline_id=model.source_creator_profile_baseline_id,
        source_outcome_learning_id=model.source_outcome_learning_id,
        source_strategy_proposal_id=model.source_strategy_proposal_id,
        published_content_item_id=model.published_content_item_id,
        created_at=model.created_at,
    )
