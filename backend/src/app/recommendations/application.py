"""Independent creative use case: no Decision, Experiment or Trial dependencies."""

from uuid import UUID

from pydantic import ValidationError

from app.recommendations.contracts import (
    Generate,
    GeneratedIdea,
    GenerationRequest,
    Generator,
    InvalidOutput,
    Recommendation,
    Repository,
)
from app.recommendations.rendering import render_idea


def validate_output(request: GenerationRequest, idea: GeneratedIdea) -> None:
    # Arbitrary prose cannot be semantically verified here. Every generated field
    # must match the backend-owned language, regardless of provider claim labels.

    if any(source.metrics for source in request.sources):
        raise InvalidOutput("Trusted measurements are unavailable in this policy")
    if len(idea.reasoning) != 1:
        raise InvalidOutput("Exactly one template source is required")
    indices = [
        i for i, source in enumerate(request.sources) if source.binding == idea.reasoning[0].binding
    ]
    if not indices:
        raise InvalidOutput("Invalid source binding")
    expected = render_idea(request, indices[0])
    if idea.model_dump(exclude={"producer"}) != expected.model_dump(exclude={"producer"}):
        raise InvalidOutput("Output is outside the backend-owned creative language")
    selected = {source.binding.content_id: source for source in request.sources}
    seen: set[UUID] = set()
    for reason in idea.reasoning:
        source = selected.get(reason.binding.content_id)
        if (
            source is None
            or source.binding != reason.binding
            or reason.caption_quote not in source.caption
            or reason.binding.content_id in seen
        ):
            raise InvalidOutput("Invalid source binding or quotation")
        seen.add(reason.binding.content_id)
    if not set(request.limitations).issubset(idea.limitations):
        raise InvalidOutput("Required limitations omitted")


class GenerateRecommendation:
    def __init__(self, repository: Repository, provider: Generator) -> None:
        self.repository = repository
        self.provider = provider

    async def execute(self, creator: UUID, command: Generate) -> Recommendation:
        existing = await self.repository.existing(creator, command)
        if existing is not None:
            return existing
        goals, request = await self.repository.select(creator, command)
        producer = self.provider.producer
        # Provider sees sealed data, never credentials, owner decisions or database access.
        try:
            idea = GeneratedIdea.model_validate(
                (await self.provider.generate(request)).model_dump(mode="json")
            )
        except ValidationError:
            raise InvalidOutput("Malformed provider output") from None
        if idea.producer != producer:
            raise InvalidOutput("Provider provenance changed")
        validate_output(request, idea)
        return await self.repository.persist(creator, command, goals, request, idea)
