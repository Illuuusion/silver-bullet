from types import TracebackType
from uuid import UUID, uuid4

import pytest

from app.social.application.content_metrics_sync_requests import (
    RequestContentMetricsSync,
    RequestContentMetricsSyncInput,
)
from app.social.application.dtos import SocialAccountRecord
from app.social.application.initial_content_sync_requests import InitialContentSyncRequestError

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")


class Accounts:
    def __init__(self, account: SocialAccountRecord | None) -> None:
        self.account = account

    async def find_by_id(self, social_account_id: UUID) -> SocialAccountRecord | None:
        return (
            self.account
            if self.account is not None and social_account_id == self.account.id
            else None
        )


class Uow:
    def __init__(self, account: SocialAccountRecord | None, fail: bool = False) -> None:
        self.social_accounts = Accounts(account)
        self.calls: list[RequestContentMetricsSyncInput] = []
        self.committed = self.rolled_back = 0
        self.fail = fail

    async def __aenter__(self) -> "Uow":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            self.rolled_back += 1

    async def enqueue_content_metrics_sync(self, data: RequestContentMetricsSyncInput) -> UUID:
        self.calls.append(data)
        if self.fail:
            raise RuntimeError("persistence")
        return UUID("bda408dd-917f-495d-b7ec-e3f83d6ebad6")

    async def commit(self) -> None:
        self.committed += 1


def account() -> SocialAccountRecord:
    return SocialAccountRecord(
        id=ACCOUNT_ID, creator_id=CREATOR_ID, provider="instagram", provider_account_id="ig"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("max_items", [1, 50])
async def test_request_metrics_sync_enqueues_safe_operation(max_items: int) -> None:
    uow = Uow(account())
    result = await RequestContentMetricsSync(uow).execute(
        RequestContentMetricsSyncInput(
            creator_id=CREATOR_ID, social_account_id=ACCOUNT_ID, max_items=max_items
        )
    )
    assert result.status == "queued" and result.social_account_id == ACCOUNT_ID
    assert uow.calls[0].max_items == max_items and uow.committed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("max_items", [0, 51])
async def test_request_metrics_sync_rejects_invalid_bounds(max_items: int) -> None:
    with pytest.raises(InitialContentSyncRequestError, match="invalid_max_items"):
        await RequestContentMetricsSync(Uow(account())).execute(
            RequestContentMetricsSyncInput(
                creator_id=CREATOR_ID, social_account_id=ACCOUNT_ID, max_items=max_items
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "creator_id, expected",
    [(CREATOR_ID, "social_account_not_found"), (uuid4(), "social_account_not_owned")],
)
async def test_request_metrics_sync_validates_account_before_enqueue(
    creator_id: UUID, expected: str
) -> None:
    uow = Uow(None if expected.endswith("not_found") else account())
    with pytest.raises(InitialContentSyncRequestError, match=expected):
        await RequestContentMetricsSync(uow).execute(
            RequestContentMetricsSyncInput(creator_id=creator_id, social_account_id=ACCOUNT_ID)
        )
    assert not uow.calls
