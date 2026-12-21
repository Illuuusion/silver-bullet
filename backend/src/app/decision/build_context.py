"""Internal application entry point for current-decision context assembly."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.content.semantic_annotations import SemanticProducer
from app.decision.context import (
    CreatorConstraints,
    CreatorGoal,
    DecisionContextV1,
    EvidenceRef,
)


class DecisionContextReadRepository(Protocol):
    """Returns one closed context; infrastructure owns the short read session."""

    async def read_context(
        self,
        *,
        creator_id: UUID,
        social_account_id: UUID,
        decision_at: datetime,
        goal: CreatorGoal | None = None,
        constraints: CreatorConstraints | None = None,
        semantic_producer: SemanticProducer | None = None,
        required_evidence_refs: tuple[EvidenceRef, ...] = (),
    ) -> DecisionContextV1: ...


class BuildDecisionContext:
    def __init__(self, repository: DecisionContextReadRepository) -> None:
        self._repository = repository

    async def execute(
        self,
        *,
        creator_id: UUID,
        social_account_id: UUID,
        decision_at: datetime,
        goal: CreatorGoal | None = None,
        constraints: CreatorConstraints | None = None,
        semantic_producer: SemanticProducer | None = None,
        required_evidence_refs: tuple[EvidenceRef, ...] = (),
    ) -> DecisionContextV1:
        return await self._repository.read_context(
            creator_id=creator_id,
            social_account_id=social_account_id,
            decision_at=decision_at,
            goal=goal,
            constraints=constraints,
            semantic_producer=semantic_producer,
            required_evidence_refs=required_evidence_refs,
        )
