"""Safe durable state and bounded policy for the browser's first content import."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True, kw_only=True)
class ImportPolicy:
    max_items: int = 10
    max_pages: int = 5
    page_size: int = 5
    catalog_only: bool = False
    full_history: bool = False

    def __post_init__(self) -> None:
        if not (
            1 <= self.max_items <= 50 and 1 <= self.max_pages <= 10 and 1 <= self.page_size <= 20
        ):
            raise ValueError("Invalid bounded import policy")
        if self.full_history and not self.catalog_only:
            raise ValueError("Full history requires catalog-only import")


@dataclass(frozen=True, kw_only=True)
class ImportStatus:
    import_id: UUID | None
    state: str
    discovered: int = 0
    imported: int = 0
    created: int = 0
    skipped: int = 0
    queued_for_analysis: int = 0
    pages: int = 0
    metrics_available: bool = False
    error: str | None = None
    recovery_available: bool = False
    last_success_at: datetime | None = None
    continuation_available: bool = False
    catalog_only: bool = False
    history_complete: bool = False
    retry_at: datetime | None = None
    full_history: bool = False
    oldest_found_at: datetime | None = None
    checkpoint_at: datetime | None = None
    coverage_error: str | None = None


@dataclass(frozen=True, kw_only=True)
class ImportProgress:
    status: ImportStatus
    creator_id: UUID
    social_account_id: UUID
    connection_id: UUID
    authorization_generation: int
    policy: ImportPolicy
    seen_ids: tuple[str, ...] = ()
    cursor_hashes: tuple[str, ...] = ()
    next_cursor: str | None = None
