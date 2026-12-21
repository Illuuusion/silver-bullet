"""Deterministic architectural simulator, not a certified Meta field contract."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.social.application.content_listing_dtos import ContentPage, ProviderContentItem
from app.social.application.errors import OAuthProviderError
from app.social.application.metrics_dtos import ProviderMetricObservation


class MockInstagramContentProvider:
    provider = "instagram"

    def __init__(
        self, *, observed_at: datetime | None = None, revision: int = 0, fault: str | None = None
    ) -> None:
        self.observed_at = observed_at
        self.revision, self.fault = revision, fault

    async def list_content_page(
        self,
        access_token: str,
        provider_account_id: str,
        *,
        cursor: str | None,
        page_size: int | None,
    ) -> ContentPage:
        if access_token != "mock-provider-credential":
            raise OAuthProviderError("authentication_or_permission_failure")
        faults = {
            "timeout": "timeout",
            "4xx": "authentication_or_permission_failure",
            "5xx": "provider_unavailable",
            "rate_limit": "rate_limited",
            "credential": "authentication_or_permission_failure",
        }
        if self.fault in faults:
            raise OAuthProviderError(faults[self.fault])
        if self.fault == "transient" and cursor:
            raise OAuthProviderError("timeout")
        now = self.observed_at or datetime.now(UTC)
        # Publication times stay stable across syncs; only observation clocks advance.
        published = datetime(2026, 9, 30, 9, tzinfo=UTC)
        if now < published:
            published = datetime(2020, 1, 1, tzinfo=UTC)
        ids = ("recent", "captionless", "image", "older", "sparse", "recent", "malformed")
        start = 0 if cursor is None else _offset(cursor)
        size = min(page_size or 5, 20)
        items: list[ProviderContentItem] = []
        for slug in ids[start : start + size]:
            content_id = f"mock-media-{provider_account_id}-{slug}"
            kind = "image" if slug == "image" else "short_video"
            age = timedelta(days=30) if slug == "older" else timedelta(hours=2)
            publication = None if slug == "malformed" else published - age
            values = {
                "views": 1500 if slug == "older" else 120,
                "likes": 75 if slug == "older" else 8,
            }
            if slug != "sparse":
                values["shares"] = 3
            values = {name: value + self.revision for name, value in values.items()}
            metrics = tuple(
                ProviderMetricObservation(
                    metric_name=name,
                    metric_value=Decimal(value),
                    observed_at=now,
                )
                for name, value in values.items()
            )
            caption = None if slug == "captionless" else f"A day in the studio ({slug})"
            items.append(
                ProviderContentItem(
                    provider=self.provider,
                    provider_account_id=provider_account_id,
                    provider_content_id=content_id,
                    kind=kind,
                    caption=caption,
                    permalink=f"https://www.instagram.com/reel/{content_id}/",
                    published_at=publication,
                    duration_seconds=Decimal("18.5"),
                    media_url=f"https://media.example.invalid/{content_id}.mp4",
                    raw_payload={
                        "content_id": content_id,
                        "account_id": provider_account_id,
                        "caption": caption,
                        "published_at": publication.isoformat() if publication else None,
                        "observed_at": now.isoformat(),
                        "metrics": values,
                    },
                    provider_api_version="mock-content-v1",
                    fetched_at=now,
                    current_metrics=metrics,
                )
            )
        following = start + size
        next_cursor = f"mock-cursor:{following}" if following < len(ids) else None
        if self.fault == "repeated_cursor":
            next_cursor = cursor or "mock-cursor:0"
        return ContentPage(items=tuple(items), next_cursor=next_cursor)


def _offset(cursor: str) -> int:
    try:
        prefix, number = cursor.split(":")
        value = int(number)
        if prefix != "mock-cursor" or value < 0 or value > 7:
            raise ValueError
        return value
    except ValueError:
        raise OAuthProviderError("malformed_response") from None
