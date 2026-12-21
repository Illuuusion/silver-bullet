from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from types import TracebackType
from typing import cast
from uuid import UUID, uuid4

import pytest

from app.analytics.strategic_signals import (
    StrategicSignal,
    StrategicSignalBand,
    StrategicSignalCategory,
    StrategicSignalCode,
    StrategicSignalEvidenceTier,
    StrategicSignalFeaturePerformanceEvidence,
)
from app.planning.strategy_drafts import (
    STRATEGY_DRAFT_PROMPT_VERSION,
    GenerateStrategyDraft,
    StrategyDraft,
    StrategyDraftEvidenceItem,
    StrategyDraftEvidenceRole,
    StrategyDraftGenerationRequest,
    StrategyDraftGenerationResult,
    StrategyDraftInvalidEvidenceReferenceError,
    StrategyDraftInvalidSuccessMetricError,
    StrategyDraftOutputV2,
    StrategyDraftPolicyViolationError,
    build_generation_request,
    validate_evidence_references,
)
from app.planning.strategy_proposals import (
    CreatorStrategyProposal,
    StrategyProposalEvidence,
    StrategyProposalMetricDistributionEvidence,
    StrategyProposalMetricEvidence,
    StrategyProposalSourceProfileEvidence,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
PROPOSAL_ID = UUID("be63f830-cb39-4513-a1d5-6c8a778bf727")
NOW = datetime(2026, 9, 12, tzinfo=UTC)
RELATIONSHIP_REFERENCE = (
    "signal:feature_performance_association:00000000-0000-0000-0000-000000000001:1:duration"
)


def proposal() -> CreatorStrategyProposal:
    source = StrategyProposalSourceProfileEvidence(
        id=uuid4(), version=1, schema_version="7", created_at=NOW
    )
    signal = StrategicSignal(
        code=StrategicSignalCode.FEATURE_BASELINE_COVERAGE,
        category=StrategicSignalCategory.EVIDENCE_COVERAGE,
        band=StrategicSignalBand.STRONG,
        value=Decimal("1"),
        reference_count=2,
        source_profile_id=source.id,
        source_profile_version=1,
    )
    return CreatorStrategyProposal(
        PROPOSAL_ID,
        CREATOR_ID,
        source.id,
        None,
        "Hypothesis",
        "Action",
        NOW,
        StrategyProposalEvidence(
            schema_version="2",
            source_creator_profile_baseline=source,
            metrics=(
                StrategyProposalMetricEvidence(
                    metric_name="views",
                    first_value=Decimal("10"),
                    first_observed_at=NOW,
                    latest_value=Decimal("12"),
                    latest_observed_at=NOW,
                    absolute_change=Decimal("2"),
                    contributing_content_count=1,
                    observation_count=2,
                ),
            ),
            metric_distributions=(
                StrategyProposalMetricDistributionEvidence(
                    metric_name="views",
                    minimum_value=Decimal("10"),
                    median_value=Decimal("11"),
                    maximum_value=Decimal("12"),
                    earliest_observed_at=NOW,
                    latest_observed_at=NOW,
                    contributing_content_count=1,
                    observation_count=2,
                ),
            ),
            strategic_signals=(signal,),
        ),
    )


def _feature_performance_signal(source_profile_id: UUID) -> StrategicSignal:
    return StrategicSignal(
        code=StrategicSignalCode.FEATURE_PERFORMANCE_ASSOCIATION,
        category=StrategicSignalCategory.CONTENT_PERFORMANCE_RELATIONSHIP,
        band=None,
        value=Decimal("-0.2"),
        reference_count=4,
        source_profile_id=source_profile_id,
        source_profile_version=1,
        feature_performance=StrategicSignalFeaturePerformanceEvidence(
            feature_name="duration_ms",
            grouping="median_split",
            feature_median=Decimal("1000"),
            performance_metric="reach",
            group_a_label="lower_than_median",
            group_a_count=2,
            group_a_median_performance=Decimal("100"),
            group_b_label="at_or_above_median",
            group_b_count=2,
            group_b_median_performance=Decimal("80"),
            absolute_difference=Decimal("-20"),
            relative_difference=Decimal("-0.2"),
            direction="group_a_higher",
            evidence_tier=StrategicSignalEvidenceTier.LIMITED,
            source_pattern_artifact_id=UUID(int=1),
            source_pattern_artifact_version=1,
            source_pattern_schema_version="1",
            source_pattern_key="duration_ms:reach:lower_than_median:at_or_above_median",
            source_group_a_content_item_ids=(UUID(int=2), UUID(int=3)),
            source_group_b_content_item_ids=(UUID(int=4), UUID(int=5)),
        ),
    )


def _relationship_signal(
    source_profile_id: UUID,
    *,
    feature_name: str,
    performance_metric: str,
    artifact_id: UUID,
    source_pattern_key: str,
    group_a_ids: tuple[UUID, ...] = (UUID(int=2), UUID(int=3)),
    group_b_ids: tuple[UUID, ...] = (UUID(int=4), UUID(int=5)),
) -> StrategicSignal:
    signal = _feature_performance_signal(source_profile_id)
    assert signal.feature_performance is not None
    relationship = signal.feature_performance.model_copy(
        update={
            "feature_name": feature_name,
            "performance_metric": performance_metric,
            "source_pattern_artifact_id": artifact_id,
            "source_pattern_key": source_pattern_key,
            "source_group_a_content_item_ids": group_a_ids,
            "source_group_b_content_item_ids": group_b_ids,
        }
    )
    return signal.model_copy(update={"feature_performance": relationship})


def _proposal_with_relationships(*signals: StrategicSignal) -> CreatorStrategyProposal:
    base = proposal()
    assert base.evidence is not None
    return replace(
        base,
        evidence=base.evidence.model_copy(
            update={"strategic_signals": (*base.evidence.strategic_signals, *signals)}
        ),
    )


def _relationship_request(feature_name: str) -> StrategyDraftGenerationRequest:
    base = build_generation_request(proposal())
    return StrategyDraftGenerationRequest(
        base.strategy_proposal_id,
        (
            base.evidence[0],
            StrategyDraftEvidenceItem(
                RELATIONSHIP_REFERENCE,
                {
                    "feature_performance": {
                        "feature_name": feature_name,
                        "performance_metric": "views",
                    }
                },
                StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP,
            ),
        ),
        base.success_metrics,
    )


def _relationship_output(
    experiment: str,
    evidence_refs: tuple[str, ...] = ("metric:views", RELATIONSHIP_REFERENCE),
    observation: str = "An observed creator-specific association is available.",
    hypothesis: str = "The variants may differ in observed performance.",
) -> StrategyDraftOutputV2:
    return StrategyDraftOutputV2.model_validate(
        {
            "schema_version": "2",
            "summary": "Observed creator-specific patterns are available.",
            "directions": [
                {
                    "title": "Compare observed content variants",
                    "observation": observation,
                    "hypothesis": hypothesis,
                    "evidence_refs": evidence_refs,
                    "experiment": experiment,
                    "success_metrics": ["views"],
                    "uncertainty": "high",
                }
            ],
        }
    )


def _relationship_feature_name(item: StrategyDraftEvidenceItem) -> str:
    fact = cast(dict[str, dict[str, str]], item.fact)
    return fact["feature_performance"]["feature_name"]


class Repository:
    def __init__(self) -> None:
        self.created: list[StrategyDraft] = []

    async def get_proposal_for_generation(self, creator_id: UUID, strategy_proposal_id: UUID):
        return (
            proposal() if (creator_id, strategy_proposal_id) == (CREATOR_ID, PROPOSAL_ID) else None
        )

    async def create(
        self, creator_id: UUID, strategy_proposal_id: UUID, result: StrategyDraftGenerationResult
    ) -> StrategyDraft:
        draft = StrategyDraft(
            uuid4(),
            creator_id,
            strategy_proposal_id,
            len(self.created) + 1,
            result.model_provider,
            result.model_name,
            STRATEGY_DRAFT_PROMPT_VERSION,
            "2",
            result.output,
            NOW,
        )
        self.created.append(draft)
        return draft


class Uow:
    def __init__(self) -> None:
        self.strategy_drafts = Repository()
        self.commits = 0
        self.active = False
        self.entries = 0

    async def __aenter__(self):
        self.active = True
        self.entries += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ):
        self.active = False
        return None

    async def commit(self):
        self.commits += 1


class Provider:
    def __init__(self, reference: str = "metric:views", unit_of_work: Uow | None = None) -> None:
        self.request: StrategyDraftGenerationRequest | None = None
        self.reference = reference
        self.unit_of_work = unit_of_work

    async def generate(
        self, request: StrategyDraftGenerationRequest
    ) -> StrategyDraftGenerationResult:
        if self.unit_of_work is not None:
            assert not self.unit_of_work.active
        self.request = request
        return StrategyDraftGenerationResult(
            StrategyDraftOutputV2.model_validate(
                {
                    "schema_version": "2",
                    "summary": "Summary",
                    "directions": [
                        {
                            "title": "Direction",
                            "observation": "The supplied signal is available.",
                            "hypothesis": (
                                "This may be worth testing without establishing causality."
                            ),
                            "evidence_refs": [self.reference],
                            "experiment": (
                                "Compare two opening variants while holding topic stable."
                            ),
                            "success_metrics": ["views"],
                            "uncertainty": "medium",
                        }
                    ],
                }
            ),
            "fake",
            "model",
        )


@pytest.mark.asyncio
async def test_generation_uses_only_safe_evidence_validates_citations_and_versions() -> None:
    uow = Uow()
    provider = Provider(unit_of_work=uow)
    service = GenerateStrategyDraft(provider, uow)
    first = await service.execute(CREATOR_ID, PROPOSAL_ID)
    second = await service.execute(CREATOR_ID, PROPOSAL_ID)
    assert provider.request is not None
    assert [item.ref for item in provider.request.evidence] == [
        "metric:views",
        "signal:feature_baseline_coverage",
    ]
    assert provider.request.success_metrics == ("views",)
    assert (first.version, second.version, uow.commits, uow.entries) == (1, 2, 2, 4)
    assert "reasoning" not in first.output.model_dump()


@pytest.mark.asyncio
async def test_unknown_evidence_reference_fails_without_commit() -> None:
    uow = Uow()
    with pytest.raises(StrategyDraftInvalidEvidenceReferenceError):
        await GenerateStrategyDraft(Provider("invented"), uow).execute(CREATOR_ID, PROPOSAL_ID)
    assert (uow.commits, uow.strategy_drafts.created) == (0, [])


@pytest.mark.asyncio
async def test_unknown_success_metric_fails_without_commit() -> None:
    class InvalidMetricProvider(Provider):
        async def generate(
            self, request: StrategyDraftGenerationRequest
        ) -> StrategyDraftGenerationResult:
            result = await super().generate(request)
            return StrategyDraftGenerationResult(
                result.output.model_copy(
                    update={
                        "directions": (
                            result.output.directions[0].model_copy(
                                update={"success_metrics": ("invented",)}
                            ),
                        )
                    }
                ),
                result.model_provider,
                result.model_name,
            )

    uow = Uow()
    with pytest.raises(StrategyDraftInvalidSuccessMetricError):
        await GenerateStrategyDraft(InvalidMetricProvider(), uow).execute(CREATOR_ID, PROPOSAL_ID)
    assert (uow.commits, uow.strategy_drafts.created) == (0, [])


def test_structural_guard_rejects_qualitative_and_directional_claims() -> None:
    request = build_generation_request(proposal())
    for value in ("This shows limited transcript complexity.", "Increase transcript complexity."):
        direction = {
            "title": "Test transcript structure",
            "observation": value,
            "hypothesis": "Structure may be worth testing without causal proof.",
            "evidence_refs": ["metric:views"],
            "experiment": "Compare shorter and longer transcript structures.",
            "success_metrics": ["views"],
            "uncertainty": "high",
        }
        with pytest.raises(StrategyDraftPolicyViolationError):
            validate_evidence_references(
                StrategyDraftOutputV2.model_validate(
                    {"schema_version": "2", "summary": "Summary.", "directions": [direction]}
                ),
                request,
            )


def test_structural_guard_accepts_factual_and_comparative_output() -> None:
    request = build_generation_request(proposal())
    validate_evidence_references(
        StrategyDraftOutputV2.model_validate(
            {
                "schema_version": "2",
                "summary": "Median transcript token count is 15.",
                "directions": [
                    {
                        "title": "Test transcript-structure variation",
                        "observation": "Median transcript token count is 15.",
                        "hypothesis": "Performance may vary with transcript structure.",
                        "evidence_refs": ["metric:views"],
                        "experiment": "Compare shorter and longer transcript structures.",
                        "success_metrics": ["views"],
                        "uncertainty": "high",
                    }
                ],
            }
        ),
        request,
    )


def test_evidence_roles_and_role_aware_experiment_matrix() -> None:
    request = build_generation_request(proposal())
    assert {item.role for item in request.evidence} == {
        StrategyDraftEvidenceRole.PERFORMANCE_OUTCOME,
        StrategyDraftEvidenceRole.EVIDENCE_COVERAGE,
    }
    structural = StrategyDraftEvidenceItem(
        "signal:median_transcript_token_count", {}, StrategyDraftEvidenceRole.CONTENT_STRUCTURE
    )
    learning = StrategyDraftEvidenceItem(
        "signal:outcome_learning_availability", {}, StrategyDraftEvidenceRole.LEARNING_AVAILABILITY
    )
    comparative = StrategyDraftOutputV2.model_validate(
        {
            "schema_version": "2",
            "summary": "Summary.",
            "directions": [
                {
                    "title": "Compare transcript variants",
                    "observation": "Median transcript token count is 15.",
                    "hypothesis": "Structure may vary with outcomes.",
                    "evidence_refs": [structural.ref, "metric:views"],
                    "experiment": "Compare a lower-token variant with a higher-token variant.",
                    "success_metrics": ["views"],
                    "uncertainty": "high",
                }
            ],
        }
    )
    role_request = request.__class__(
        request.strategy_proposal_id,
        (request.evidence[0], structural, learning),
        request.success_metrics,
    )
    validate_evidence_references(comparative, role_request)
    for experiment in (
        "Increase the number of lines or tokens.",
        "Increase the number of observations or kinds.",
        "Reduce transcript length.",
        "Add more visual diversity.",
    ):
        invalid = comparative.model_copy(
            update={
                "directions": (
                    comparative.directions[0].model_copy(update={"experiment": experiment}),
                )
            }
        )
        with pytest.raises(StrategyDraftPolicyViolationError):
            validate_evidence_references(invalid, role_request)
    coverage_only = comparative.model_copy(
        update={
            "directions": (
                comparative.directions[0].model_copy(
                    update={"evidence_refs": ("signal:feature_baseline_coverage",)}
                ),
            )
        }
    )
    with pytest.raises(StrategyDraftPolicyViolationError):
        validate_evidence_references(coverage_only, request)


def test_outcome_learning_role_does_not_trigger_structural_rules() -> None:
    request = build_generation_request(proposal())
    outcome = StrategyDraftEvidenceItem(
        "outcome_learning_evidence", {}, StrategyDraftEvidenceRole.OUTCOME_LEARNING
    )
    output = StrategyDraftOutputV2.model_validate(
        {
            "schema_version": "2",
            "summary": "Summary.",
            "directions": [
                {
                    "title": "Test prior creator learning",
                    "observation": "A creator learning is available.",
                    "hypothesis": "The prior learning may inform a bounded test.",
                    "evidence_refs": ["metric:views", outcome.ref],
                    "experiment": "Test the creator-described opening pattern.",
                    "success_metrics": ["views"],
                    "uncertainty": "medium",
                }
            ],
        }
    )
    learning_request = request.__class__(
        request.strategy_proposal_id, (request.evidence[0], outcome), request.success_metrics
    )
    validate_evidence_references(output, learning_request)
    structural = StrategyDraftEvidenceItem(
        "signal:median_transcript_line_count", {}, StrategyDraftEvidenceRole.CONTENT_STRUCTURE
    )
    directional = output.model_copy(
        update={
            "directions": (
                output.directions[0].model_copy(
                    update={
                        "evidence_refs": ("metric:views", outcome.ref, structural.ref),
                        "experiment": "Increase the number of transcript lines.",
                    }
                ),
            )
        }
    )
    with pytest.raises(StrategyDraftPolicyViolationError) as error:
        validate_evidence_references(
            directional,
            request.__class__(
                request.strategy_proposal_id,
                (request.evidence[0], outcome, structural),
                request.success_metrics,
            ),
        )
    assert error.value.rule_code == "structural_directional_preference"


@pytest.mark.parametrize(
    ("experiment", "rule", "coverage_ref"),
    (
        (
            "Compare performance outcomes on content items with higher versus lower transcript "
            "evidence coverage.",
            "coverage_used_as_experiment_variable",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Compare performance outcomes on content items with higher versus lower transcript "
            "coverage.",
            "coverage_used_as_experiment_variable",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Compare content with higher versus lower transcript coverage.",
            "coverage_used_as_experiment_variable",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Compare high versus low transcript coverage.",
            "coverage_used_as_experiment_variable",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Compare performance outcomes on content items with higher versus lower visual "
            "evidence "
            "coverage.",
            "coverage_used_as_experiment_variable",
            "signal:visual_evidence_coverage",
        ),
        (
            "Compare performance outcomes on content items with higher versus lower visual "
            "coverage.",
            "coverage_used_as_experiment_variable",
            "signal:visual_evidence_coverage",
        ),
        (
            "Compare performance outcomes for higher and lower visual coverage.",
            "coverage_used_as_experiment_variable",
            "signal:visual_evidence_coverage",
        ),
        (
            "Compare high versus low visual coverage.",
            "coverage_used_as_experiment_variable",
            "signal:visual_evidence_coverage",
        ),
        (
            "Compare more versus less visual evidence coverage.",
            "coverage_used_as_experiment_variable",
            "signal:visual_evidence_coverage",
        ),
        (
            "Compare performance outcomes on content items with higher versus lower feature "
            "coverage.",
            "coverage_used_as_experiment_variable",
            "signal:feature_baseline_coverage",
        ),
        (
            "Compare performance outcomes on content items with higher versus lower feature "
            "baseline coverage.",
            "coverage_used_as_experiment_variable",
            "signal:feature_baseline_coverage",
        ),
        (
            "Compare high versus low feature coverage.",
            "coverage_used_as_experiment_variable",
            "signal:feature_baseline_coverage",
        ),
        (
            "Compare performance outcomes on content with high versus low feature coverage.",
            "coverage_used_as_experiment_variable",
            "signal:feature_baseline_coverage",
        ),
        (
            "Compare high versus low overall feature coverage.",
            "coverage_used_as_experiment_variable",
            "signal:feature_baseline_coverage",
        ),
        (
            "Compare higher versus lower current transcript coverage.",
            "coverage_used_as_experiment_variable",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Compare more versus less observed visual coverage.",
            "coverage_used_as_experiment_variable",
            "signal:visual_evidence_coverage",
        ),
        (
            "Increase transcript coverage.",
            "coverage_used_as_experiment_variable",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Increase overall feature coverage.",
            "coverage_used_as_experiment_variable",
            "signal:feature_baseline_coverage",
        ),
        (
            "Increase current transcript coverage.",
            "coverage_used_as_experiment_variable",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Increase transcript coverage because current transcript coverage is a limitation.",
            "coverage_used_as_experiment_variable",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Reduce visual coverage.",
            "coverage_used_as_experiment_variable",
            "signal:visual_evidence_coverage",
        ),
        (
            "Reduce existing visual coverage.",
            "coverage_used_as_experiment_variable",
            "signal:visual_evidence_coverage",
        ),
        (
            "Decrease visual coverage.",
            "coverage_used_as_experiment_variable",
            "signal:visual_evidence_coverage",
        ),
        (
            "Lower transcript coverage.",
            "coverage_used_as_experiment_variable",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Raise feature coverage.",
            "coverage_used_as_experiment_variable",
            "signal:feature_baseline_coverage",
        ),
        (
            "Raise measured feature baseline coverage.",
            "coverage_used_as_experiment_variable",
            "signal:feature_baseline_coverage",
        ),
        (
            "Increase feature coverage.",
            "coverage_used_as_experiment_variable",
            "signal:feature_baseline_coverage",
        ),
        (
            "Decrease available transcript evidence coverage.",
            "coverage_used_as_experiment_variable",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Increase overall transcript coverage because current transcript coverage is a "
            "limitation.",
            "coverage_used_as_experiment_variable",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Compare higher versus lower median transcript line counts.",
            "aggregate_statistic_used_as_experiment_variable",
            "signal:feature_baseline_coverage",
        ),
        (
            "Increase the median transcript token count.",
            "aggregate_statistic_used_as_experiment_variable",
            "signal:feature_baseline_coverage",
        ),
    ),
)
def test_coverage_and_aggregate_experiment_variables_are_rejected(
    experiment: str, rule: str, coverage_ref: str
) -> None:
    request = build_generation_request(proposal())
    if coverage_ref not in {item.ref for item in request.evidence}:
        request = request.__class__(
            request.strategy_proposal_id,
            (
                *request.evidence,
                StrategyDraftEvidenceItem(
                    coverage_ref, {}, StrategyDraftEvidenceRole.EVIDENCE_COVERAGE
                ),
            ),
            request.success_metrics,
        )
    direction = {
        "title": "Test content structure",
        "observation": "Evidence is available.",
        "hypothesis": "This may be worth testing.",
        "evidence_refs": ["metric:views", coverage_ref],
        "experiment": experiment,
        "success_metrics": ["views"],
        "uncertainty": "high",
    }
    with pytest.raises(StrategyDraftPolicyViolationError) as error:
        validate_evidence_references(
            StrategyDraftOutputV2.model_validate(
                {"schema_version": "2", "summary": "Summary.", "directions": [direction]}
            ),
            request,
        )
    assert error.value.rule_code == rule


@pytest.mark.parametrize(
    ("experiment", "coverage_ref"),
    (
        (
            "Lower transcript coverage is a limitation.",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Transcript coverage should only affect confidence in the result.",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Current transcript coverage is incomplete.",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Treat transcript coverage as a limitation.",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Higher visual coverage only increases confidence in the observation.",
            "signal:visual_evidence_coverage",
        ),
        (
            "Observed visual coverage only affects confidence.",
            "signal:visual_evidence_coverage",
        ),
        (
            "Visual coverage is an evidence limitation.",
            "signal:visual_evidence_coverage",
        ),
        (
            "Low feature coverage means interpret cautiously.",
            "signal:feature_baseline_coverage",
        ),
        (
            "Feature baseline coverage is incomplete.",
            "signal:feature_baseline_coverage",
        ),
        (
            "Measured feature coverage is an evidence limitation.",
            "signal:feature_baseline_coverage",
        ),
        (
            "Compare two opening variants; lower transcript coverage is a limitation.",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Compare two opening variants because current transcript coverage is a limitation.",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Compare two hook variants while treating transcript coverage as context.",
            "signal:transcript_evidence_coverage",
        ),
        (
            "Compare two visual structures; visual coverage should only affect confidence.",
            "signal:visual_evidence_coverage",
        ),
        (
            "Compare two opening variants while treating visual coverage as a limitation.",
            "signal:transcript_evidence_coverage",
        ),
    ),
)
def test_coverage_context_does_not_become_an_experiment_variable(
    experiment: str, coverage_ref: str
) -> None:
    request = build_generation_request(proposal())
    coverage = StrategyDraftEvidenceItem(
        coverage_ref, {}, StrategyDraftEvidenceRole.EVIDENCE_COVERAGE
    )
    request = request.__class__(
        request.strategy_proposal_id,
        (request.evidence[0], coverage),
        request.success_metrics,
    )
    validate_evidence_references(
        StrategyDraftOutputV2.model_validate(
            {
                "schema_version": "2",
                "summary": "Summary.",
                "directions": [
                    {
                        "title": "Compare content variants",
                        "observation": "Evidence coverage qualifies confidence.",
                        "hypothesis": "The variants may differ in performance.",
                        "evidence_refs": ["metric:views", coverage_ref],
                        "experiment": experiment,
                        "success_metrics": ["views"],
                        "uncertainty": "high",
                    }
                ],
            }
        ),
        request,
    )


def test_aggregate_signal_codes_map_to_experiment_dimensions() -> None:
    base_proposal = proposal()
    assert base_proposal.evidence is not None
    structural_codes = (
        StrategicSignalCode.MEDIAN_TRANSCRIPT_TOKEN_COUNT,
        StrategicSignalCode.MEDIAN_TRANSCRIPT_LINE_COUNT,
        StrategicSignalCode.MEDIAN_VISUAL_OBSERVATION_COUNT,
        StrategicSignalCode.MEDIAN_VISUAL_OBSERVATION_KIND_COUNT,
    )
    structural_signals = tuple(
        StrategicSignal(
            code=code,
            category=StrategicSignalCategory.CONTENT_STRUCTURE,
            band=None,
            value=Decimal("1"),
            reference_count=1,
            source_profile_id=base_proposal.source_creator_profile_baseline_id,
            source_profile_version=1,
        )
        for code in structural_codes
    )
    evidence = base_proposal.evidence.model_copy(
        update={
            "strategic_signals": (
                *base_proposal.evidence.strategic_signals,
                *structural_signals,
            )
        }
    )
    request = build_generation_request(replace(base_proposal, evidence=evidence))
    dimensions = {item.ref: item.experiment_dimension for item in request.evidence}
    assert dimensions["signal:median_transcript_token_count"] == "transcript_token_count"
    assert dimensions["signal:median_transcript_line_count"] == "transcript_line_count"
    assert dimensions["signal:median_visual_observation_count"] == "visual_observation_count"
    assert dimensions["signal:median_visual_observation_kind_count"] == (
        "visual_observation_kind_count"
    )
    assert dimensions["signal:feature_baseline_coverage"] is None


def test_feature_performance_signal_maps_to_dedicated_relationship_role() -> None:
    base_proposal = proposal()
    assert base_proposal.evidence is not None
    evidence = base_proposal.evidence.model_copy(
        update={
            "strategic_signals": (
                *base_proposal.evidence.strategic_signals,
                _feature_performance_signal(base_proposal.source_creator_profile_baseline_id),
            )
        }
    )

    request = build_generation_request(replace(base_proposal, evidence=evidence))
    relationship = next(
        item
        for item in request.evidence
        if item.role is StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP
    )

    assert relationship.role is StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP
    assert relationship.ref.startswith("signal:feature_performance_association:")
    assert relationship.fact["feature_performance"] == {
        "feature_name": "duration_ms",
        "grouping": "median_split",
        "feature_median": "1000",
        "performance_metric": "reach",
        "group_a_label": "lower_than_median",
        "group_a_count": 2,
        "group_a_median_performance": "100",
        "group_b_label": "at_or_above_median",
        "group_b_count": 2,
        "group_b_median_performance": "80",
        "absolute_difference": "-20",
        "relative_difference": "-0.2",
        "direction": "group_a_higher",
        "evidence_tier": "limited",
        "observational_only": True,
        "source_pattern_artifact_id": "00000000-0000-0000-0000-000000000001",
        "source_pattern_artifact_version": 1,
        "source_pattern_schema_version": "1",
        "source_pattern_key": "duration_ms:reach:lower_than_median:at_or_above_median",
        "source_group_a_content_item_ids": [
            "00000000-0000-0000-0000-000000000002",
            "00000000-0000-0000-0000-000000000003",
        ],
        "source_group_b_content_item_ids": [
            "00000000-0000-0000-0000-000000000004",
            "00000000-0000-0000-0000-000000000005",
        ],
    }


@pytest.mark.parametrize(
    ("feature_name", "experiment", "rule"),
    (
        ("duration_ms", "Compare shorter and longer versions.", None),
        ("duration_ms", "Make videos shorter.", "relationship_directional_preference"),
        ("cuts_per_minute", "Compare lower-cut and higher-cut edits.", None),
        (
            "cuts_per_minute",
            "Reduce the number of cuts.",
            "relationship_directional_preference",
        ),
        (
            "transcript_token_count",
            "Compare lower-token and higher-token variants.",
            None,
        ),
        (
            "transcript_token_count",
            "Decrease transcript tokens.",
            "relationship_directional_preference",
        ),
        ("has_audio", "Compare with-audio and no-audio variants.", None),
        ("has_audio", "Add audio to every video.", "relationship_directional_preference"),
    ),
)
def test_relationship_evidence_requires_neutral_comparative_experiments(
    feature_name: str, experiment: str, rule: str | None
) -> None:
    request = _relationship_request(feature_name)
    output = _relationship_output(experiment)

    if rule is None:
        validate_evidence_references(output, request)
    else:
        with pytest.raises(StrategyDraftPolicyViolationError) as error:
            validate_evidence_references(output, request)
        assert error.value.rule_code == rule


@pytest.mark.parametrize(
    "extra_role",
    (
        StrategyDraftEvidenceRole.OUTCOME_LEARNING,
        StrategyDraftEvidenceRole.CONTENT_STRUCTURE,
    ),
)
def test_relationship_evidence_remains_neutral_with_other_evidence_roles(
    extra_role: StrategyDraftEvidenceRole,
) -> None:
    relationship = _relationship_request("duration_ms").evidence[1]
    metric = _relationship_request("duration_ms").evidence[0]
    extra = StrategyDraftEvidenceItem("extra", {}, extra_role)
    request = StrategyDraftGenerationRequest(
        PROPOSAL_ID,
        (metric, relationship, extra),
        ("views",),
    )
    output = _relationship_output("Reduce duration.", ("metric:views", relationship.ref, extra.ref))

    with pytest.raises(StrategyDraftPolicyViolationError) as error:
        validate_evidence_references(output, request)
    assert error.value.rule_code == "relationship_directional_preference"


@pytest.mark.parametrize(
    ("feature_name", "metric_name", "field_name", "text", "accepted"),
    (
        ("duration_ms", "reach", "hypothesis", "Shorter videos perform better.", False),
        ("duration_ms", "reach", "hypothesis", "Shorter videos drive reach.", False),
        ("duration_ms", "reach", "hypothesis", "Shorter videos drives reach.", False),
        ("duration_ms", "reach", "hypothesis", "Shorter videos drove reach.", False),
        ("duration_ms", "reach", "hypothesis", "Reach is driven by shorter videos.", False),
        (
            "duration_ms",
            "reach",
            "observation",
            "Observed lower-duration content had higher median reach in this sample.",
            True,
        ),
        ("cuts_per_minute", "views", "hypothesis", "Fewer cuts increase views.", False),
        (
            "cuts_per_minute",
            "views",
            "observation",
            "The lower cut-rate group had higher median views in the observed sample.",
            True,
        ),
        (
            "has_audio",
            "reach",
            "hypothesis",
            "Videos with audio perform better.",
            False,
        ),
        (
            "has_audio",
            "reach",
            "observation",
            "The with-audio group had higher median reach in this creator's observed content.",
            True,
        ),
        (
            "transcript_token_count",
            "views",
            "hypothesis",
            "More transcript tokens reduce views.",
            False,
        ),
        (
            "transcript_line_count",
            "views",
            "hypothesis",
            "Longer transcripts hurt performance.",
            False,
        ),
    ),
)
def test_relationship_hypotheses_and_observations_require_observational_scope(
    feature_name: str,
    metric_name: str,
    field_name: str,
    text: str,
    accepted: bool,
) -> None:
    request = _relationship_request(feature_name)
    relationship = replace(
        request.evidence[1],
        fact={
            "feature_performance": {
                "feature_name": feature_name,
                "performance_metric": metric_name,
            }
        },
    )
    request = StrategyDraftGenerationRequest(
        request.strategy_proposal_id,
        (request.evidence[0], relationship),
        request.success_metrics,
    )
    output = _relationship_output(
        "Compare two content variants.",
        observation=text if field_name == "observation" else "Observed evidence is available.",
        hypothesis=(
            text if field_name == "hypothesis" else "The variants may differ in performance."
        ),
    )

    if accepted:
        validate_evidence_references(output, request)
    else:
        with pytest.raises(StrategyDraftPolicyViolationError) as error:
            validate_evidence_references(output, request)
        assert error.value.rule_code == "relationship_unqualified_performance_claim"
        assert error.value.field_name == field_name


def test_relationship_hypothesis_uses_only_the_exact_cited_relationship_ref() -> None:
    base = proposal()
    duration = _relationship_signal(
        base.source_creator_profile_baseline_id,
        feature_name="duration_ms",
        performance_metric="reach",
        artifact_id=UUID(int=10),
        source_pattern_key="duration:reach:a:b",
    )
    cuts = _relationship_signal(
        base.source_creator_profile_baseline_id,
        feature_name="cuts_per_minute",
        performance_metric="reach",
        artifact_id=UUID(int=11),
        source_pattern_key="cuts:reach:a:b",
    )
    request = build_generation_request(_proposal_with_relationships(duration, cuts))
    relationships = [
        item
        for item in request.evidence
        if item.role is StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP
    ]
    assert len(relationships) == 2
    assert len({item.ref for item in relationships}) == 2
    duration_ref = next(
        item.ref
        for item in relationships
        if _relationship_feature_name(item) == "duration_ms"
    )
    cut_ref = next(
        item.ref
        for item in relationships
        if _relationship_feature_name(item) == "cuts_per_minute"
    )
    duration_only = _relationship_output(
        "Compare shorter and longer versions.",
        ("metric:views", duration_ref),
        hypothesis="Fewer cuts increase reach.",
    )
    validate_evidence_references(duration_only, request)
    both_cited = duration_only.model_copy(
        update={
            "directions": (
                duration_only.directions[0].model_copy(
                    update={"evidence_refs": ("metric:views", duration_ref, cut_ref)}
                ),
            )
        }
    )
    with pytest.raises(StrategyDraftPolicyViolationError) as error:
        validate_evidence_references(both_cited, request)
    assert error.value.rule_code == "relationship_unqualified_performance_claim"


def test_relationship_refs_are_unique_for_same_feature_metric_and_different_partitions() -> None:
    base = proposal()
    first = _relationship_signal(
        base.source_creator_profile_baseline_id,
        feature_name="duration_ms",
        performance_metric="reach",
        artifact_id=UUID(int=12),
        source_pattern_key="duration:reach:a:b",
    )
    second = _relationship_signal(
        base.source_creator_profile_baseline_id,
        feature_name="duration_ms",
        performance_metric="reach",
        artifact_id=UUID(int=12),
        source_pattern_key="duration:reach:a:b",
        group_a_ids=(UUID(int=20), UUID(int=21)),
        group_b_ids=(UUID(int=22), UUID(int=23)),
    )
    request = build_generation_request(_proposal_with_relationships(first, second))
    relationships = [
        item
        for item in request.evidence
        if item.role is StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP
    ]

    assert len({item.ref for item in relationships}) == 2
    assert all(
        item.ref.startswith("signal:feature_performance_association:")
        for item in relationships
    )
    forged = _relationship_output(
        "Compare shorter and longer versions.",
        ("metric:views", "signal:feature_performance_association"),
    )
    with pytest.raises(StrategyDraftInvalidEvidenceReferenceError):
        validate_evidence_references(forged, request)


def test_ambiguous_historical_relationship_signal_is_not_draft_evidence() -> None:
    base = proposal()
    ambiguous = StrategicSignal(
        code=StrategicSignalCode.FEATURE_PERFORMANCE_ASSOCIATION,
        category=StrategicSignalCategory.CONTENT_PERFORMANCE_RELATIONSHIP,
        band=None,
        value=Decimal("0.2"),
        reference_count=4,
        source_profile_id=base.source_creator_profile_baseline_id,
        source_profile_version=1,
    )

    request = build_generation_request(_proposal_with_relationships(ambiguous))

    assert "signal:feature_performance_association" not in {
        item.ref for item in request.evidence
    }


@pytest.mark.parametrize(
    ("group_a_ids", "group_b_ids", "group_a_count", "group_b_count"),
    (
        ((), (), 2, 2),
        ((UUID(int=2), UUID(int=3)), (), 2, 2),
        ((), (UUID(int=4), UUID(int=5)), 2, 2),
        ((UUID(int=2),), (UUID(int=4), UUID(int=5)), 2, 2),
        ((UUID(int=2), UUID(int=2)), (UUID(int=4), UUID(int=5)), 2, 2),
        ((UUID(int=2), UUID(int=3)), (UUID(int=4), UUID(int=4)), 2, 2),
        ((UUID(int=2), UUID(int=3)), (UUID(int=3), UUID(int=5)), 2, 2),
    ),
)
def test_incomplete_historical_relationship_partitions_are_not_draft_evidence(
    group_a_ids: tuple[UUID, ...],
    group_b_ids: tuple[UUID, ...],
    group_a_count: int,
    group_b_count: int,
) -> None:
    base = proposal()
    invalid = _relationship_signal(
        base.source_creator_profile_baseline_id,
        feature_name="duration_ms",
        performance_metric="reach",
        artifact_id=UUID(int=20),
        source_pattern_key="historical:duration:reach",
        group_a_ids=group_a_ids,
        group_b_ids=group_b_ids,
    )
    assert invalid.feature_performance is not None
    invalid = invalid.model_copy(
        update={
            "feature_performance": invalid.feature_performance.model_copy(
                update={"group_a_count": group_a_count, "group_b_count": group_b_count}
            )
        }
    )

    request = build_generation_request(_proposal_with_relationships(invalid))

    assert not any(
        item.role is StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP
        for item in request.evidence
    )


def test_valid_relationship_survives_alongside_historical_incomplete_partitions() -> None:
    base = proposal()
    valid = _relationship_signal(
        base.source_creator_profile_baseline_id,
        feature_name="duration_ms",
        performance_metric="reach",
        artifact_id=UUID(int=21),
        source_pattern_key="current:duration:reach",
    )
    invalid = _relationship_signal(
        base.source_creator_profile_baseline_id,
        feature_name="cuts_per_minute",
        performance_metric="views",
        artifact_id=UUID(int=22),
        source_pattern_key="historical:cuts:views",
        group_a_ids=(),
        group_b_ids=(),
    )

    request = build_generation_request(_proposal_with_relationships(invalid, valid))
    relationships = [
        item
        for item in request.evidence
        if item.role is StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP
    ]

    assert len(relationships) == 1
    assert _relationship_feature_name(relationships[0]) == "duration_ms"
    assert relationships[0].ref.startswith("signal:feature_performance_association:")
    assert "signal:feature_performance_association" not in {
        item.ref for item in request.evidence
    }
    assert "metric:views" in {item.ref for item in request.evidence}


def test_relationship_causal_hypothesis_remains_rejected_with_outcome_learning() -> None:
    relationship = _relationship_request("duration_ms").evidence[1]
    metric = _relationship_request("duration_ms").evidence[0]
    learning = StrategyDraftEvidenceItem(
        "outcome_learning_evidence", {}, StrategyDraftEvidenceRole.OUTCOME_LEARNING
    )
    request = StrategyDraftGenerationRequest(
        PROPOSAL_ID,
        (metric, relationship, learning),
        ("views",),
    )
    output = _relationship_output(
        "Compare shorter and longer versions.",
        ("metric:views", relationship.ref, learning.ref),
        hypothesis="Shorter videos perform better.",
    )

    with pytest.raises(StrategyDraftPolicyViolationError) as error:
        validate_evidence_references(output, request)
    assert error.value.rule_code == "relationship_unqualified_performance_claim"


def test_unrelated_hypothesis_is_not_rejected_when_relationship_evidence_is_cited() -> None:
    request = _relationship_request("cuts_per_minute")
    output = _relationship_output(
        "Compare lower-cut and higher-cut edits.",
        hypothesis="Fewer cuts may reduce editing workload.",
    )

    validate_evidence_references(output, request)


def test_unrelated_drive_wording_is_not_rejected_when_relationship_evidence_is_cited() -> None:
    request = _relationship_request("duration_ms")
    output = _relationship_output(
        "Compare shorter and longer versions.",
        hypothesis="Drive a consistent production workflow for the comparison.",
    )

    validate_evidence_references(output, request)


@pytest.mark.asyncio
async def test_provider_failure_happens_after_read_phase_without_persisting() -> None:
    class FailingProvider(Provider):
        async def generate(
            self, request: StrategyDraftGenerationRequest
        ) -> StrategyDraftGenerationResult:
            assert self.unit_of_work is not None and not self.unit_of_work.active
            raise RuntimeError("provider unavailable")

    uow = Uow()
    with pytest.raises(RuntimeError, match="provider unavailable"):
        await GenerateStrategyDraft(FailingProvider(unit_of_work=uow), uow).execute(
            CREATOR_ID, PROPOSAL_ID
        )
    assert (uow.entries, uow.commits, uow.strategy_drafts.created) == (1, 0, [])


def test_request_contains_only_typed_safe_evidence_items() -> None:
    request = build_generation_request(proposal())
    assert request.evidence[1].ref == "signal:feature_baseline_coverage"
    assert set(request.evidence[1].fact) == {
        "code",
        "category",
        "band",
        "value",
        "reference_count",
        "source_profile_id",
        "source_profile_version",
    }
