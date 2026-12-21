"""Bounded current-only observations for Stage 16B, without horizon synthesis."""

from dataclasses import replace

from app.infrastructure.platforms.instagram.oauth import (
    InstagramOAuthAdapterError,
    InstagramOAuthProvider,
)
from app.social.application.content_listing_dtos import ContentPage, ProviderContentItem
from app.social.application.recent_import import CURRENT_METRICS


class InstagramRecentImportProvider(InstagramOAuthProvider):
    async def list_content_page(
        self,
        access_token: str,
        provider_account_id: str,
        *,
        cursor: str | None,
        page_size: int | None,
    ) -> ContentPage:
        page = await super().list_content_page(
            access_token, provider_account_id, cursor=cursor, page_size=page_size
        )
        if page_size is None or len(page.items) + page.skipped_count > page_size:
            raise InstagramOAuthAdapterError("malformed_response")
        items: list[ProviderContentItem] = []
        limited = False
        retry_after = None
        for item in page.items:
            if limited:
                items.append(replace(item, metrics_error="rate_limited"))
                continue
            try:
                metrics = await self.get_content_metrics(access_token, item.provider_content_id)
            except InstagramOAuthAdapterError as error:
                if error.kind == "invalid_token":
                    raise
                if error.kind == "rate_limited":
                    limited, retry_after = True, error.retry_after
                # Metadata is independently authorized. Retain a safe, explicit warning.
                items.append(
                    replace(
                        item,
                        metrics_error=(
                            "rate_limited"
                            if limited
                            else "insights_authorization_failure"
                            if error.kind
                            in {"authentication_or_permission_failure", "permission_denied"}
                            else "insights_temporarily_unavailable"
                            if error.kind
                            in {
                                "timeout",
                                "network_failure",
                                "rate_limited",
                                "provider_unavailable",
                            }
                            else "insights_unavailable"
                        ),
                    )
                )
                continue
            if not all(
                observation.metric_value.is_finite()
                and 0 <= observation.metric_value < 100_000_000_000_000
                for observation in metrics.observations
            ):
                items.append(replace(item, metrics_error="insights_unavailable"))
                continue
            items.append(
                replace(
                    item,
                    current_metrics=tuple(
                        {
                            **{
                                observation.metric_name: observation
                                for observation in item.current_metrics
                            },
                            **{
                                observation.metric_name: observation
                                for observation in metrics.observations
                                if observation.metric_name in CURRENT_METRICS
                            },
                        }.values()
                    ),
                    fetched_at=metrics.fetched_at,
                    raw_payload={**item.raw_payload, "current_insights": metrics.raw_payload},
                )
            )
        return replace(page, items=tuple(items), rate_limited=limited, retry_after=retry_after)
