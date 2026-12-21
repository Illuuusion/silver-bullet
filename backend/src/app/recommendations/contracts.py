"""Closed, bounded recommendation contracts; authored goals are never observations."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

Text = Annotated[str, Field(min_length=1, max_length=1000)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Outcome(StrEnum):
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN = "FORBIDDEN"
    SOURCE_STALE = "SOURCE_STALE"
    SOURCE_INELIGIBLE = "SOURCE_INELIGIBLE"
    EVIDENCE_STALE = "EVIDENCE_STALE"
    PROVIDER_FAILURE = "PROVIDER_FAILURE"
    MODEL_OUTPUT_REJECTED = "MODEL_OUTPUT_REJECTED"
    CONFLICT = "CONFLICT"
    IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"


class ClaimType(StrEnum):
    CREATIVE_SUGGESTION = "CREATIVE_SUGGESTION"
    SOURCE_OBSERVATION = "SOURCE_OBSERVATION"
    VERIFIED_MEASUREMENT = "VERIFIED_MEASUREMENT"
    HYPOTHESIS = "HYPOTHESIS"
    UNSUPPORTED_ASSERTION = "UNSUPPORTED_ASSERTION"


class AuthorizationSnapshot(Contract):
    # Server-created and ephemeral. No cookie, token, digest or secret.
    user_id: UUID
    session_id: UUID
    creator_id: UUID
    authenticated_at: datetime
    expires_at: datetime
    user_updated_at: datetime
    credential_fingerprint: str = Field(pattern="^[0-9a-f]{64}$")


class Unauthorized(Exception):
    pass


class Forbidden(Exception):
    pass


class Goals(Contract):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    direction: Text
    audience: Text
    topics: tuple[Annotated[str, Field(min_length=1, max_length=200)], ...] = Field(
        min_length=1, max_length=8
    )
    language: Literal["ru", "en"]
    style: str = Field(default="", max_length=500)
    constraints: str = Field(default="", max_length=1000)


class GoalVersion(Contract):
    id: UUID
    version: int
    goals: Goals
    created_at: datetime


class Binding(Contract):
    content_id: UUID
    account_id: UUID
    external_content_id: str = Field(min_length=1, max_length=255)
    asset_id: UUID
    source_revision: int = Field(ge=1)
    media_sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    fingerprint: str = Field(pattern="^[0-9a-f]{64}$")


class Metric(Contract):
    snapshot_id: UUID
    name: str = Field(min_length=1, max_length=64)
    value: str = Field(pattern=r"^\d+(\.\d+)?$", max_length=64)
    observed_at: datetime


class Source(Contract):
    binding: Binding
    caption: str = Field(max_length=2000)
    caption_truncated: bool
    observed_at: datetime
    published_at: datetime | None
    metrics: tuple[Metric, ...] = Field(default=(), max_length=8)
    # Unknown means unavailable; it never means a feature is absent.
    observations: Literal["unknown"] = "unknown"
    trust: Literal["untrusted_source_text"] = "untrusted_source_text"


class GenerationRequest(Contract):
    output_contract: Literal["backend-creative-v2"] = "backend-creative-v2"
    schema_version: Literal["reel-recommendation-v1"] = "reel-recommendation-v1"
    goals_origin: Literal["creator_authored"] = "creator_authored"
    goals: Goals
    sources: tuple[Source, ...] = Field(min_length=1, max_length=5)
    limitations: tuple[Text, ...] = Field(min_length=1, max_length=8)


class Reasoning(Contract):
    caption_claim_type: Literal[ClaimType.SOURCE_OBSERVATION] = ClaimType.SOURCE_OBSERVATION
    caption_trust: Literal["untrusted_source_text"] = "untrusted_source_text"
    connection_claim_type: Literal[ClaimType.CREATIVE_SUGGESTION] = ClaimType.CREATIVE_SUGGESTION
    binding: Binding
    caption_quote: str = Field(min_length=1, max_length=2000)
    creative_connection: Text
    kind: Literal["creative_interpretation"] = "creative_interpretation"


class Producer(Contract):
    provider: Literal["deterministic-fixture-v1", "ollama"] = "deterministic-fixture-v1"
    model: str | None = Field(default=None, min_length=1, max_length=200)
    prompt_version: str | None = Field(default=None, max_length=100)
    schema_version: str | None = Field(default=None, max_length=100)
    seed: int | None = None


class GeneratedIdea(Contract):
    claim_type: Literal[ClaimType.CREATIVE_SUGGESTION] = ClaimType.CREATIVE_SUGGESTION
    title: str = Field(min_length=1, max_length=200)
    hook: Text
    beats: tuple[Text, ...] = Field(min_length=2, max_length=6)
    recording_format: Text
    goal_fit: Text
    reasoning: tuple[Reasoning, ...] = Field(min_length=1, max_length=5)
    limitations: tuple[Text, ...] = Field(min_length=1, max_length=8)
    kind: Literal["creative_proposal"] = "creative_proposal"
    producer: Producer = Field(default_factory=Producer)


class Recommendation(Contract):
    rendering_contract: Literal["backend-creative-v2"] = "backend-creative-v2"
    legacy_projection: bool = False
    id: UUID
    created_at: datetime
    goal_version: GoalVersion
    request: GenerationRequest
    idea: GeneratedIdea
    provider: Literal["deterministic-fixture-v1", "ollama"] = "deterministic-fixture-v1"
    current: bool


class Generate(Contract):
    idempotency_key: UUID
    account_id: UUID
    goal_version_id: UUID


class NotFound(Exception):
    pass


class Conflict(Exception):
    code = Outcome.CONFLICT


class SourceStale(Conflict):
    code = Outcome.SOURCE_STALE


class EvidenceStale(Conflict):
    code = Outcome.EVIDENCE_STALE


class SourceIneligible(Conflict):
    code = Outcome.SOURCE_INELIGIBLE


class InvalidOutput(Exception):
    code = Outcome.MODEL_OUTPUT_REJECTED


class ProviderFailure(InvalidOutput):
    code = Outcome.PROVIDER_FAILURE


class Generator(Protocol):
    producer: Producer

    async def generate(self, request: GenerationRequest) -> GeneratedIdea: ...


class Repository(Protocol):
    async def goals(self, creator: UUID) -> GoalVersion | None: ...
    async def save_goals(self, creator: UUID, goals: Goals) -> GoalVersion: ...
    async def existing(self, creator: UUID, command: Generate) -> Recommendation | None: ...
    async def select(
        self, creator: UUID, command: Generate
    ) -> tuple[GoalVersion, GenerationRequest]: ...
    async def persist(
        self,
        creator: UUID,
        command: Generate,
        goals: GoalVersion,
        request: GenerationRequest,
        idea: GeneratedIdea,
    ) -> Recommendation: ...
    async def get(self, creator: UUID, identifier: UUID) -> Recommendation: ...
    async def list(self, creator: UUID) -> tuple[Recommendation, ...]: ...
