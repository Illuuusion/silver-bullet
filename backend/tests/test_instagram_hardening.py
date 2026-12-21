"""Journey regressions: typed failures, metadata survival and generation fences."""

from dataclasses import replace
from decimal import Decimal
from types import TracebackType

import httpx
import pytest

from app.infrastructure.oauth_local import InMemoryTokenVault
from app.infrastructure.platforms.instagram.oauth import (
    HttpxInstagramHttpClient,
    InstagramOAuthAdapterError,
)
from app.infrastructure.platforms.instagram.recent_import import InstagramRecentImportProvider
from app.social.application.errors import ContentSyncError
from app.social.application.metrics import SyncContentMetrics
from test_instagram_oauth_adapter import FakeInstagramHttpClient
from test_metrics_application import (
    FakeMetricsProvider,
    FakeMetricUow,
    active_connection,
    command,
    metrics_result,
    social_account,
)
from test_production_credential_upgrade import config


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,body,kind,retry",
    [
        (429, {}, "rate_limited", True),
        (503, {}, "provider_unavailable", True),
        (400, {"error": {"is_transient": True}}, "provider_unavailable", True),
        (200, {"error": {"code": 4}}, "rate_limited", True),
        (400, {"error": {"code": 190, "is_transient": True}}, "invalid_token", False),
        (403, {"error": {"code": 10}}, "permission_denied", False),
        (400, {"error": {"code": 368}}, "account_restricted", False),
    ],
)
async def test_http_error_contract_and_bounded_safe_read_retry(
    status: int, body: dict[str, object], kind: str, retry: bool
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, json=body)

    client = HttpxInstagramHttpClient(timeout_seconds=1, transport=httpx.MockTransport(handler))
    with pytest.raises(InstagramOAuthAdapterError) as failure:
        await client.request_json("GET", "https://graph.instagram.com/v25.0/1/media")
    assert failure.value.kind == kind
    assert failure.value.retryable == retry
    assert calls == (2 if retry and kind != "rate_limited" else 1)


@pytest.mark.asyncio
async def test_authorization_code_post_is_never_retried_even_on_timeout() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("private-code private-token", request=request)

    client = HttpxInstagramHttpClient(timeout_seconds=1, transport=httpx.MockTransport(handler))
    with pytest.raises(InstagramOAuthAdapterError, match="timeout") as failure:
        await client.request_json(
            "POST", "https://api.instagram.com/oauth/access_token", data={"code": "private-code"}
        )
    assert calls == 1
    assert "private-code" not in str(failure.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    ["permission_denied", "timeout", "provider_unavailable", "rate_limited", "malformed_response"],
)
async def test_insights_failure_does_not_discard_any_media(kind: str) -> None:
    media: dict[str, object] = {
        "data": [
            {
                "id": str(i),
                "media_type": "VIDEO",
                "media_product_type": "REELS",
                "timestamp": "2026-01-01T00:00:00Z",
            }
            for i in range(2)
        ]
    }

    class Provider(InstagramRecentImportProvider):
        async def get_content_metrics(self, access_token: str, provider_content_id: str):
            if provider_content_id == "0":
                raise InstagramOAuthAdapterError(kind)
            return metrics_result()

    page = await Provider(config(), FakeInstagramHttpClient([media])).list_content_page(
        "private-token", "account", cursor=None, page_size=5
    )
    assert len(page.items) == 2
    assert page.items[0].metrics_error is not None
    assert not page.items[0].current_metrics
    if kind == "rate_limited":
        assert page.rate_limited and not page.items[1].current_metrics
    else:
        assert page.items[1].current_metrics


@pytest.mark.asyncio
async def test_total_watch_time_is_retained_and_terminal_cursor_does_not_repeat() -> None:
    payload: dict[str, object] = {
        "data": [
            {
                "id": "1",
                "media_type": "VIDEO",
                "media_product_type": "REELS",
                "timestamp": "2026-01-01T00:00:00Z",
            }
        ],
        "paging": {"cursors": {"after": "terminal"}},
    }
    insights: dict[str, object] = {
        "data": [
            {"name": "ig_reels_video_view_total_time", "values": [{"value": 1234}]},
            {"name": "ig_reels_avg_watch_time", "values": [{"value": 125}]},
            {"name": "reach", "values": [{"value": None}]},
        ]
    }
    page = await InstagramRecentImportProvider(
        config(), FakeInstagramHttpClient([payload, insights])
    ).list_content_page("private-token", "account", cursor=None, page_size=5)
    assert page.next_cursor is None
    assert {o.metric_name: o.metric_value for o in page.items[0].current_metrics} == {
        "watch_time_total_ms": Decimal(1234),
        "watch_time_average_ms": Decimal(125),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["generation", "disconnect"])
async def test_metrics_provider_response_cannot_write_after_reconnect(change: str) -> None:
    account, vault = social_account(), InMemoryTokenVault()
    reference = await vault.store("credential")
    connection = replace(active_connection(account), access_token_secret_ref=reference)

    class GuardedUow(FakeMetricUow):
        entered = False

        async def __aenter__(self) -> "GuardedUow":
            assert not self.entered, "reentrant UoW"
            self.entered = True
            await super().__aenter__()
            return self

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            await super().__aexit__(exc_type, exc_value, traceback)
            self.entered = False

    uow = GuardedUow(account, connection)

    class RacingProvider(FakeMetricsProvider):
        async def get_content_metrics(self, access_token: str, provider_content_id: str):
            assert not uow.entered, "provider I/O under transaction"
            uow.connection = (
                replace(
                    connection, authorization_generation=connection.authorization_generation + 1
                )
                if change == "generation"
                else None
            )
            return metrics_result()

    with pytest.raises(ContentSyncError):
        await SyncContentMetrics(vault, RacingProvider(metrics_result()), uow).execute(
            command(account)
        )
    assert not uow.snapshots and not uow.payloads
    assert uow.commit_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "100000000000000"])
async def test_metrics_values_are_validated_before_write(value: str) -> None:
    account, vault = social_account(), InMemoryTokenVault()
    reference = await vault.store("credential")
    uow = FakeMetricUow(
        account, replace(active_connection(account), access_token_secret_ref=reference)
    )
    result = metrics_result()
    result = replace(
        result, observations=(replace(result.observations[0], metric_value=Decimal(value)),)
    )
    with pytest.raises(ContentSyncError, match="invalid_metric_observation"):
        await SyncContentMetrics(vault, FakeMetricsProvider(result), uow).execute(command(account))
    assert not uow.payloads and not uow.snapshots


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        "timeout",
        "network_failure",
        "rate_limited",
        "provider_unavailable",
        "invalid_token",
        "permission_denied",
        "account_restricted",
        "malformed_response",
    ],
)
async def test_activity_retry_and_persisted_failure_contract(kind: str) -> None:
    from uuid import UUID, uuid4

    from temporalio.exceptions import ApplicationError

    from app.social.application.recent_import import RecentContentImport
    from app.social.application.recent_import_dtos import ImportProgress
    from app.workflows.recent_import import RecentImportInput, RecentImportPageInput
    from app.workflows.recent_import_activities import RecentImportActivities

    class FailingImport(RecentContentImport):
        def __init__(self) -> None:
            self.failures: list[str] = []

        async def page(self, import_id: UUID, page_number: int) -> ImportProgress:
            raise InstagramOAuthAdapterError(kind)

        async def fail(self, import_id: UUID, error: str, retry_after: float | None = None) -> None:
            self.failures.append(error)

    service = FailingImport()
    activities = RecentImportActivities(lambda: service)
    identity = uuid4()
    retryable = kind in {"timeout", "network_failure", "provider_unavailable"}
    with pytest.raises(ApplicationError) as failure:
        await activities.page(RecentImportPageInput(import_id=identity, page_number=0))
    assert failure.value.non_retryable is not retryable
    if retryable:
        assert not service.failures
        assert failure.value.details == (kind,)
        await activities.fail(RecentImportInput(import_id=identity, failure_kind=kind))
        assert service.failures == [kind]
    else:
        assert service.failures == [{"permission_denied": "authorization_required"}.get(kind, kind)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        None,
        "file:///etc/passwd",
        "https://user:password@example.com/a",
        "x" * 2049,
        "https://[broken",
    ],
)
async def test_invalid_optional_cover_cannot_discard_reel_metadata(url: str | None) -> None:
    from app.infrastructure.platforms.instagram.oauth import InstagramOAuthProvider

    media: dict[str, object] = {
        "data": [
            {
                "id": "1",
                "media_type": "VIDEO",
                "media_product_type": "REELS",
                "timestamp": "2026-01-01T00:00:00Z",
                "thumbnail_url": url,
            }
        ]
    }
    page = await InstagramOAuthProvider(
        config(), FakeInstagramHttpClient([media])
    ).list_content_page("token", "account", cursor=None, page_size=5)
    assert len(page.items) == 1
    assert page.items[0].thumbnail_url is None


def test_session_conflict_is_distinct_from_expired_or_consumed_oauth_state() -> None:
    from app.api.oauth_requests import oauth_failure
    from app.social.application.errors import OAuthStateError

    assert oauth_failure(OAuthStateError("Session unavailable")).detail == "session_conflict"
    assert (
        oauth_failure(OAuthStateError("Authorization has been superseded")).detail
        == "connection_conflict"
    )
    assert oauth_failure(OAuthStateError("Authorization is unavailable")).detail == "invalid_state"
