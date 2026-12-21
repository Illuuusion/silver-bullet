import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select

from app.analytics.strategic_signals import (
    StrategicSignal,
    StrategicSignalBand,
    StrategicSignalCategory,
    StrategicSignalCode,
)
from app.creators.models import Creator, CreatorProfileBaseline
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.strategy_draft_uow import SqlAlchemyStrategyDraftUnitOfWork
from app.infrastructure.persistence.strategy_drafts import SqlAlchemyStrategyDraftReadRepository
from app.planning.models import CreatorStrategyProposal
from app.planning.models import StrategyDraft as StrategyDraftModel
from app.planning.strategy_drafts import (
    STRATEGY_DRAFT_PROMPT_VERSION,
    GenerateStrategyDraft,
    StrategyDraftGenerationRequest,
    StrategyDraftGenerationResult,
    StrategyDraftInvalidEvidenceReferenceError,
    StrategyDraftOutputV2,
)
from app.planning.strategy_proposals import (
    StrategyProposalEvidence,
    StrategyProposalMetricDistributionEvidence,
    StrategyProposalSourceProfileEvidence,
)


def _requires_postgres() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")


def _output(reference: str = "metric:views") -> StrategyDraftOutputV2:
    return StrategyDraftOutputV2.model_validate(
        {
            "schema_version": "2",
            "summary": "Observed values support a bounded comparison.",
            "directions": [
                {
                    "title": "Compare openings",
                    "observation": (
                        "Observed views range from 10 to 12 across the selected content."
                    ),
                    "hypothesis": "Opening variation may be worth testing without causal proof.",
                    "evidence_refs": [reference],
                    "experiment": "Compare two openings while holding topic and format stable.",
                    "success_metrics": ["views"],
                    "uncertainty": "medium",
                }
            ],
        }
    )


class _Provider:
    def __init__(self, reference: str = "metric:views") -> None:
        self._reference = reference

    async def generate(
        self, request: StrategyDraftGenerationRequest
    ) -> StrategyDraftGenerationResult:
        return StrategyDraftGenerationResult(_output(self._reference), "fake", "fake-v2")


async def _create_proposal() -> tuple[UUID, UUID, UUID]:
    creator_id, foreign_id, baseline_id, proposal_id = uuid4(), uuid4(), uuid4(), uuid4()
    now = datetime.now(UTC)
    source = StrategyProposalSourceProfileEvidence(
        id=baseline_id, version=1, schema_version="7", created_at=now
    )
    signal = StrategicSignal(
        code=StrategicSignalCode.FEATURE_BASELINE_COVERAGE,
        category=StrategicSignalCategory.EVIDENCE_COVERAGE,
        band=StrategicSignalBand.STRONG,
        value=Decimal("1"),
        reference_count=1,
        source_profile_id=baseline_id,
        source_profile_version=1,
    )
    evidence = StrategyProposalEvidence(
        schema_version="2",
        source_creator_profile_baseline=source,
        metric_distributions=(
            StrategyProposalMetricDistributionEvidence(
                metric_name="views",
                minimum_value=Decimal("10"),
                median_value=Decimal("11"),
                maximum_value=Decimal("12"),
                earliest_observed_at=now,
                latest_observed_at=now,
                contributing_content_count=2,
                observation_count=3,
            ),
        ),
        strategic_signals=(signal,),
    )
    async with SessionLocal() as session:
        session.add_all(
            (
                Creator(id=creator_id, display_name="Draft creator"),
                Creator(id=foreign_id, display_name="Foreign creator"),
                CreatorProfileBaseline(
                    id=baseline_id,
                    creator_id=creator_id,
                    version=1,
                    schema_version="7",
                    evidence={
                        "schema_version": "7",
                        "metric_distributions": [
                            {
                                "metric_name": "views",
                                "minimum_value": "10",
                                "median_value": "11",
                                "maximum_value": "12",
                                "earliest_observed_at": now.isoformat(),
                                "latest_observed_at": now.isoformat(),
                                "contributing_content_count": 2,
                                "observation_count": 3,
                            }
                        ],
                    },
                ),
                CreatorStrategyProposal(
                    id=proposal_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    hypothesis="H",
                    recommended_action="A",
                    evidence=evidence.model_dump(mode="json"),
                ),
            )
        )
        await session.commit()
    return creator_id, foreign_id, proposal_id


async def _delete_creators(*creator_ids: UUID) -> None:
    async with SessionLocal() as session:
        await session.execute(delete(Creator).where(Creator.id.in_(creator_ids)))
        await session.commit()
    await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_generation_persists_versioned_v2_drafts_and_preserves_v1_history() -> None:
    _requires_postgres()
    creator_id, foreign_id, proposal_id = await _create_proposal()
    try:
        service = GenerateStrategyDraft(_Provider(), SqlAlchemyStrategyDraftUnitOfWork())
        first = await service.execute(creator_id, proposal_id)
        second = await service.execute(creator_id, proposal_id)

        assert (first.version, second.version) == (1, 2)
        assert first.output == _output()
        assert (second.model_provider, second.model_name) == ("fake", "fake-v2")
        assert (second.prompt_version, second.output_schema_version) == (
            STRATEGY_DRAFT_PROMPT_VERSION,
            "2",
        )

        async with SessionLocal() as session:
            session.add(
                StrategyDraftModel(
                    creator_id=creator_id,
                    strategy_proposal_id=proposal_id,
                    version=3,
                    model_provider="ollama",
                    model_name="qwen3:14b",
                    prompt_version="strategy-draft-v1",
                    output_schema_version="1",
                    output={
                        "schema_version": "1",
                        "summary": "Historical",
                        "directions": [
                            {
                                "title": "Historical",
                                "rationale": "Rationale",
                                "evidence_refs": ["metric:views"],
                                "proposed_actions": ["Action"],
                                "uncertainty": "high",
                            }
                        ],
                    },
                )
            )
            await session.commit()

        reader = SqlAlchemyStrategyDraftReadRepository()
        latest = await reader.get_latest_for_creator(creator_id, proposal_id)
        assert latest is not None and latest.version == 3
        assert latest.output.schema_version == "1"
        assert await reader.get_latest_for_creator(foreign_id, proposal_id) is None
    finally:
        await _delete_creators(creator_id, foreign_id)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_generation_serializes_versions_and_rejected_output_is_not_persisted(
) -> None:
    _requires_postgres()
    creator_id, foreign_id, proposal_id = await _create_proposal()
    try:
        first, second = await asyncio.gather(
            GenerateStrategyDraft(_Provider(), SqlAlchemyStrategyDraftUnitOfWork()).execute(
                creator_id, proposal_id
            ),
            GenerateStrategyDraft(_Provider(), SqlAlchemyStrategyDraftUnitOfWork()).execute(
                creator_id, proposal_id
            ),
        )
        assert {first.version, second.version} == {1, 2}

        with pytest.raises(StrategyDraftInvalidEvidenceReferenceError):
            await GenerateStrategyDraft(
                _Provider("invented"), SqlAlchemyStrategyDraftUnitOfWork()
            ).execute(creator_id, proposal_id)

        async with SessionLocal() as session:
            versions = list(
                await session.scalars(
                    select(StrategyDraftModel.version)
                    .where(StrategyDraftModel.strategy_proposal_id == proposal_id)
                    .order_by(StrategyDraftModel.version)
                )
            )
        assert versions == [1, 2]
    finally:
        await _delete_creators(creator_id, foreign_id)
