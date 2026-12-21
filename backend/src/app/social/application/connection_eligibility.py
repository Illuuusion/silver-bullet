"""Current-model authorization eligibility, shared by projections and consumers."""

from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID


class AuthorizationConnection(Protocol):
    @property
    def provider_subject_id(self) -> str | None: ...
    @property
    def provider_issuer(self) -> str | None: ...
    @property
    def social_account_id(self) -> UUID | None: ...
    @property
    def status(self) -> str: ...
    @property
    def access_token_secret_ref(self) -> str | None: ...
    @property
    def access_token_expires_at(self) -> datetime | None: ...


def nonblank_identifier(value: str | None) -> bool:
    return value is not None and bool(value.strip())


def has_verified_principal(connection: AuthorizationConnection) -> bool:
    return nonblank_identifier(connection.provider_issuer) and nonblank_identifier(
        connection.provider_subject_id
    )


def has_usable_authorization(connection: AuthorizationConnection) -> bool:
    """Also used before verified discovery establishes the explicit account link."""
    return (
        has_verified_principal(connection)
        and connection.status == "active"
        and getattr(connection, "credential_kind", None) != "short_lived"
        and bool(connection.access_token_secret_ref)
        and (
            connection.access_token_expires_at is None
            or connection.access_token_expires_at > datetime.now(UTC)
        )
    )


def is_verified_connection(
    connection: AuthorizationConnection, *, account_relation_valid: bool
) -> bool:
    return (
        has_usable_authorization(connection)
        and connection.social_account_id is not None
        and account_relation_valid
    )
