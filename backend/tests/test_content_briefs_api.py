from collections.abc import Generator
from dataclasses import replace
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import (
    get_create_content_brief,
    get_list_content_briefs,
    get_mark_content_brief_published,
    get_mark_content_brief_ready,
)
from app.main import app
from app.planning.content_briefs import (
    ContentBrief,
    ContentBriefLineageMismatchError,
    ContentBriefNotFoundError,
    ContentBriefPublicationConflictError,
    ContentBriefSourceBaselineNotFoundError,
    CreateContentBriefInput,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
OTHER_CREATOR_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
BASELINE_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
ALTERNATE_BASELINE_ID = UUID("c3a8c94e-bb8c-4ed3-a1ef-60ca4c734c43")
BRIEF_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
CONTENT_ITEM_ID = UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7")
DIFFERENT_CONTENT_ITEM_ID = UUID("9e8a7c81-cc1c-407f-b63f-607fa7a1e653")
OUTCOME_LEARNING_ID = UUID("44444444-4444-4444-4444-444444444444")
BASELINE_ONLY_PROPOSAL_ID = UUID("33333333-3333-3333-3333-333333333333")
LEARNING_PROPOSAL_ID = UUID("22222222-2222-2222-2222-222222222222")
NOW = datetime(2026, 9, 8, tzinfo=UTC)


class FakeBriefStore:
    def __init__(self) -> None:
        self.briefs: list[ContentBrief] = []


class FakeCreateContentBrief:
    def __init__(self, store: FakeBriefStore) -> None:
        self._store = store

    async def execute(self, creator_id: UUID, data: CreateContentBriefInput) -> ContentBrief:
        if (
            creator_id != CREATOR_ID
            or data.source_creator_profile_baseline_id not in {BASELINE_ID, ALTERNATE_BASELINE_ID}
            or data.source_outcome_learning_id not in {None, OUTCOME_LEARNING_ID}
            or data.source_strategy_proposal_id
            not in {None, BASELINE_ONLY_PROPOSAL_ID, LEARNING_PROPOSAL_ID}
        ):
            raise ContentBriefSourceBaselineNotFoundError
        if (
            data.source_strategy_proposal_id is not None
            and data.source_creator_profile_baseline_id != BASELINE_ID
        ) or (
            data.source_strategy_proposal_id == BASELINE_ONLY_PROPOSAL_ID
            and data.source_outcome_learning_id is not None
        ) or (
            data.source_strategy_proposal_id == LEARNING_PROPOSAL_ID
            and data.source_outcome_learning_id != OUTCOME_LEARNING_ID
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
        self._store.briefs.insert(0, brief)
        return brief


class FakeListContentBriefs:
    def __init__(self, store: FakeBriefStore) -> None:
        self._store = store

    async def execute(self, creator_id: UUID, limit: int) -> tuple[ContentBrief, ...]:
        if creator_id != CREATOR_ID:
            return ()
        return tuple(self._store.briefs[:limit])


class FakeMarkContentBriefReady:
    def __init__(self, store: FakeBriefStore) -> None:
        self._store = store

    async def execute(self, creator_id: UUID, content_brief_id: UUID) -> ContentBrief:
        for index, brief in enumerate(self._store.briefs):
            if brief.id == content_brief_id and brief.creator_id == creator_id:
                if brief.status == "draft":
                    brief = replace(brief, status="ready")
                    self._store.briefs[index] = brief
                return brief
        raise ContentBriefNotFoundError


class FakeMarkContentBriefPublished:
    def __init__(self, store: FakeBriefStore) -> None:
        self._store = store

    async def execute(
        self, creator_id: UUID, content_brief_id: UUID, content_item_id: UUID
    ) -> ContentBrief:
        if content_item_id not in {CONTENT_ITEM_ID, DIFFERENT_CONTENT_ITEM_ID}:
            raise ContentBriefNotFoundError
        for index, brief in enumerate(self._store.briefs):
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
            self._store.briefs[index] = brief
            return brief
        raise ContentBriefNotFoundError


@pytest.fixture
def client() -> Generator[TestClient]:
    store = FakeBriefStore()
    app.dependency_overrides[get_create_content_brief] = lambda: FakeCreateContentBrief(store)
    app.dependency_overrides[get_list_content_briefs] = lambda: FakeListContentBriefs(store)
    app.dependency_overrides[get_mark_content_brief_ready] = lambda: FakeMarkContentBriefReady(
        store
    )
    app.dependency_overrides[get_mark_content_brief_published] = lambda: (
        FakeMarkContentBriefPublished(store)
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_content_brief_api_creates_and_lists_safe_creator_owned_drafts(client: TestClient) -> None:
    created = create(client)
    ready = mark_ready(client)
    repeated_ready = mark_ready(client)
    published = mark_published(client)
    repeated_published = mark_published(client)
    listed = list_briefs(client)
    foreign_listed = list_briefs(client, creator_id=OTHER_CREATOR_ID)
    foreign = create(client, creator_id=OTHER_CREATOR_ID)
    foreign_baseline = create(client, baseline_id=UUID("7c704ece-a701-4c40-b3a4-537b40356ee8"))
    missing_ready = mark_ready(
        client, content_brief_id=UUID("7c704ece-a701-4c40-b3a4-537b40356ee8")
    )
    foreign_ready = mark_ready(client, creator_id=OTHER_CREATOR_ID)
    foreign_published = mark_published(client, creator_id=OTHER_CREATOR_ID)
    missing_published = mark_published(
        client, content_item_id=UUID("7c704ece-a701-4c40-b3a4-537b40356ee8")
    )
    conflicting_published = mark_published(client, content_item_id=DIFFERENT_CONTENT_ITEM_ID)

    assert created.status_code == 201
    assert created.json()["id"] == str(BRIEF_ID)
    assert created.json()["source_creator_profile_baseline_id"] == str(BASELINE_ID)
    assert created.json()["status"] == "draft"
    assert created.json()["source_outcome_learning_id"] is None
    assert created.json()["source_strategy_proposal_id"] is None
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    assert {key: value for key, value in ready.json().items() if key != "status"} == {
        key: value for key, value in created.json().items() if key != "status"
    }
    assert repeated_ready.status_code == 200
    assert repeated_ready.json() == ready.json()
    assert published.status_code == 200
    assert published.json()["status"] == "published"
    assert published.json()["published_content_item_id"] == str(CONTENT_ITEM_ID)
    assert repeated_published.status_code == 200
    assert repeated_published.json() == published.json()
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert listed.json()[0]["status"] == "published"
    assert foreign_listed.status_code == 200
    assert foreign_listed.json() == []
    assert foreign.status_code == 404
    assert foreign_baseline.status_code == 404
    assert missing_ready.status_code == 404
    assert foreign_ready.status_code == 404
    assert foreign_published.status_code == 404
    assert missing_published.status_code == 404
    assert conflicting_published.status_code == 409
    for unsafe in ("token", "secret", "payload", "provider", "evidence"):
        assert unsafe not in created.text
        assert unsafe not in ready.text
        assert unsafe not in listed.text


def test_content_brief_api_optionally_returns_only_owned_source_learning_id(
    client: TestClient,
) -> None:
    owned = create(client, source_outcome_learning_id=OUTCOME_LEARNING_ID)
    foreign = create(
        client,
        source_outcome_learning_id=UUID("55555555-5555-5555-5555-555555555555"),
    )

    assert owned.status_code == 201
    assert owned.json()["source_outcome_learning_id"] == str(OUTCOME_LEARNING_ID)
    assert foreign.status_code == 404
    for unsafe in ("what_worked", "what_to_change", "snapshot", "evidence", "token", "payload"):
        assert unsafe not in owned.text


def test_content_brief_api_optionally_returns_only_owned_source_strategy_proposal_id(
    client: TestClient,
) -> None:
    owned = create(client, source_strategy_proposal_id=BASELINE_ONLY_PROPOSAL_ID)
    foreign = create(
        client,
        source_strategy_proposal_id=UUID("55555555-5555-5555-5555-555555555555"),
    )

    assert owned.status_code == 201
    assert owned.json()["source_strategy_proposal_id"] == str(BASELINE_ONLY_PROPOSAL_ID)
    assert foreign.status_code == 404
    for unsafe in ("hypothesis", "recommended_action", "evidence", "provider", "token", "payload"):
        assert unsafe not in owned.text


def test_content_brief_api_rejects_mismatched_strategy_proposal_lineage(client: TestClient) -> None:
    matching = create(
        client,
        source_outcome_learning_id=OUTCOME_LEARNING_ID,
        source_strategy_proposal_id=LEARNING_PROPOSAL_ID,
    )
    learning_mismatch = create(client, source_strategy_proposal_id=LEARNING_PROPOSAL_ID)
    baseline_mismatch = create(
        client,
        baseline_id=ALTERNATE_BASELINE_ID,
        source_outcome_learning_id=OUTCOME_LEARNING_ID,
        source_strategy_proposal_id=LEARNING_PROPOSAL_ID,
    )
    baseline_only_learning_mismatch = create(
        client,
        source_outcome_learning_id=OUTCOME_LEARNING_ID,
        source_strategy_proposal_id=BASELINE_ONLY_PROPOSAL_ID,
    )

    assert matching.status_code == 201
    assert matching.json()["source_strategy_proposal_id"] == str(LEARNING_PROPOSAL_ID)
    assert learning_mismatch.status_code == 422
    assert baseline_mismatch.status_code == 422
    assert baseline_only_learning_mismatch.status_code == 422
    for response in (
        matching,
        learning_mismatch,
        baseline_mismatch,
        baseline_only_learning_mismatch,
    ):
        for unsafe in ("hypothesis", "recommended_action", "evidence", "provider", "token"):
            assert unsafe not in response.text


def test_content_brief_api_rejects_invalid_planning_input_and_limit(client: TestClient) -> None:
    invalid = create(client, body={**request_body(), "hook": ""})
    invalid_limit = list_briefs(client, limit=0)
    oversized_limit = list_briefs(client, limit=101)

    assert invalid.status_code == 422
    assert invalid_limit.status_code == 422
    assert oversized_limit.status_code == 422


def request_body(
    baseline_id: UUID = BASELINE_ID,
    source_outcome_learning_id: UUID | None = None,
    source_strategy_proposal_id: UUID | None = None,
) -> dict[str, str | None]:
    return {
        "source_creator_profile_baseline_id": str(baseline_id),
        "objective": "Grow awareness",
        "concept": "Behind the scenes",
        "hook": "The one thing I changed",
        "intended_content_format": "short_video",
        "source_outcome_learning_id": (
            str(source_outcome_learning_id) if source_outcome_learning_id is not None else None
        ),
        "source_strategy_proposal_id": (
            str(source_strategy_proposal_id) if source_strategy_proposal_id is not None else None
        ),
    }


def create(
    client: TestClient,
    creator_id: UUID = CREATOR_ID,
    baseline_id: UUID = BASELINE_ID,
    body: dict[str, str | None] | None = None,
    source_outcome_learning_id: UUID | None = None,
    source_strategy_proposal_id: UUID | None = None,
) -> Response:
    return cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            "/api/v1/creator/content-briefs",
            headers={"X-Development-Creator-Id": str(creator_id)},
            json=(
                request_body(baseline_id, source_outcome_learning_id, source_strategy_proposal_id)
                if body is None
                else body
            ),
        ),
    )


def list_briefs(client: TestClient, creator_id: UUID = CREATOR_ID, limit: int = 25) -> Response:
    return cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/creator/content-briefs?limit={limit}",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )


def mark_ready(
    client: TestClient,
    creator_id: UUID = CREATOR_ID,
    content_brief_id: UUID = BRIEF_ID,
) -> Response:
    return cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/creator/content-briefs/{content_brief_id}/ready",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )


def mark_published(
    client: TestClient,
    creator_id: UUID = CREATOR_ID,
    content_brief_id: UUID = BRIEF_ID,
    content_item_id: UUID = CONTENT_ITEM_ID,
) -> Response:
    return cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/creator/content-briefs/{content_brief_id}/published",
            headers={"X-Development-Creator-Id": str(creator_id)},
            json={"content_item_id": str(content_item_id)},
        ),
    )
