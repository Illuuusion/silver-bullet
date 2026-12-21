from __future__ import annotations

from copy import deepcopy
from types import TracebackType
from uuid import UUID, uuid4

import pytest

from app.social.application.content_sync_requests import (
    ContentPageSyncRequestError,
    RequestContentPageSync,
    RequestContentPageSyncInput,
)
from app.social.application.dtos import SocialAccountRecord

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
SOCIAL_ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")


class FakeRequestUnitOfWork:
    def __init__(self, account: SocialAccountRecord | None) -> None:
        self.social_accounts = FakeSocialAccounts(account)
        self.events: dict[tuple[UUID, str | None], UUID] = {}
        self.commit_count = 0
        self.rollback_count = 0
        self.fail_enqueue = False
        self._snapshot: dict[tuple[UUID, str | None], UUID] | None = None

    async def __aenter__(self) -> FakeRequestUnitOfWork:
        self._snapshot = deepcopy(self.events)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            await self.rollback()

    async def enqueue_content_page_sync(self, data: RequestContentPageSyncInput) -> UUID:
        if self.fail_enqueue:
            raise RuntimeError("simulated outbox failure")
        return self.events.setdefault((data.social_account_id, data.cursor), uuid4())

    async def commit(self) -> None:
        self.commit_count += 1

    async def rollback(self) -> None:
        self.rollback_count += 1
        if self._snapshot is not None:
            self.events = deepcopy(self._snapshot)


class FakeSocialAccounts:
    def __init__(self, account: SocialAccountRecord | None) -> None:
        self._account = account

    async def find_by_id(self, social_account_id: UUID) -> SocialAccountRecord | None:
        if self._account is not None and self._account.id == social_account_id:
            return self._account
        return None


def account() -> SocialAccountRecord:
    return SocialAccountRecord(
        id=SOCIAL_ACCOUNT_ID,
        creator_id=CREATOR_ID,
        provider="instagram",
        provider_account_id="ig-account",
    )


def command(**overrides: object) -> RequestContentPageSyncInput:
    values: dict[str, object] = {
        "creator_id": CREATOR_ID,
        "social_account_id": SOCIAL_ACCOUNT_ID,
        "cursor": "after-1",
        "page_size": 25,
    }
    values.update(overrides)
    return RequestContentPageSyncInput(**values)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_request_queues_a_safe_provider_neutral_operation_and_coalesces_duplicates() -> None:
    uow = FakeRequestUnitOfWork(account())
    service = RequestContentPageSync(uow)

    first = await service.execute(command())
    second = await service.execute(command())

    assert first.status == "queued"
    assert first.outbox_event_id == second.outbox_event_id
    assert first.social_account_id == SOCIAL_ACCOUNT_ID
    assert uow.commit_count == 2
    assert len(uow.events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("input_data", "kind"),
    (
        (command(creator_id=uuid4()), "social_account_not_owned"),
        (command(page_size=101), "invalid_page_size"),
    ),
)
async def test_request_rejects_invalid_ownership_or_page_size(
    input_data: RequestContentPageSyncInput, kind: str
) -> None:
    service = RequestContentPageSync(FakeRequestUnitOfWork(account()))

    with pytest.raises(ContentPageSyncRequestError, match=kind):
        await service.execute(input_data)


@pytest.mark.asyncio
async def test_request_rejects_missing_account_and_rolls_back_outbox_failure() -> None:
    missing = RequestContentPageSync(FakeRequestUnitOfWork(None))
    with pytest.raises(ContentPageSyncRequestError, match="social_account_not_found"):
        await missing.execute(command())

    uow = FakeRequestUnitOfWork(account())
    uow.fail_enqueue = True
    service = RequestContentPageSync(uow)
    with pytest.raises(RuntimeError, match="simulated outbox failure"):
        await service.execute(command())
    assert uow.events == {}
    assert uow.rollback_count == 1


def test_request_application_code_does_not_import_instagram_or_temporal() -> None:
    source = (  # This keeps orchestration and provider concerns out of the use case.
        __import__("pathlib").Path(__file__).parents[1]
        / "src/app/social/application/content_sync_requests.py"
    ).read_text()
    assert "instagram" not in source.lower()
    assert "temporal" not in source.lower()
