"""Serializable contracts shared by deterministic workflows and state activities."""

from dataclasses import dataclass
from uuid import UUID

LOAD_CONTENT_SYNC_STATE_ACTIVITY = "load_content_sync_state"
COMPLETE_CONTENT_SYNC_STATE_ACTIVITY = "complete_content_sync_state"


@dataclass(frozen=True, kw_only=True)
class ContentSyncStateSnapshot:
    latest_known_provider_content_id: str | None


@dataclass(frozen=True, kw_only=True)
class CompleteContentSyncStateInput:
    social_account_id: UUID
    latest_known_provider_content_id: str | None
    pages_processed: int
    created_count: int
    updated_count: int
