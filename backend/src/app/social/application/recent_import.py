"""Bounded provider-neutral import. External calls precede short atomic page writes."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

from app.social.application.connection_dtos import ConnectionRecord
from app.social.application.connection_ports import TokenVault
from app.social.application.content_listing import ListAndPersistSocialAccountContentPage
from app.social.application.content_listing_dtos import ProviderContentItem
from app.social.application.content_listing_ports import ContentListingProvider
from app.social.application.dtos import (
    NormalizedMetricSnapshot,
    ProviderPayloadInput,
    SocialAccountRecord,
)
from app.social.application.errors import ContentSyncError, OAuthProviderError
from app.social.application.recent_import_dtos import ImportPolicy, ImportProgress, ImportStatus
from app.social.application.recent_import_ports import RecentImportUnitOfWork

# Existing comparable raw metric vocabulary; absent provider values stay absent.
CURRENT_METRICS = frozenset(
    {
        "views",
        "reach",
        "likes",
        "comments",
        "shares",
        "saves",
        "watch_time_average_ms",
        "watch_time_total_ms",
    }
)
DEFAULT_IMPORT_POLICY = ImportPolicy()


class RecentContentImport:
    def __init__(
        self,
        vault: TokenVault,
        provider: ContentListingProvider,
        uow: RecentImportUnitOfWork,
        *,
        basic_scope: str,
        insights_scope: str,
        policy: ImportPolicy = DEFAULT_IMPORT_POLICY,
        require_durable_credential: bool = False,
    ) -> None:
        self._vault, self._provider, self._uow = vault, provider, uow
        self._basic_scope, self._insights_scope, self._policy = basic_scope, insights_scope, policy
        self._require_durable_credential = require_durable_credential
        self._writer = ListAndPersistSocialAccountContentPage(vault, provider, uow)

    async def start(
        self,
        creator_id: UUID,
        account_id: UUID,
        *,
        max_items: int | None = None,
        continue_older: bool = False,
        catalog_only: bool = False,
        full_history: bool = False,
    ) -> ImportStatus:
        if full_history and not catalog_only:
            raise ContentSyncError("invalid_import_depth")
        policy = replace(self._policy, catalog_only=catalog_only, full_history=full_history)
        if max_items is not None:
            if type(max_items) is not int or not 1 <= max_items <= min(
                policy.max_items, policy.max_pages * policy.page_size
            ):
                raise ContentSyncError("invalid_import_depth")
            policy = replace(
                policy, max_items=max_items, page_size=min(policy.page_size, max_items)
            )
        async with self._uow:
            await self._uow.lock_account(creator_id, account_id)
            _, connection = await self._context(creator_id, account_id)
            current = await self._uow.latest(account_id)
            if current.retry_at is not None and current.retry_at > datetime.now(UTC):
                raise ContentSyncError("rate_limited")
            if current.state == "importing":
                assert current.import_id is not None
                progress = await self._uow.load_import(current.import_id)
                if (
                    not current.recovery_available
                    and progress.authorization_generation == connection.authorization_generation
                ):
                    return current
                await self._uow.save_progress(
                    replace(
                        progress,
                        status=replace(
                            current,
                            state="partial" if current.imported else "failed",
                            error="interrupted",
                        ),
                    )
                )
            cursor = None
            prior_hashes: tuple[str, ...] = ()
            resume = None
            if full_history and current.full_history and current.import_id is not None:
                prior = await self._uow.load_import(current.import_id)
                if (
                    prior.connection_id == connection.id
                    and prior.authorization_generation == connection.authorization_generation
                    and prior.next_cursor is not None
                    and current.error != "pagination_stalled"
                ):
                    resume = prior
                    cursor, prior_hashes = prior.next_cursor, prior.cursor_hashes
            if continue_older and resume is None:
                if current.import_id is None or not current.continuation_available:
                    raise ContentSyncError("continuation_unavailable")
                prior = await self._uow.load_import(current.import_id)
                self._generation(prior, connection)
                if prior.policy.catalog_only != catalog_only:
                    raise ContentSyncError("continuation_unavailable")
                cursor = prior.next_cursor
                prior_hashes = prior.cursor_hashes
            result = await self._uow.create_import(
                creator_id,
                account_id,
                connection.id,
                connection.authorization_generation,
                self._insights_scope in connection.granted_scopes,
                policy,
            )
            if cursor:
                assert result.import_id is not None
                progress = await self._uow.load_import(result.import_id)
                await self._uow.save_progress(
                    replace(
                        progress,
                        next_cursor=cursor,
                        cursor_hashes=prior_hashes,
                        status=replace(
                            progress.status,
                            **(
                                {
                                    "pages": resume.status.pages,
                                    "discovered": resume.status.discovered,
                                    "imported": resume.status.imported,
                                    "created": resume.status.created,
                                    "skipped": resume.status.skipped,
                                    "oldest_found_at": resume.status.oldest_found_at,
                                    "checkpoint_at": resume.status.checkpoint_at,
                                    "coverage_error": resume.status.coverage_error,
                                    "error": resume.status.coverage_error,
                                }
                                if resume
                                else {}
                            ),
                        ),
                    )
                )
            await self._uow.commit()
            return replace(
                result,
                **(
                    {
                        "pages": resume.status.pages,
                        "imported": resume.status.imported,
                        "discovered": resume.status.discovered,
                        "created": resume.status.created,
                        "oldest_found_at": resume.status.oldest_found_at,
                        "checkpoint_at": resume.status.checkpoint_at,
                    }
                    if resume
                    else {}
                ),
            )

    async def status(self, creator_id: UUID, account_id: UUID) -> ImportStatus:
        async with self._uow:
            account = await self._uow.social_accounts.find_by_id(account_id)
            if account is None or account.creator_id != creator_id:
                raise ContentSyncError("social_account_not_owned")
            result = await self._uow.latest(account_id)
            if result.import_id is not None:
                progress = await self._uow.load_import(result.import_id)
                connection = await self._uow.connections.find_active_by_social_account(
                    creator_id, account.provider, account_id
                )
                if connection is None or (
                    connection.id != progress.connection_id
                    or connection.authorization_generation != progress.authorization_generation
                ):
                    return replace(result, history_complete=False, continuation_available=False)
            return result

    async def page(self, import_id: UUID, page_number: int) -> ImportProgress:
        async with self._uow:
            progress = await self._uow.load_import(import_id)
            if progress.status.state != "importing" or page_number < progress.status.pages:
                return progress
            if page_number != progress.status.pages:
                raise ContentSyncError("invalid_import_page")
            account, connection = await self._context(
                progress.creator_id, progress.social_account_id
            )
            self._generation(progress, connection)
        assert connection.access_token_secret_ref is not None
        token = await self._vault.retrieve(connection.access_token_secret_ref)
        if token is None:
            raise ContentSyncError("access_token_unavailable")
        page = await self._provider.list_content_page(
            token,
            account.provider_account_id,
            cursor=progress.next_cursor,
            page_size=min(
                progress.policy.page_size,
                progress.policy.page_size
                if progress.policy.full_history
                else progress.policy.max_items - progress.status.imported,
            ),
        )
        if (
            page.skipped_count < 0
            or len(page.items) + page.skipped_count > progress.policy.page_size
        ):
            raise OAuthProviderError("malformed_response")
        if page.next_cursor is not None and (not page.next_cursor or len(page.next_cursor) > 2048):
            raise OAuthProviderError("malformed_response")

        async with self._uow:
            # Lock order matches connection replacement: Creator, account, import.
            await self._uow.lock_account(progress.creator_id, progress.social_account_id)
            progress = await self._uow.load_import(import_id)
            if progress.status.state != "importing" or page_number < progress.status.pages:
                return progress
            account, connection = await self._context(
                progress.creator_id, progress.social_account_id
            )
            self._generation(progress, connection)
            seen: set[str] = set() if progress.policy.full_history else set(progress.seen_ids)
            count = progress.status
            discovered, imported, created, skipped, queued = (
                count.discovered,
                count.imported,
                count.created,
                count.skipped + page.skipped_count,
                count.queued_for_analysis,
            )
            discovered += len(page.items) + page.skipped_count
            references: list[tuple[UUID, str, str]] = []
            metrics_error = count.coverage_error or (
                None if progress.policy.full_history else count.error
            )
            oldest = count.oldest_found_at
            for item in page.items:
                if (
                    item.provider != account.provider
                    or item.provider_account_id != account.provider_account_id
                ):
                    raise ContentSyncError("provider_account_mismatch")
                if item.provider_content_id in seen:
                    skipped += 1
                    continue
                seen.add(item.provider_content_id)
                if not is_eligible_import_content(item):
                    skipped += 1
                    continue
                if not progress.policy.full_history and imported >= progress.policy.max_items:
                    skipped += 1
                    continue
                record, was_created = await self._writer.upsert_item(account, item)
                payload = await self._writer.persist_payload(account.id, record.id, item)
                if item.media_url is not None:
                    references.append((record.id, "video", item.media_url))
                    queued += int(was_created and not progress.policy.catalog_only)
                if item.thumbnail_url is not None:
                    references.append((record.id, "image", item.thumbnail_url))
                if item.metrics_error:
                    metrics_error = item.metrics_error
                if item.current_metrics:
                    for observation in item.current_metrics:
                        if (
                            self._insights_scope not in connection.granted_scopes
                            and observation.metric_name not in {"likes", "comments"}
                        ):
                            continue
                        existing = await self._uow.metric_snapshots.find_by_observation(
                            record.id,
                            observation.metric_name,
                            observation.observed_at,
                        )
                        if existing is None:
                            await self._uow.metric_snapshots.create(
                                record.id,
                                payload.id,
                                NormalizedMetricSnapshot(
                                    metric_name=observation.metric_name,
                                    metric_value=observation.metric_value,
                                    observed_at=observation.observed_at,
                                    fetched_at=item.fetched_at,
                                    provider_payload=ProviderPayloadInput(
                                        provider=item.provider,
                                        resource_type="content",
                                        external_id=item.provider_content_id,
                                        payload=item.raw_payload,
                                        provider_api_version=item.provider_api_version,
                                        fetched_at=item.fetched_at,
                                    ),
                                ),
                            )
                if item.published_at is not None:
                    oldest = min(oldest, item.published_at) if oldest else item.published_at
                imported += 1
                created += int(was_created)
            await self._uow.content_media_references.acquire_reference_slots(
                (item_id, kind) for item_id, kind, _ in references
            )
            for item_id, kind, source_url in references:
                await self._uow.content_media_references.upsert_reference(
                    item_id,
                    kind,
                    source_url,
                    slot_lock_held=True,
                    **(
                        {"acquire": False}
                        if progress.policy.catalog_only
                        else {}
                    ),
                )
            hashes = list(progress.cursor_hashes)
            next_hash = sha256(page.next_cursor.encode()).hexdigest() if page.next_cursor else None
            repeated = next_hash is not None and next_hash in hashes
            if next_hash:
                hashes.append(next_hash)
            pages = count.pages + 1
            state, error = "importing", metrics_error
            if repeated:
                state, error = "partial", "pagination_stalled"
            elif page.rate_limited:
                state, error = "partial", "rate_limited"
            elif page.next_cursor is None:
                state = "partial" if progress.policy.full_history and metrics_error else "completed"
            elif not progress.policy.full_history and (
                imported >= progress.policy.max_items or pages >= progress.policy.max_pages
            ):
                state = "completed"  # Successful bounded selection, not a complete account crawl.
            result = replace(
                progress,
                status=replace(
                    count,
                    state=state,
                    error=error,
                    coverage_error=metrics_error,
                    oldest_found_at=oldest,
                    checkpoint_at=datetime.now(UTC),
                    metrics_available=count.metrics_available and not bool(metrics_error),
                    pages=pages,
                    discovered=discovered,
                    imported=imported,
                    created=created,
                    skipped=skipped,
                    queued_for_analysis=queued,
                ),
                seen_ids=() if progress.policy.full_history else tuple(sorted(seen)),
                cursor_hashes=tuple(hashes[-256:] if progress.policy.full_history else hashes),
                next_cursor=page.next_cursor,
            )
            await self._uow.save_progress(result)
            if page.rate_limited:
                await self._uow.set_retry_at(
                    import_id,
                    datetime.now(UTC) + timedelta(seconds=max(60, page.retry_after or 60)),
                )
            await self._uow.commit()
            return result

    async def checkpoint(self, import_id: UUID) -> tuple[int, bool, str]:
        async with self._uow:
            progress = await self._uow.load_import(import_id)
            return progress.status.pages, progress.policy.full_history, progress.status.state

    async def pause(self, creator_id: UUID, account_id: UUID) -> ImportStatus:
        async with self._uow:
            await self._uow.lock_account(creator_id, account_id)
            current = await self._uow.latest(account_id)
            if current.state == "importing" and current.catalog_only and current.import_id:
                progress = await self._uow.load_import(current.import_id)
                await self._uow.save_progress(
                    replace(
                        progress, status=replace(current, state="paused", error="paused_by_user")
                    )
                )
                await self._uow.commit()
                return replace(current, state="paused", error="paused_by_user")
            return current

    async def fail(self, import_id: UUID, error: str, retry_after: float | None = None) -> None:
        async with self._uow:
            progress = await self._uow.load_import(import_id)
        async with self._uow:
            await self._uow.lock_account(progress.creator_id, progress.social_account_id)
            progress = await self._uow.load_import(import_id)
            if progress.status.state == "importing":
                if error == "invalid_token":
                    await self._uow.invalidate_authorization(
                        progress.connection_id, progress.authorization_generation
                    )
                await self._uow.save_progress(
                    replace(
                        progress,
                        status=replace(
                            progress.status,
                            state="partial" if progress.status.pages else "failed",
                            error=error,
                        ),
                    )
                )
                if error == "rate_limited":
                    await self._uow.set_retry_at(
                        import_id, datetime.now(UTC) + timedelta(seconds=max(60, retry_after or 60))
                    )
                await self._uow.commit()

    async def _context(
        self, creator_id: UUID, account_id: UUID
    ) -> tuple[SocialAccountRecord, ConnectionRecord]:
        account = await self._uow.social_accounts.find_by_id(account_id)
        if account is None or account.creator_id != creator_id:
            raise ContentSyncError("social_account_not_owned")
        if account.provider != self._provider.provider:
            raise ContentSyncError("provider_mismatch")
        connection = await self._uow.connections.find_active_by_social_account(
            creator_id, account.provider, account_id
        )
        if connection is None or self._basic_scope not in connection.granted_scopes:
            raise ContentSyncError("authorization_required")
        if self._require_durable_credential and (
            connection.credential_kind != "long_lived"
            or connection.credential_issued_at is None
            or connection.access_token_expires_at is None
            or connection.access_token_expires_at <= datetime.now(UTC)
        ):
            raise ContentSyncError("authorization_required")
        return account, connection

    @staticmethod
    def _generation(progress: ImportProgress, connection: ConnectionRecord) -> None:
        if (
            connection.id != progress.connection_id
            or connection.authorization_generation != progress.authorization_generation
        ):
            raise ContentSyncError("authorization_required")


def is_eligible_import_content(item: ProviderContentItem) -> bool:
    published = item.published_at
    if (
        not item.provider_content_id.strip()
        or len(item.provider_content_id) > 255
        or item.kind != "short_video"
    ):
        return False
    if published is None or published.tzinfo is None or published.utcoffset() is None:
        return False
    if (
        item.fetched_at.tzinfo is None
        or not datetime(2010, 1, 1, tzinfo=UTC) <= published <= item.fetched_at
    ):
        return False
    return all(
        value.metric_name in CURRENT_METRICS
        and value.metric_value.is_finite()
        and value.metric_value >= 0
        and value.metric_value < 100_000_000_000_000
        and value.observed_at.tzinfo is not None
        and value.observed_at.utcoffset() is not None
        and published <= value.observed_at <= item.fetched_at
        for value in item.current_metrics
    )
