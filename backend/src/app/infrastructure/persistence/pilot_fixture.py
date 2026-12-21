"""Explicit offline synthetic account/Generic Decision; no model or provider call."""

from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.decision.context import (
    CoverageEvidence,
    CreatorScope,
    EvidenceQualitySummary,
    RoutingStatus,
    SelectionLimit,
    SemanticValidationStatus,
    seal_context,
)
from app.decision.decision import (
    ContextBounds,
    DecisionOutputV1,
    DecisionStatus,
    GenericIdeaV1,
    Uncertainty,
    UncertaintyKind,
    validate_decision,
)
from app.decision.generate import output_bytes
from app.decision.wire import model_context_json
from app.identity.security import aware_now
from app.infrastructure.persistence.decisions import DecisionRow
from app.social.models import SocialAccount, SocialPlatform


async def seed_pilot_account(session: AsyncSession, creator_id: UUID) -> None:
    now, account_id = aware_now(), uuid4()
    empty = SelectionLimit(
        selected_count=0,
        eligible_count=0,
        omitted_count=0,
        selection_policy="temporary-synthetic-pilot-v1",
    )
    ctx = seal_context(
        decision_at=now,
        creator_scope=CreatorScope(
            creator_id=creator_id,
            social_account_id=account_id,
            provider="instagram",
            content_kind="short_video",
        ),
        creator_goal=None,
        creator_constraints=None,
        recent_content=(),
        performance_evidence=(),
        association_evidence=(),
        coverage_evidence=CoverageEvidence(
            content=empty,
            performance=empty,
            associations=empty,
            representations=0,
            semantic_annotations=0,
        ),
        evidence_quality=EvidenceQualitySummary(
            content_count=0,
            represented_count=0,
            semantic_count=0,
            performance_count=0,
            association_count=0,
            semantic_validation_status=SemanticValidationStatus.UNMEASURED,
            semantic_label_disagreement_count=0,
            semantic_producer=None,
            contradictory_associations=False,
            newest_evidence_at=None,
            oldest_evidence_at=None,
            newest_evidence_age_seconds=None,
            descriptive_only=False,
        ),
        exclusions=(),
        allowed_evidence_refs=(),
        allowed_success_measures=(),
        routing_status=RoutingStatus.GENERIC_ONLY,
    )
    result = DecisionOutputV1(
        context_fingerprint=ctx.context_fingerprint,
        status=DecisionStatus.GENERIC_IDEATION,
        context_bounds=ContextBounds(
            semantic_validation_status=SemanticValidationStatus.UNMEASURED,
            context_is_bounded=False,
            contradictory_associations=False,
        ),
        generic_idea=GenericIdeaV1(
            concept="explain_a_common_process", objective="inform", non_personalized=True
        ),
        observations=(),
        interpretations=(),
        uncertainties=(Uncertainty(kind=UncertaintyKind.LIMITED_EVIDENCE),),
        experiment_proposal=None,
        optional_content_brief=None,
        abstention_reason=None,
    )
    validate_decision(ctx, result)
    session.add(
        SocialAccount(
            id=account_id,
            creator_id=creator_id,
            platform=SocialPlatform.INSTAGRAM,
            external_account_id=f"synthetic-pilot-{account_id}",
            raw_payload={"synthetic_pilot": True},
            fetched_at=now,
        )
    )
    await session.flush()
    session.add(
        DecisionRow(
            decision_id=uuid4(),
            creator_id=creator_id,
            social_account_id=account_id,
            context_fingerprint=ctx.context_fingerprint,
            decision_schema_version=1,
            status=result.status.value,
            context_json=ctx.canonical_json().decode(),
            model_context_json=model_context_json(ctx),
            output_json=output_bytes(result).decode(),
            producer_json='{"provider":"offline-synthetic"}',
            generated_at=now,
            available_at=now,
            attempt_count=1,
        )
    )
