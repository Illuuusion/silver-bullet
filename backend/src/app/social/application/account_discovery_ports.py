from types import TracebackType
from typing import Protocol, Self

from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.connection_ports import SocialConnectionRepository
from app.social.application.ports import ProviderPayloadRepository, SocialAccountRepository


class SocialAccountDiscoveryProvider(Protocol):
    @property
    def provider(self) -> str: ...

    async def discover_account(self, access_token: str) -> DiscoveredProviderAccount: ...


class SocialAccountDiscoveryUnitOfWork(Protocol):
    @property
    def connections(self) -> SocialConnectionRepository: ...

    @property
    def social_accounts(self) -> SocialAccountRepository: ...

    @property
    def provider_payloads(self) -> ProviderPayloadRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...
