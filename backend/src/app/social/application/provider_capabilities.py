"""Capabilities describe provider differences without inventing comparable metrics.

Implement adapters against OAuthProvider, SocialAccountDiscoveryProvider,
ContentListingProvider, ContentMetricsProvider and MediaDownloaderPort. Tokens
remain opaque references; provider SDK types never cross those existing ports.
"""

from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True, kw_only=True)
class ProviderCapabilities:
    platform: str
    account_identifier_namespace: str
    credential_lifecycle: Literal["refresh", "exchange_and_refresh", "reconnect_only"]
    metrics: frozenset[str]
    media_kinds: frozenset[str]
    sync_modes: frozenset[str]
    provider_side_revocation: bool


class CapabilityProvider(Protocol):
    @property
    def capabilities(self) -> ProviderCapabilities: ...
