class IngestionPersistenceError(Exception):
    """Base exception for meaningful persistence failures at the application boundary."""


class UnsupportedCanonicalValueError(IngestionPersistenceError):
    """Raised when normalized data cannot be represented by the current canonical schema."""


class PersistenceConflictError(IngestionPersistenceError):
    """Raised when a database identity conflict cannot be resolved safely."""


class OAuthStateError(Exception):
    """Raised when an OAuth authorization attempt cannot be safely completed."""


TRANSIENT_PROVIDER_ERRORS = frozenset(
    {"timeout", "network_failure", "rate_limited", "provider_unavailable"}
)


class OAuthProviderError(Exception):
    """Sanitized provider failure at the OAuth application boundary."""

    def __init__(self, kind: str, *, retry_after: float | None = None) -> None:
        self.kind = kind
        self.retry_after = retry_after
        super().__init__(f"OAuth provider failure: {kind}")

    @property
    def retryable(self) -> bool:
        return self.kind in TRANSIENT_PROVIDER_ERRORS


class OAuthStateStoreUnavailableError(Exception):
    """Raised when ephemeral OAuth state storage is unavailable."""


class AccountDiscoveryError(Exception):
    """Raised when a connection cannot safely produce a canonical social account."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(f"Account discovery failed: {kind}")


class ContentSyncError(Exception):
    """Raised when a canonical content page cannot be safely synchronized."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(f"Content synchronization failed: {kind}")
