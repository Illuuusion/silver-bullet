from dataclasses import replace
from datetime import UTC, datetime
from types import TracebackType
from uuid import UUID

import pytest

from app.planning.content_briefs import (
    MAX_CONCEPT_LENGTH,
    MAX_CONTENT_BRIEFS_PAGE_SIZE,
    MAX_HOOK_LENGTH,
    MAX_INTENDED_CONTENT_FORMAT_LENGTH,
    MAX_OBJECTIVE_LENGTH,
    ContentBrief,
    ContentBriefLineageMismatchError,
    ContentBriefNotFoundError,
    ContentBriefPublicationConflictError,
    ContentBriefSourceBaselineNotFoundError,
    ContentBriefValidationError,
    CreateContentBrief,
    CreateContentBriefInput,
    ListContentBriefs,
    MarkContentBriefPublished,
    MarkContentBriefReady,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
BASELINE_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
BRIEF_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
CONTENT_ITEM_ID = UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7")
OUTCOME_LEARNING_ID = UUID("9e8a7c81-cc1c-407f-b63f-607fa7a1e653")
STRATEGY_PROPOSAL_ID = UUID("0e8f7a6b-5c4d-4e3f-9a2b-1c0d9e8f7a6b")
NOW = datetime(2026, 9, 8, tzinfo=UTC)


class FakeBriefRepository:
    def __init__(self, owned: bool = True) -> None:
        self.owned = owned
        self.owned_content = True
        self.owned_learning = True
        self.owned_proposal = True
        self.proposal_baseline_id = BASELINE_ID
        self.proposal_learning_id: UUID | None = OUTCOME_LEARNING_ID
        self.created: list[ContentBrief] = []

    async def create(self, creator_id: UUID, data: CreateContentBriefInput) -> ContentBrief | None:
        assert creator_id == CREATOR_ID
        if not self.owned:
            return None
        if data.source_outcome_learning_id is not None and not self.owned_learning:
            return None
        if data.source_strategy_proposal_id is not None and (
            not self.owned_proposal or data.source_strategy_proposal_id != STRATEGY_PROPOSAL_ID
        ):
            return None
        if data.source_strategy_proposal_id is not None and (
            data.source_creator_profile_baseline_id != self.proposal_baseline_id
            or data.source_outcome_learning_id != self.proposal_learning_id
        ):
            raise ContentBriefLineageMismatchError
        brief = ContentBrief(
            id=BRIEF_ID,
            creator_id=creator_id,
            source_creator_profile_baseline_id=data.source_creator_profile_baseline_id,
            status="draft",
            objective=data.objective,
            concept=data.concept,
            hook=data.hook,
            intended_content_format=data.intended_content_format,
            published_content_item_id=None,
            created_at=NOW,
            source_outcome_learning_id=data.source_outcome_learning_id,
            source_strategy_proposal_id=data.source_strategy_proposal_id,
        )
        self.created.append(brief)
        return brief

    async def list_for_creator(self, creator_id: UUID, limit: int) -> tuple[ContentBrief, ...]:
        assert creator_id == CREATOR_ID
        return tuple(self.created[:limit])

    async def mark_ready(self, creator_id: UUID, content_brief_id: UUID) -> ContentBrief | None:
        if not self.owned:
            return None
        for index, brief in enumerate(self.created):
            if brief.id == content_brief_id and brief.creator_id == creator_id:
                if brief.status == "draft":
                    brief = replace(brief, status="ready")
                    self.created[index] = brief
                return brief
        return None

    async def mark_published(
        self, creator_id: UUID, content_brief_id: UUID, content_item_id: UUID
    ) -> ContentBrief | None:
        if not self.owned or not self.owned_content:
            return None
        for index, brief in enumerate(self.created):
            if brief.id != content_brief_id or brief.creator_id != creator_id:
                continue
            if brief.status == "published":
                if brief.published_content_item_id == content_item_id:
                    return brief
                raise ContentBriefPublicationConflictError("already_published")
            if brief.status != "ready":
                raise ContentBriefPublicationConflictError("not_ready")
            brief = replace(
                brief,
                status="published",
                published_content_item_id=content_item_id,
            )
            self.created[index] = brief
            return brief
        return None


class FakeUnitOfWork:
    def __init__(self, owned: bool = True) -> None:
        self.content_briefs = FakeBriefRepository(owned)
        self.committed = False
        self.commit_count = 0
        self.entered = False

    async def __aenter__(self) -> "FakeUnitOfWork":
        self.entered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True
        self.commit_count += 1


def input_data(
    hook: str = "The one thing I changed",
    source_outcome_learning_id: UUID | None = None,
    source_strategy_proposal_id: UUID | None = None,
) -> CreateContentBriefInput:
    return CreateContentBriefInput(
        source_creator_profile_baseline_id=BASELINE_ID,
        objective="Grow awareness",
        concept="Behind the scenes",
        hook=hook,
        intended_content_format="short_video",
        source_outcome_learning_id=source_outcome_learning_id,
        source_strategy_proposal_id=source_strategy_proposal_id,
    )


@pytest.mark.asyncio
async def test_create_content_brief_persists_draft_after_owned_baseline_validation() -> None:
    unit_of_work = FakeUnitOfWork()

    brief = await CreateContentBrief(unit_of_work).execute(CREATOR_ID, input_data())

    assert unit_of_work.committed
    assert brief.status == "draft"
    assert brief.source_creator_profile_baseline_id == BASELINE_ID
    assert brief.source_outcome_learning_id is None
    assert brief.source_strategy_proposal_id is None


@pytest.mark.asyncio
async def test_create_content_brief_optionally_preserves_an_owned_source_learning() -> None:
    unit_of_work = FakeUnitOfWork()

    brief = await CreateContentBrief(unit_of_work).execute(
        CREATOR_ID,
        input_data(source_outcome_learning_id=OUTCOME_LEARNING_ID),
    )

    assert brief.source_outcome_learning_id == OUTCOME_LEARNING_ID
    assert unit_of_work.committed

    unowned_unit_of_work = FakeUnitOfWork()
    unowned_unit_of_work.content_briefs.owned_learning = False
    with pytest.raises(ContentBriefSourceBaselineNotFoundError):
        await CreateContentBrief(unowned_unit_of_work).execute(
            CREATOR_ID,
            input_data(source_outcome_learning_id=OUTCOME_LEARNING_ID),
        )
    assert not unowned_unit_of_work.committed
    missing_unit_of_work = FakeUnitOfWork()
    with pytest.raises(ContentBriefSourceBaselineNotFoundError):
        await CreateContentBrief(missing_unit_of_work).execute(
            CREATOR_ID,
            input_data(source_strategy_proposal_id=UUID("1e8f7a6b-5c4d-4e3f-9a2b-1c0d9e8f7a6b")),
        )
    assert not missing_unit_of_work.committed


@pytest.mark.asyncio
async def test_create_content_brief_optionally_preserves_an_owned_strategy_proposal() -> None:
    unit_of_work = FakeUnitOfWork()

    brief = await CreateContentBrief(unit_of_work).execute(
        CREATOR_ID,
        input_data(
            source_outcome_learning_id=OUTCOME_LEARNING_ID,
            source_strategy_proposal_id=STRATEGY_PROPOSAL_ID,
        ),
    )

    assert brief.source_strategy_proposal_id == STRATEGY_PROPOSAL_ID
    assert unit_of_work.committed

    unowned_unit_of_work = FakeUnitOfWork()
    unowned_unit_of_work.content_briefs.owned_proposal = False
    with pytest.raises(ContentBriefSourceBaselineNotFoundError):
        await CreateContentBrief(unowned_unit_of_work).execute(
            CREATOR_ID,
            input_data(source_strategy_proposal_id=STRATEGY_PROPOSAL_ID),
        )
    assert not unowned_unit_of_work.committed


@pytest.mark.asyncio
async def test_create_content_brief_rejects_strategy_proposal_lineage_mismatches_before_commit(
) -> None:
    baseline_mismatch_uow = FakeUnitOfWork()
    baseline_mismatch_uow.content_briefs.proposal_baseline_id = UUID(
        "2e8f7a6b-5c4d-4e3f-9a2b-1c0d9e8f7a6b"
    )
    with pytest.raises(ContentBriefLineageMismatchError):
        await CreateContentBrief(baseline_mismatch_uow).execute(
            CREATOR_ID,
            input_data(
                source_outcome_learning_id=OUTCOME_LEARNING_ID,
                source_strategy_proposal_id=STRATEGY_PROPOSAL_ID,
            ),
        )

    learning_mismatch_uow = FakeUnitOfWork()
    with pytest.raises(ContentBriefLineageMismatchError):
        await CreateContentBrief(learning_mismatch_uow).execute(
            CREATOR_ID,
            input_data(source_strategy_proposal_id=STRATEGY_PROPOSAL_ID),
        )

    baseline_only_proposal_uow = FakeUnitOfWork()
    baseline_only_proposal_uow.content_briefs.proposal_learning_id = None
    with pytest.raises(ContentBriefLineageMismatchError):
        await CreateContentBrief(baseline_only_proposal_uow).execute(
            CREATOR_ID,
            input_data(
                source_outcome_learning_id=OUTCOME_LEARNING_ID,
                source_strategy_proposal_id=STRATEGY_PROPOSAL_ID,
            ),
        )

    for unit_of_work in (
        baseline_mismatch_uow,
        learning_mismatch_uow,
        baseline_only_proposal_uow,
    ):
        assert not unit_of_work.committed
        assert unit_of_work.content_briefs.created == []


@pytest.mark.asyncio
async def test_create_content_brief_rejects_missing_or_foreign_source_baseline() -> None:
    unit_of_work = FakeUnitOfWork(owned=False)

    with pytest.raises(ContentBriefSourceBaselineNotFoundError):
        await CreateContentBrief(unit_of_work).execute(CREATOR_ID, input_data())

    assert not unit_of_work.committed
    assert unit_of_work.content_briefs.created == []


@pytest.mark.asyncio
async def test_content_brief_validation_and_bounded_listing_are_application_owned() -> None:
    unit_of_work = FakeUnitOfWork()
    service = CreateContentBrief(unit_of_work)

    with pytest.raises(ContentBriefValidationError):
        await service.execute(CREATOR_ID, input_data(hook="   "))
    with pytest.raises(ContentBriefValidationError):
        await ListContentBriefs(unit_of_work.content_briefs).execute(CREATOR_ID, limit=0)
    with pytest.raises(ContentBriefValidationError):
        await ListContentBriefs(unit_of_work.content_briefs).execute(
            CREATOR_ID, limit=MAX_CONTENT_BRIEFS_PAGE_SIZE + 1
        )
    assert await ListContentBriefs(unit_of_work.content_briefs).execute(CREATOR_ID, limit=1) == ()


@pytest.mark.asyncio
async def test_content_brief_application_validation_enforces_persistence_field_limits() -> None:
    unit_of_work = FakeUnitOfWork()
    service = CreateContentBrief(unit_of_work)
    boundary_input = CreateContentBriefInput(
        source_creator_profile_baseline_id=BASELINE_ID,
        objective="o" * MAX_OBJECTIVE_LENGTH,
        concept="c" * MAX_CONCEPT_LENGTH,
        hook="h" * MAX_HOOK_LENGTH,
        intended_content_format="f" * MAX_INTENDED_CONTENT_FORMAT_LENGTH,
    )

    await service.execute(CREATOR_ID, boundary_input)

    oversized_inputs = (
        replace(boundary_input, objective="o" * (MAX_OBJECTIVE_LENGTH + 1)),
        replace(boundary_input, concept="c" * (MAX_CONCEPT_LENGTH + 1)),
        replace(boundary_input, hook="h" * (MAX_HOOK_LENGTH + 1)),
        replace(
            boundary_input,
            intended_content_format="f" * (MAX_INTENDED_CONTENT_FORMAT_LENGTH + 1),
        ),
    )

    assert unit_of_work.committed
    for oversized_input in oversized_inputs:
        rejected_unit_of_work = FakeUnitOfWork()
        with pytest.raises(ContentBriefValidationError):
            await CreateContentBrief(rejected_unit_of_work).execute(CREATOR_ID, oversized_input)

        assert not rejected_unit_of_work.entered
        assert rejected_unit_of_work.content_briefs.created == []


@pytest.mark.asyncio
async def test_mark_content_brief_ready_transitions_once_and_is_idempotent() -> None:
    unit_of_work = FakeUnitOfWork()
    created = await CreateContentBrief(unit_of_work).execute(CREATOR_ID, input_data())
    service = MarkContentBriefReady(unit_of_work)

    ready = await service.execute(CREATOR_ID, BRIEF_ID)
    repeated = await service.execute(CREATOR_ID, BRIEF_ID)

    assert ready.status == "ready"
    assert repeated == ready
    assert ready.id == created.id
    assert ready.source_creator_profile_baseline_id == created.source_creator_profile_baseline_id
    assert ready.source_strategy_proposal_id == created.source_strategy_proposal_id
    assert ready.objective == created.objective
    assert ready.concept == created.concept
    assert ready.hook == created.hook
    assert ready.intended_content_format == created.intended_content_format
    assert unit_of_work.commit_count == 3


@pytest.mark.asyncio
async def test_mark_content_brief_ready_rejects_missing_or_unowned_brief() -> None:
    missing_unit_of_work = FakeUnitOfWork()
    with pytest.raises(ContentBriefNotFoundError):
        await MarkContentBriefReady(missing_unit_of_work).execute(CREATOR_ID, BRIEF_ID)

    unowned_unit_of_work = FakeUnitOfWork()
    await CreateContentBrief(unowned_unit_of_work).execute(CREATOR_ID, input_data())
    unowned_unit_of_work.content_briefs.owned = False
    with pytest.raises(ContentBriefNotFoundError):
        await MarkContentBriefReady(unowned_unit_of_work).execute(CREATOR_ID, BRIEF_ID)

    assert missing_unit_of_work.commit_count == 0
    assert unowned_unit_of_work.commit_count == 1


@pytest.mark.asyncio
async def test_mark_content_brief_published_requires_ready_owned_content_and_is_idempotent() -> (
    None
):
    unit_of_work = FakeUnitOfWork()
    created = await CreateContentBrief(unit_of_work).execute(CREATOR_ID, input_data())
    publisher = MarkContentBriefPublished(unit_of_work)

    with pytest.raises(ContentBriefPublicationConflictError):
        await publisher.execute(CREATOR_ID, BRIEF_ID, CONTENT_ITEM_ID)
    await MarkContentBriefReady(unit_of_work).execute(CREATOR_ID, BRIEF_ID)
    published = await publisher.execute(CREATOR_ID, BRIEF_ID, CONTENT_ITEM_ID)
    repeated = await publisher.execute(CREATOR_ID, BRIEF_ID, CONTENT_ITEM_ID)

    assert published.status == "published"
    assert published.published_content_item_id == CONTENT_ITEM_ID
    assert repeated == published
    assert published.source_creator_profile_baseline_id == BASELINE_ID
    assert published.source_strategy_proposal_id == created.source_strategy_proposal_id
    assert published.objective == created.objective
    with pytest.raises(ContentBriefPublicationConflictError):
        await publisher.execute(CREATOR_ID, BRIEF_ID, UUID("9e8a7c81-cc1c-407f-b63f-607fa7a1e653"))


@pytest.mark.asyncio
async def test_mark_content_brief_published_rejects_missing_or_foreign_content() -> None:
    missing_unit_of_work = FakeUnitOfWork()
    with pytest.raises(ContentBriefNotFoundError):
        await MarkContentBriefPublished(missing_unit_of_work).execute(
            CREATOR_ID, BRIEF_ID, CONTENT_ITEM_ID
        )

    foreign_content_unit_of_work = FakeUnitOfWork()
    await CreateContentBrief(foreign_content_unit_of_work).execute(CREATOR_ID, input_data())
    await MarkContentBriefReady(foreign_content_unit_of_work).execute(CREATOR_ID, BRIEF_ID)
    foreign_content_unit_of_work.content_briefs.owned_content = False
    with pytest.raises(ContentBriefNotFoundError):
        await MarkContentBriefPublished(foreign_content_unit_of_work).execute(
            CREATOR_ID, BRIEF_ID, CONTENT_ITEM_ID
        )
