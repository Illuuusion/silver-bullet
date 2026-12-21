"""Provider contract tests require no real credentials or network calls."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.infrastructure.platforms.instagram.mock_content import MockInstagramContentProvider
from app.social.application.errors import OAuthProviderError
from app.social.application.recent_import import is_eligible_import_content
from app.social.application.recent_import_dtos import ImportPolicy

NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)
TOKEN = "mock-provider-credential"
ACCOUNT = "mock-account-test"
pytestmark = pytest.mark.asyncio


async def test_pages_duplicates_optional_metrics_and_stable_identity() -> None:
    provider = MockInstagramContentProvider(observed_at=NOW)
    first = await provider.list_content_page(TOKEN, ACCOUNT, cursor=None, page_size=5)
    assert first.next_cursor and len(first.items) == 5
    second = await provider.list_content_page(TOKEN, ACCOUNT, cursor=first.next_cursor, page_size=5)
    assert second.next_cursor is None
    assert first.items[0].provider_content_id == second.items[0].provider_content_id
    assert first.items[1].caption is None
    assert not is_eligible_import_content(first.items[2])  # An image is not a Reel.
    assert not is_eligible_import_content(second.items[1])  # Missing publication time is explicit.
    assert {value.metric_name for value in first.items[4].current_metrics} == {"views", "likes"}
    empty = await provider.list_content_page(TOKEN, ACCOUNT, cursor="mock-cursor:7", page_size=5)
    assert not empty.items and empty.next_cursor is None
    changed = MockInstagramContentProvider(observed_at=NOW, revision=8)
    later = await changed.list_content_page(TOKEN, ACCOUNT, cursor=None, page_size=5)
    assert later.items[0].provider_content_id == first.items[0].provider_content_id
    assert (
        later.items[0].current_metrics[0].metric_value
        > first.items[0].current_metrics[0].metric_value
    )
    repeated = MockInstagramContentProvider(observed_at=NOW, fault="repeated_cursor")
    stalled = await repeated.list_content_page(TOKEN, ACCOUNT, cursor="mock-cursor:0", page_size=5)
    assert stalled.next_cursor == "mock-cursor:0"


@pytest.mark.parametrize(
    "fault,kind",
    [
        ("timeout", "timeout"),
        ("4xx", "authentication_or_permission_failure"),
        ("5xx", "provider_unavailable"),
        ("credential", "authentication_or_permission_failure"),
        ("rate_limit", "rate_limited"),
    ],
)
async def test_provider_errors_are_safe(fault: str, kind: str) -> None:
    with pytest.raises(OAuthProviderError) as failure:
        await MockInstagramContentProvider(fault=fault).list_content_page(
            TOKEN, ACCOUNT, cursor=None, page_size=5
        )
    assert failure.value.kind == kind
    assert TOKEN not in str(failure.value)


async def test_credentials_cursor_and_malformed_fields() -> None:
    provider = MockInstagramContentProvider(observed_at=NOW)
    for token, cursor in (("invalid", None), (TOKEN, "wrong:abc")):
        with pytest.raises(OAuthProviderError):
            await provider.list_content_page(token, ACCOUNT, cursor=cursor, page_size=5)
    item = (await provider.list_content_page(TOKEN, ACCOUNT, cursor=None, page_size=5)).items[0]
    assert is_eligible_import_content(item)
    for malformed in (
        replace(item, provider_content_id=""),
        replace(item, published_at=None),
        replace(item, published_at=NOW.replace(tzinfo=None)),
        replace(item, published_at=datetime(2090, 1, 1, tzinfo=UTC)),
        replace(item, published_at=datetime(1900, 1, 1, tzinfo=UTC)),
        replace(
            item, current_metrics=(replace(item.current_metrics[0], metric_value=Decimal("NaN")),)
        ),
    ):
        assert not is_eligible_import_content(malformed)
    with pytest.raises(ValueError):
        ImportPolicy(max_items=51)
    with pytest.raises(ValueError):
        ImportPolicy(max_pages=11)
