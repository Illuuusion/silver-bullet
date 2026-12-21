from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.social.application.connection_dtos import ProviderIdentity
from app.social.application.dtos import SocialAccountRecord


@dataclass(frozen=True, kw_only=True)
class DiscoveredProviderAccount:
    provider: str
    provider_account_id: str
    handle: str | None
    display_name: str | None
    account_type: str | None
    raw_payload: dict[str, object]
    provider_api_version: str | None
    fetched_at: datetime
    identity: ProviderIdentity | None = None
    identifier_namespace: str = "provider-account"


@dataclass(frozen=True, kw_only=True)
class DiscoveredSocialAccountResult:
    social_account: SocialAccountRecord
    provider: str
    handle: str | None
    provider_payload_id: UUID
