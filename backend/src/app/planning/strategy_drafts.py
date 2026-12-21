"""Provider-neutral immutable Strategy Draft contracts and use cases."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from types import TracebackType
from typing import Annotated, Protocol, Self, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.analytics.strategic_signals import (
    StrategicSignal,
    StrategicSignalCategory,
    has_exact_feature_performance_partition,
)
from app.planning.strategy_proposals import CreatorStrategyProposal, StrategyProposalEvidence

STRATEGY_DRAFT_PROMPT_VERSION = "strategy-draft-v2.5"
STRATEGY_DRAFT_SCHEMA_VERSION = "2"
MAX_STRATEGY_DRAFT_DIRECTIONS = 4
MAX_STRATEGY_DRAFT_ACTIONS = 3


class StrategyDraftUncertainty(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class StrategyDraftEvidenceRole(StrEnum):
    PERFORMANCE_OUTCOME = "PERFORMANCE_OUTCOME"
    CONTENT_STRUCTURE = "CONTENT_STRUCTURE"
    EVIDENCE_COVERAGE = "EVIDENCE_COVERAGE"
    LEARNING_AVAILABILITY = "LEARNING_AVAILABILITY"
    OUTCOME_LEARNING = "OUTCOME_LEARNING"
    CONTENT_PERFORMANCE_RELATIONSHIP = "CONTENT_PERFORMANCE_RELATIONSHIP"


class StrategyDirectionV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    title: str
    rationale: str
    evidence_refs: tuple[str, ...]
    proposed_actions: tuple[str, ...]
    uncertainty: StrategyDraftUncertainty


class StrategyDraftOutputV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: str = Field(pattern="^1$")
    summary: str
    directions: tuple[StrategyDirectionV1, ...]


class StrategyDirectionV2(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    title: str = Field(min_length=1, max_length=120)
    observation: str = Field(min_length=1, max_length=700)
    hypothesis: str = Field(min_length=1, max_length=700)
    evidence_refs: tuple[str, ...] = Field(min_length=1, max_length=8)
    experiment: str = Field(min_length=1, max_length=700)
    success_metrics: tuple[str, ...] = Field(min_length=1, max_length=3)
    uncertainty: StrategyDraftUncertainty


class StrategyDraftOutputV2(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: str = Field(default="2", pattern="^2$")
    summary: str = Field(min_length=1, max_length=800)
    directions: tuple[StrategyDirectionV2, ...] = Field(min_length=1, max_length=4)


type StrategyDraftOutput = Annotated[
    StrategyDraftOutputV1 | StrategyDraftOutputV2, Field(discriminator=None)
]
strategy_draft_output_adapter: TypeAdapter[StrategyDraftOutputV1 | StrategyDraftOutputV2] = (
    TypeAdapter(StrategyDraftOutputV1 | StrategyDraftOutputV2)
)


@dataclass(frozen=True)
class StrategyDraftEvidenceItem:
    ref: str
    fact: dict[str, object]
    role: StrategyDraftEvidenceRole = StrategyDraftEvidenceRole.CONTENT_STRUCTURE
    experiment_dimension: str | None = None


@dataclass(frozen=True)
class StrategyDraftGenerationRequest:
    strategy_proposal_id: UUID
    evidence: tuple[StrategyDraftEvidenceItem, ...]
    success_metrics: tuple[str, ...]


@dataclass(frozen=True)
class StrategyDraftGenerationResult:
    output: StrategyDraftOutputV2
    model_provider: str
    model_name: str


@dataclass(frozen=True)
class StrategyDraft:
    id: UUID
    creator_id: UUID
    strategy_proposal_id: UUID
    version: int
    model_provider: str
    model_name: str
    prompt_version: str
    output_schema_version: str
    output: StrategyDraftOutput
    created_at: datetime


class StrategyDraftProvider(Protocol):
    async def generate(
        self, request: StrategyDraftGenerationRequest
    ) -> StrategyDraftGenerationResult: ...


class StrategyDraftRepository(Protocol):
    async def get_proposal_for_generation(
        self, creator_id: UUID, strategy_proposal_id: UUID
    ) -> CreatorStrategyProposal | None: ...
    async def create(
        self, creator_id: UUID, strategy_proposal_id: UUID, result: StrategyDraftGenerationResult
    ) -> StrategyDraft | None: ...


class StrategyDraftReadRepository(Protocol):
    async def get_latest_for_creator(
        self, creator_id: UUID, strategy_proposal_id: UUID
    ) -> StrategyDraft | None: ...


class StrategyDraftUnitOfWork(Protocol):
    @property
    def strategy_drafts(self) -> StrategyDraftRepository: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


class StrategyDraftNotFoundError(Exception):
    pass


class StrategyDraftInputUnavailableError(Exception):
    pass


class StrategyDraftProviderError(Exception):
    pass


class StrategyDraftInvalidEvidenceReferenceError(Exception):
    pass


class StrategyDraftInvalidSuccessMetricError(Exception):
    pass


class StrategyDraftPolicyViolationError(Exception):
    def __init__(
        self,
        rule_code: str = "unknown",
        direction_index: int = -1,
        field_name: str = "unknown",
        offending_fragment: str = "",
    ) -> None:
        self.rule_code = rule_code
        self.direction_index = direction_index
        self.field_name = field_name
        self.offending_fragment = offending_fragment[:120]
        super().__init__(rule_code)


def build_generation_request(proposal: CreatorStrategyProposal) -> StrategyDraftGenerationRequest:
    if proposal.evidence is None or not proposal.evidence.strategic_signals:
        raise StrategyDraftInputUnavailableError
    metrics = tuple(metric.metric_name for metric in proposal.evidence.metric_distributions)
    if not metrics:
        raise StrategyDraftInputUnavailableError
    return StrategyDraftGenerationRequest(proposal.id, _evidence_items(proposal.evidence), metrics)


def _evidence_items(evidence: StrategyProposalEvidence) -> tuple[StrategyDraftEvidenceItem, ...]:
    items = [
        StrategyDraftEvidenceItem(
            f"metric:{value.metric_name}",
            value.model_dump(mode="json"),
            StrategyDraftEvidenceRole.PERFORMANCE_OUTCOME,
        )
        for value in evidence.metric_distributions
    ]
    for value in evidence.strategic_signals:
        reference = _signal_reference(value)
        if reference is not None:
            items.append(
                StrategyDraftEvidenceItem(
                    reference,
                    _signal_fact(value),
                    _signal_role(value.category),
                    _experiment_dimension(str(value.code)),
                )
            )
    for reference, value in (
        ("content_feature_evidence", evidence.content_feature_evidence),
        ("content_understanding_evidence", evidence.content_understanding_evidence),
    ):
        if value is not None:
            items.append(
                StrategyDraftEvidenceItem(
                    reference,
                    value.model_dump(mode="json"),
                    StrategyDraftEvidenceRole.CONTENT_STRUCTURE,
                )
            )
    if evidence.outcome_learning_evidence is not None:
        items.append(
            StrategyDraftEvidenceItem(
                "outcome_learning_evidence",
                evidence.outcome_learning_evidence.model_dump(mode="json"),
                StrategyDraftEvidenceRole.OUTCOME_LEARNING,
            )
        )
    return tuple(items)


def _signal_fact(value: StrategicSignal) -> dict[str, object]:
    payload = value.model_dump(mode="json")
    if payload.get("feature_performance") is None:
        payload.pop("feature_performance")
    return payload


def _signal_reference(value: StrategicSignal) -> str | None:
    if value.category is not StrategicSignalCategory.CONTENT_PERFORMANCE_RELATIONSHIP:
        return f"signal:{value.code}"
    relationship = value.feature_performance
    if relationship is None or not has_exact_feature_performance_partition(
        relationship.source_group_a_content_item_ids,
        relationship.group_a_count,
        relationship.source_group_b_content_item_ids,
        relationship.group_b_count,
    ):
        return None
    identity = "|".join(
        (
            str(relationship.source_pattern_artifact_id),
            str(relationship.source_pattern_artifact_version),
            relationship.source_pattern_key,
            ",".join(sorted(str(item) for item in relationship.source_group_a_content_item_ids)),
            ",".join(sorted(str(item) for item in relationship.source_group_b_content_item_ids)),
        )
    )
    fingerprint = sha256(identity.encode()).hexdigest()[:16]
    return (
        "signal:feature_performance_association:"
        f"{relationship.source_pattern_artifact_id}:"
        f"{relationship.source_pattern_artifact_version}:{fingerprint}"
    )


def validate_evidence_references(
    output: StrategyDraftOutputV2, request: StrategyDraftGenerationRequest
) -> None:
    allowed = {item.ref for item in request.evidence}
    if any(ref not in allowed for item in output.directions for ref in item.evidence_refs):
        raise StrategyDraftInvalidEvidenceReferenceError
    if any(
        metric not in request.success_metrics
        for item in output.directions
        for metric in item.success_metrics
    ):
        raise StrategyDraftInvalidSuccessMetricError
    for direction_index, direction in enumerate(output.directions):
        roles = {item.role for item in request.evidence if item.ref in direction.evidence_refs}
        if roles and roles <= {
            StrategyDraftEvidenceRole.EVIDENCE_COVERAGE,
            StrategyDraftEvidenceRole.LEARNING_AVAILABILITY,
        }:
            rule = (
                "coverage_used_as_content_experiment"
                if StrategyDraftEvidenceRole.EVIDENCE_COVERAGE in roles
                else "learning_availability_used_as_content_experiment"
            )
            raise StrategyDraftPolicyViolationError(
                rule, direction_index, "experiment", direction.experiment
            )
        if _uses_coverage_as_experiment_variable(
            direction.experiment, _coverage_targets(direction.evidence_refs)
        ):
            raise StrategyDraftPolicyViolationError(
                "coverage_used_as_experiment_variable",
                direction_index,
                "experiment",
                direction.experiment,
            )
        if re.search(
            r"\b(?:increase|decrease|compare).{0,60}\bmedian\b", direction.experiment, re.I
        ):
            raise StrategyDraftPolicyViolationError(
                "aggregate_statistic_used_as_experiment_variable",
                direction_index,
                "experiment",
                direction.experiment,
            )
        relationship_dimensions = _relationship_experiment_dimensions(
            request.evidence, direction.evidence_refs
        )
        has_relationship_evidence = (
            StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP in roles
        )
        if has_relationship_evidence and _has_relationship_directional_preference(
            direction.experiment, relationship_dimensions
        ):
            raise StrategyDraftPolicyViolationError(
                "relationship_directional_preference",
                direction_index,
                "experiment",
                direction.experiment,
            )
        for field_name, value in (
            ("observation", direction.observation),
            ("hypothesis", direction.hypothesis),
        ):
            if _has_unqualified_relationship_claim(
                value, _relationship_payloads(request.evidence, direction.evidence_refs)
            ):
                raise StrategyDraftPolicyViolationError(
                    "relationship_unqualified_performance_claim",
                    direction_index,
                    field_name,
                    value,
                )
        for field_name, value in (
            ("observation", direction.observation),
            ("hypothesis", direction.hypothesis),
            ("experiment", direction.experiment),
        ):
            if _has_unbenchmarked_structural_judgment(value):
                raise StrategyDraftPolicyViolationError(
                    "structural_directional_preference", direction_index, field_name, value
                )
        if has_relationship_evidence and not _is_neutral_comparison(direction.experiment):
            raise StrategyDraftPolicyViolationError(
                "relationship_non_comparative_experiment",
                direction_index,
                "experiment",
                direction.experiment,
            )
        if StrategyDraftEvidenceRole.CONTENT_STRUCTURE in roles and not _is_neutral_comparison(
            direction.experiment
        ):
            raise StrategyDraftPolicyViolationError(
                "structural_non_comparative_experiment",
                direction_index,
                "experiment",
                direction.experiment,
            )


def _signal_role(category: StrategicSignalCategory) -> StrategyDraftEvidenceRole:
    if category is StrategicSignalCategory.CONTENT_STRUCTURE:
        return StrategyDraftEvidenceRole.CONTENT_STRUCTURE
    if category is StrategicSignalCategory.EVIDENCE_COVERAGE:
        return StrategyDraftEvidenceRole.EVIDENCE_COVERAGE
    if category is StrategicSignalCategory.CONTENT_PERFORMANCE_RELATIONSHIP:
        return StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP
    return StrategyDraftEvidenceRole.LEARNING_AVAILABILITY


def _relationship_experiment_dimensions(
    evidence: tuple[StrategyDraftEvidenceItem, ...], references: tuple[str, ...]
) -> frozenset[str]:
    dimensions: set[str] = set()
    for relationship in _relationship_payloads(evidence, references):
        feature_name = relationship.get("feature_name")
        if isinstance(feature_name, str):
            dimensions.add(feature_name)
    return frozenset(dimensions)


def _relationship_payloads(
    evidence: tuple[StrategyDraftEvidenceItem, ...], references: tuple[str, ...]
) -> tuple[Mapping[str, object], ...]:
    payloads: list[Mapping[str, object]] = []
    for item in evidence:
        if (
            item.ref in references
            and item.role is StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP
        ):
            relationship = item.fact.get("feature_performance")
            if isinstance(relationship, Mapping):
                payloads.append(cast(Mapping[str, object], relationship))
    return tuple(payloads)


def _has_unqualified_relationship_claim(
    value: str, relationships: tuple[Mapping[str, object], ...]
) -> bool:
    for relationship in relationships:
        feature_name = relationship.get("feature_name")
        metric_name = relationship.get("performance_metric")
        if not isinstance(feature_name, str) or not isinstance(metric_name, str):
            continue
        feature = _relationship_feature_pattern(feature_name)
        if feature is None or not re.search(feature, value, re.I):
            continue
        outcome = _relationship_outcome_pattern(metric_name)
        causal_claim = re.search(_RELATIONSHIP_CAUSAL_OUTCOME, value, re.I)
        outcome_mentioned = re.search(outcome, value, re.I)
        if not causal_claim and not outcome_mentioned:
            continue
        if causal_claim and (
            outcome_mentioned or re.search(_RELATIONSHIP_INHERENT_OUTCOME, value, re.I)
        ):
            return True
        if re.search(_RELATIONSHIP_MEDIAN_CLAIM, value, re.I) and not re.search(
            _RELATIONSHIP_OBSERVATIONAL_SCOPE, value, re.I
        ):
            return True
    return False


_RELATIONSHIP_CAUSAL_OUTCOME = (
    r"\b(?:perform(?:s|ed)?\s+better|get(?:s|ting)?\s+more|improv(?:e|es|ed|ing)|"
    r"increas(?:e|es|ed|ing)|boost(?:s|ed|ing)?|hurt(?:s|ed|ing)?|"
    r"reduc(?:e|es|ed|ing)|caus(?:e|es|ed|ing)|lead(?:s|ing)?\s+to|"
    r"driv(?:e|es|en)|drove)\b"
)
_RELATIONSHIP_INHERENT_OUTCOME = r"\b(?:perform(?:s|ed)?\s+better|get(?:s|ting)?\s+more)\b"
_RELATIONSHIP_MEDIAN_CLAIM = r"\b(?:had|have|showed)\s+(?:a\s+)?(?:higher|lower)\s+median\b"
_RELATIONSHIP_OBSERVATIONAL_SCOPE = (
    r"\b(?:observed|analyzed)\b.*\b(?:sample|content)\b|\bin\s+(?:this|the)\s+"
    r"(?:creator(?:'s)?\s+)?(?:observed\s+)?sample\b|\bwas\s+associated\s+with\b"
)


def _relationship_feature_pattern(feature_name: str) -> str | None:
    return {
        "duration_ms": (
            r"\b(?:shorter|longer)\s+(?:videos?|content)"
            r"|\b(?:video\s+)?(?:duration|length)\b"
        ),
        "cuts_per_minute": (
            r"\b(?:fewer|more|lower|higher)\s+cuts?"
            r"|\b(?:lower|higher)\s+cut[ -]?rate"
        ),
        "has_audio": r"\b(?:audio|with[- ]audio|videos?\s+with\s+audio)\b",
        "transcript_token_count": (
            r"\b(?:transcript\s+)?tokens?"
            r"|\b(?:more|fewer|lower|higher|longer|shorter)\s+transcript"
        ),
        "transcript_line_count": (
            r"\b(?:transcript\s+)?lines?"
            r"|\b(?:more|fewer|lower|higher|longer|shorter)\s+transcript"
        ),
    }.get(feature_name)


def _relationship_outcome_pattern(metric_name: str) -> str:
    metric = {
        "watch_time_total_ms": r"watch[ -]?time",
        "watch_time_average_ms": r"watch[ -]?time",
    }.get(metric_name, re.escape(metric_name))
    return rf"\b(?:{metric}|performance)\b"


def _has_relationship_directional_preference(value: str, dimensions: frozenset[str]) -> bool:
    targets = {
        "duration_ms": r"(?:duration|length|videos?)",
        "cuts_per_minute": r"(?:cuts?|cut[ -]?rate)",
        "transcript_token_count": r"(?:transcript|tokens?)",
        "transcript_line_count": r"(?:transcript|lines?)",
        "has_audio": r"audio",
    }
    directional = {
        "duration_ms": (
            r"(?:increase|decrease|reduce|shorten)\b(?:\s+\w+){0,3}\s+{target}"
            r"|make\b(?:\s+\w+){0,3}\s+shorter"
        ),
        "cuts_per_minute": (
            r"(?:increase|decrease|reduce)\b(?:\s+\w+){0,4}\s+{target}"
            r"|use\s+fewer\s+{target}"
        ),
        "transcript_token_count": r"(?:increase|decrease|reduce)\b(?:\s+\w+){0,4}\s+{target}",
        "transcript_line_count": r"(?:increase|decrease|reduce)\b(?:\s+\w+){0,4}\s+{target}",
        "has_audio": r"(?:add|enable|always\s+add)\b(?:\s+\w+){0,3}\s+{target}",
    }
    return any(
        re.search(
            rf"\b{directional[dimension].replace('{target}', targets[dimension])}\b",
            value,
            re.I,
        )
        is not None
        for dimension in dimensions
        if dimension in targets
    )


def _experiment_dimension(code: str) -> str | None:
    return {
        "median_transcript_token_count": "transcript_token_count",
        "median_transcript_line_count": "transcript_line_count",
        "median_visual_observation_count": "visual_observation_count",
        "median_visual_observation_kind_count": "visual_observation_kind_count",
    }.get(code)


def _coverage_targets(references: tuple[str, ...]) -> tuple[str, ...]:
    aliases = {
        "signal:transcript_evidence_coverage": (
            "transcript coverage",
            "transcript evidence coverage",
        ),
        "signal:visual_evidence_coverage": ("visual coverage", "visual evidence coverage"),
        "signal:feature_baseline_coverage": ("feature coverage", "feature baseline coverage"),
    }
    return tuple(alias for reference in references for alias in aliases.get(reference, ()))


_COVERAGE_COMPARATIVE_OPERATORS = ("high", "low", "higher", "lower", "more", "less")
_COVERAGE_DIRECTIONAL_OPERATORS = ("increase", "decrease", "reduce", "raise", "lower")
_COVERAGE_OPERAND_MODIFIERS = (
    "overall",
    "current",
    "existing",
    "observed",
    "available",
    "measured",
)
_COVERAGE_CONTEXT_SUFFIX = re.compile(
    r"^\s+(?:"
    r"is\s+(?:an?\s+)?(?:evidence\s+)?(?:limitation|context|incomplete|limited|strong)"
    r"|as\s+(?:an?\s+)?(?:evidence\s+)?(?:limitation|context)"
    r"|should\s+only\s+affect\s+confidence"
    r"|only\s+(?:affects?|increases?)\s+confidence"
    r"|means\s+(?:the\s+)?(?:result|results?)?\s*"
    r"(?:should\s+be\s+)?interpret(?:ed)?\s+(?:cautiously|with\s+caution)"
    r")",
    re.I,
)


def _uses_coverage_as_experiment_variable(value: str, targets: tuple[str, ...]) -> bool:
    return any(
        _coverage_mention_is_experiment_variable(value, target)
        for target in targets
    )


def _coverage_mention_is_experiment_variable(value: str, target: str) -> bool:
    for mention in re.finditer(rf"\b{re.escape(target)}\b", value, re.I):
        clause, start, end = _coverage_clause(value, mention.start(), mention.end())
        if _coverage_target_has_operator(clause[:start]) and not _coverage_mention_is_contextual(
            clause[end:]
        ):
            return True
    return False


def _coverage_clause(value: str, start: int, end: int) -> tuple[str, int, int]:
    clause_start = max(value.rfind(marker, 0, start) for marker in ".;:") + 1
    clause_end = min(
        (position for marker in ".;:" if (position := value.find(marker, end)) != -1),
        default=len(value),
    )
    return value[clause_start:clause_end], start - clause_start, end - clause_start


def _coverage_target_has_operator(prefix: str) -> bool:
    operators = "|".join(
        (*_COVERAGE_COMPARATIVE_OPERATORS, *_COVERAGE_DIRECTIONAL_OPERATORS)
    )
    modifiers = "|".join(_COVERAGE_OPERAND_MODIFIERS)
    optional_modifiers = rf"(?:\s+(?:{modifiers})){{0,2}}"
    return bool(
        re.search(
            rf"\b(?:{operators})\b(?:\s+(?:the|a|an))?{optional_modifiers}\s+$",
            prefix,
            re.I,
        )
        or re.search(
            rf"\bcompare(?:\s+(?:the|a|an))?{optional_modifiers}\s+$",
            prefix,
            re.I,
        )
    )


def _coverage_mention_is_contextual(suffix: str) -> bool:
    return bool(_COVERAGE_CONTEXT_SUFFIX.search(suffix))


def _is_neutral_comparison(value: str) -> bool:
    comparison = r"compare|versus|vs\.?|two variants|lower.+higher|fewer.+more"
    directional = (
        r"\b(?:increase|increasing|decrease|decreasing|reduce|reducing|add more|more lines|"
        r"more tokens|more observations|more kinds)\b"
    )
    return bool(re.search(comparison, value, re.I)) and not bool(
        re.search(directional, value, re.I)
    )


def _has_unbenchmarked_structural_judgment(value: str) -> bool:
    qualitative = r"low|high|limited|excessive|weak|strong|insufficient|complex|simple|good|bad"
    structural = r"transcript|visual"
    directional = r"increase|decrease|add more|simplify"
    return bool(
        re.search(rf"\b(?:{qualitative})\b(?:\s+\w+){{0,2}}\s+\b(?:{structural})\b", value, re.I)
        or re.search(rf"\b(?:{directional})\b(?:\s+\w+){{0,4}}\s+\b(?:{structural})\b", value, re.I)
    )


class GenerateStrategyDraft:
    def __init__(
        self, provider: StrategyDraftProvider, unit_of_work: StrategyDraftUnitOfWork
    ) -> None:
        self._provider, self._unit_of_work = provider, unit_of_work

    async def execute(self, creator_id: UUID, strategy_proposal_id: UUID) -> StrategyDraft:
        async with self._unit_of_work:
            proposal = await self._unit_of_work.strategy_drafts.get_proposal_for_generation(
                creator_id, strategy_proposal_id
            )
            if proposal is None:
                raise StrategyDraftNotFoundError
            request = build_generation_request(proposal)

        result = await self._provider.generate(request)
        validate_evidence_references(result.output, request)

        async with self._unit_of_work:
            draft = await self._unit_of_work.strategy_drafts.create(
                creator_id, strategy_proposal_id, result
            )
            if draft is None:
                raise StrategyDraftNotFoundError
            await self._unit_of_work.commit()
        return draft


class GetLatestStrategyDraft:
    def __init__(self, repository: StrategyDraftReadRepository) -> None:
        self._repository = repository

    async def execute(self, creator_id: UUID, strategy_proposal_id: UUID) -> StrategyDraft:
        draft = await self._repository.get_latest_for_creator(creator_id, strategy_proposal_id)
        if draft is None:
            raise StrategyDraftNotFoundError
        return draft
