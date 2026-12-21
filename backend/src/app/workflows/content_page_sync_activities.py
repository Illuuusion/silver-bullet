"""Temporal activity adapter for the existing provider-neutral content sync use case."""

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.social.application.content_listing import ListAndPersistSocialAccountContentPage
from app.social.application.content_listing_dtos import ListAndPersistSocialAccountContentPageInput
from app.social.application.errors import (
    ContentSyncError,
    OAuthProviderError,
    PersistenceConflictError,
)
from app.workflows.content_page_sync import (
    SYNC_CONTENT_PAGE_ACTIVITY,
    SyncSocialAccountContentPageWorkflowInput,
    SyncSocialAccountContentPageWorkflowResult,
)


class ContentPageSyncActivities:
    """Activity dependencies are constructed by the worker, never by workflow code."""

    def __init__(self, service: ListAndPersistSocialAccountContentPage) -> None:
        self._service = service

    @activity.defn(name=SYNC_CONTENT_PAGE_ACTIVITY)
    async def sync_social_account_content_page(
        self, data: SyncSocialAccountContentPageWorkflowInput
    ) -> SyncSocialAccountContentPageWorkflowResult:
        activity.logger.info(
            "Synchronizing content page for social account %s", data.social_account_id
        )
        try:
            result = await self._service.execute(
                ListAndPersistSocialAccountContentPageInput(
                    creator_id=data.creator_id,
                    social_account_id=data.social_account_id,
                    cursor=data.cursor,
                    page_size=data.page_size,
                )
            )
        except ContentSyncError:
            raise ApplicationError(
                "Content page sync cannot proceed",
                type="ContentSyncPermanentError",
                non_retryable=True,
            ) from None
        except OAuthProviderError as error:
            if error.retryable:
                raise ApplicationError(
                    "Content provider is temporarily unavailable", type="ContentSyncTransientError"
                ) from None
            error_type = (
                "ProviderMalformedResponseError"
                if error.kind == "malformed_response"
                else "ProviderConfigurationError"
            )
            raise ApplicationError(
                "Content provider rejected the synchronization request",
                type=error_type,
                non_retryable=True,
            ) from None
        except PersistenceConflictError:
            # A concurrent idempotent write may resolve on a retry.
            raise ApplicationError(
                "Content page persistence is temporarily unavailable",
                type="ContentSyncTransientError",
            ) from None

        return SyncSocialAccountContentPageWorkflowResult(
            social_account_id=data.social_account_id,
            content_item_ids=tuple(item.id for item in result.content_items),
            next_cursor=result.next_cursor,
            created_count=result.created_count,
            updated_count=result.updated_count,
            completed_at="",
            provider_content_ids=tuple(item.provider_content_id for item in result.content_items),
        )
