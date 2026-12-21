"""Provider/vault/database calls stay out of workflow history and orchestration."""

from collections.abc import Callable

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.social.application.errors import ContentSyncError, OAuthProviderError
from app.social.application.recent_import import RecentContentImport
from app.workflows.recent_import import ImportCheckpoint, RecentImportInput, RecentImportPageInput


class RecentImportActivities:
    def __init__(self, service: Callable[[], RecentContentImport]) -> None:
        self._service_factory = service

    @activity.defn(name="recent_import_checkpoint")
    async def checkpoint(self, data: RecentImportInput) -> ImportCheckpoint:
        try:
            pages, full_history, state = await self._service_factory().checkpoint(data.import_id)
            return ImportCheckpoint(pages=pages, full_history=full_history, state=state)
        except Exception:
            raise ApplicationError(
                "Import checkpoint is temporarily unavailable", type="ImportTransientError"
            ) from None

    @activity.defn(name="import_recent_content_page")
    async def page(self, data: RecentImportPageInput) -> str:
        service = self._service_factory()
        try:
            return (await service.page(data.import_id, data.page_number)).status.state
        except ContentSyncError:
            await service.fail(data.import_id, "authorization_required")
            raise ApplicationError(
                "Import needs authorization", type="ImportPermanentError", non_retryable=True
            ) from None
        except OAuthProviderError as error:
            if error.kind == "rate_limited":
                # Persist the provider's minimum delay. Do not let short Temporal retries
                # (or another browser tab) hammer the same account during cooldown.
                await service.fail(data.import_id, error.kind, error.retry_after)
                raise ApplicationError(
                    "Provider rate limit; refresh after cooldown",
                    type="ImportPermanentError",
                    non_retryable=True,
                ) from None
            retryable = error.retryable
            if not retryable:
                category = (
                    "invalid_token"
                    if error.kind == "invalid_token"
                    else "insights_authorization_failure"
                    if error.kind == "insights_authorization_failure"
                    else "authorization_required"
                    if error.kind
                    in {
                        "authentication_or_permission_failure",
                        "invalid_token",
                        "permission_denied",
                    }
                    else "account_restricted"
                    if error.kind == "account_restricted"
                    else "malformed_response"
                    if error.kind == "malformed_response"
                    else "provider_rejected"
                )
                await service.fail(data.import_id, category)
            raise ApplicationError(
                "Content provider unavailable",
                error.kind if retryable else "provider_rejected",
                type="ImportTransientError" if retryable else "ImportPermanentError",
                non_retryable=not retryable,
            ) from None
        except Exception:
            # Keep database parameters and provider payloads out of activity history.
            raise ApplicationError(
                "Import persistence is temporarily unavailable", type="ImportTransientError"
            ) from None

    @activity.defn(name="fail_recent_content_import")
    async def fail(self, data: RecentImportInput) -> None:
        await self._service_factory().fail(
            data.import_id,
            data.failure_kind
            if data.failure_kind
            in {"timeout", "network_failure", "rate_limited", "provider_unavailable"}
            else "temporarily_unavailable",
        )
