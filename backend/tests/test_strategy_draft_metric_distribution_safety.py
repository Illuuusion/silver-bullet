from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.analytics.strategic_signals import (
    StrategicSignal,
    StrategicSignalBand,
    StrategicSignalCategory,
    StrategicSignalCode,
)
from app.planning.strategy_drafts import (
    StrategyDraftInputUnavailableError,
    build_generation_request,
)
from app.planning.strategy_proposals import (
    CreatorStrategyProposal,
    StrategyProposalEvidence,
    StrategyProposalMetricEvidence,
    StrategyProposalSourceProfileEvidence,
)


def test_legacy_metric_change_cannot_enter_strategy_draft_request() -> None:
    source = StrategyProposalSourceProfileEvidence(
        id=UUID("eaafba1a-65da-4431-84c0-82b3b4551d30"),
        version=1,
        schema_version="6",
        created_at=datetime(2026, 9, 12, tzinfo=UTC),
    )
    proposal = CreatorStrategyProposal(
        id=UUID("be63f830-cb39-4513-a1d5-6c8a778bf727"),
        creator_id=UUID("a5e923f5-079e-4846-9f60-9cda84e30c51"),
        source_creator_profile_baseline_id=source.id,
        source_outcome_learning_id=None,
        hypothesis="Hypothesis",
        recommended_action="Action",
        created_at=source.created_at,
        evidence=StrategyProposalEvidence(
            schema_version="2",
            source_creator_profile_baseline=source,
            metrics=(
                StrategyProposalMetricEvidence(
                    metric_name="views",
                    first_value=Decimal("10000"),
                    first_observed_at=source.created_at,
                    latest_value=Decimal("80000"),
                    latest_observed_at=source.created_at,
                    absolute_change=Decimal("70000"),
                    contributing_content_count=2,
                    observation_count=3,
                ),
            ),
            strategic_signals=(
                StrategicSignal(
                    code=StrategicSignalCode.FEATURE_BASELINE_COVERAGE,
                    category=StrategicSignalCategory.EVIDENCE_COVERAGE,
                    band=StrategicSignalBand.STRONG,
                    value=Decimal("1"),
                    reference_count=2,
                    source_profile_id=source.id,
                    source_profile_version=source.version,
                ),
            ),
        ),
    )

    with pytest.raises(StrategyDraftInputUnavailableError):
        build_generation_request(proposal)
