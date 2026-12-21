from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from types import TracebackType
from uuid import UUID, uuid4

import pytest

from app.social.application.dtos import SocialAccountRecord
from app.social.application.initial_content_sync_requests import (
    InitialContentSyncRequestError,
    RequestInitialContentSync,
    RequestInitialContentSyncInput,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
SOCIAL_ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")


class FakeInitialRequestUnitOfWork:
    def __init__(self, account: SocialAccountRecord | None) -> None:
        self.social_accounts = FakeSocialAccounts(account)
        self.events: dict[UUID, UUID] = {}
        self.commit_count = 0
        self.rollback_count = 0
        self._snapshot: dict[UUID, UUID] | None = None

    async def __aenter__(self) -> FakeInitialRequestUnitOfWork:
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

    async def enqueue_initial_content_sync(self, data: RequestInitialContentSyncInput) -> UUID:
        return self.events.setdefault(data.social_account_id, uuid4())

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


def command(**overrides: object) -> RequestInitialContentSyncInput:
    values: dict[str, object] = {
        "creator_id": CREATOR_ID,
        "social_account_id": SOCIAL_ACCOUNT_ID,
        "page_size": 25,
        "max_pages": 3,
    }
    values.update(overrides)
    return RequestInitialContentSyncInput(**values)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_request_initial_sync_queues_safe_operation_and_coalesces_duplicates() -> None:
    uow = FakeInitialRequestUnitOfWork(account())
    service = RequestInitialContentSync(uow)

    first = await service.execute(command())
    second = await service.execute(command(max_pages=5))

    assert first.status == "queued"
    assert first.outbox_event_id == second.outbox_event_id
    assert first.social_account_id == SOCIAL_ACCOUNT_ID
    assert uow.commit_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("input_data", "kind"),
    (
        (command(creator_id=uuid4()), "social_account_not_owned"),
        (command(page_size=101), "invalid_page_size"),
        (command(max_pages=101), "invalid_max_pages"),
    ),
)
async def test_request_initial_sync_validates_ownership_and_bounds(
    input_data: RequestInitialContentSyncInput, kind: str
) -> None:
    with pytest.raises(InitialContentSyncRequestError, match=kind):
        await RequestInitialContentSync(FakeInitialRequestUnitOfWork(account())).execute(input_data)


@pytest.mark.asyncio
async def test_request_initial_sync_rejects_missing_account() -> None:
    with pytest.raises(InitialContentSyncRequestError, match="social_account_not_found"):
        await RequestInitialContentSync(FakeInitialRequestUnitOfWork(None)).execute(command())


def test_initial_sync_request_application_code_has_no_platform_or_temporal_import() -> None:
    source = (
        Path(__file__).parents[1]
        / "src/app/social/application/initial_content_sync_requests.py"
    ).read_text()
    assert "instagram" not in source.lower()
    assert "temporal" not in source.lower()
