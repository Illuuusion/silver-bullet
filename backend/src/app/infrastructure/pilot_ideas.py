"""Explicit neutral ideation through the unchanged Decision grounding policy; no model."""

import json
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.decision.context import RoutingStatus
from app.decision.decision import Producer
from app.decision.generate import GenerateDecision
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.creator_decision_views import (
    CreatorDecisionConflict,
    GetCreatorDecisionView,
)
from app.infrastructure.persistence.decision_context import SqlAlchemyDecisionContextReadRepository
from app.infrastructure.persistence.decision_refresh import creator_serialization
from app.infrastructure.persistence.decisions import SqlAlchemyDecisionRepository


class NeutralIdeaProvider:
    producer = Producer(provider="deterministic", model="neutral-pilot-idea-v1", runtime="python")

    async def generate(self, context_json: str, repair_error: str | None = None) -> str:
        context: dict[str, Any] = json.loads(context_json)
        if context["routing_status"] != RoutingStatus.GENERIC_ONLY:
            raise ValueError("Neutral idea unavailable for this evidence routing")
        uncertainties = ["missing_evidence", "limited_evidence"]
        bounds = context["required_context_bounds"]
        if bounds["context_is_bounded"]:
            uncertainties.append("omitted_context")
        if bounds["contradictory_associations"]:
            uncertainties.append("contradiction")
        if bounds["semantic_validation_status"] == "unmeasured":
            uncertainties.append("semantic_unmeasured")
        return json.dumps(
            {
                "schema_version": 1,
                "context_fingerprint": context["context_fingerprint"],
                "status": "generic_ideation",
                "context_bounds": bounds,
                "generic_idea": {
                    "concept": "explain_a_common_process",
                    "objective": "inform",
                    "non_personalized": True,
                },
                "observations": [],
                "interpretations": [],
                "uncertainties": [{"kind": kind} for kind in uncertainties],
                "experiment_proposal": None,
                "optional_content_brief": None,
                "abstention_reason": None,
            }
        )


class PreparePilotIdea:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self.sessions = sessions
        self.contexts = SqlAlchemyDecisionContextReadRepository(sessions)
        self.decisions = SqlAlchemyDecisionRepository(sessions)
        self.views = GetCreatorDecisionView(sessions)

    async def execute(self, creator: UUID, account: UUID) -> None:
        async with creator_serialization(self.sessions, creator):
            now = await self.views.database_now()
            current = await self.views.current(creator, account, now)
            if current.decision is not None:
                return
            context = await self.contexts.read_context(
                creator_id=creator, social_account_id=account, decision_at=now
            )
            if context.routing_status != RoutingStatus.GENERIC_ONLY:
                raise CreatorDecisionConflict("A neutral idea is unavailable for this evidence")
            await GenerateDecision(NeutralIdeaProvider(), self.decisions)(context)
