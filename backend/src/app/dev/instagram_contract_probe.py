"""Single-use diagnostic orchestration, deliberately without persistence/session ports."""

import hmac
from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.identity.security import digest, new_secret, valid_secret
from app.infrastructure.platforms.instagram.contract_probe import (
    ContractEvidence,
    InstagramContractProbeProvider,
    PrivateIdentityObservation,
)
from app.infrastructure.platforms.instagram.oauth import INSTAGRAM_REELS_INSIGHTS_SCOPES
from app.social.application.connection_dtos import AuthorizationRequest, OAuthState
from app.social.application.connection_ports import OAuthStateStore
from app.social.application.errors import OAuthStateError

PURPOSE = "instagram_experimental_contract_probe"
BINDING = "instagram-contract-probe-binding"


class InstagramContractProbe:
    def __init__(
        self,
        provider: InstagramContractProbeProvider,
        states: OAuthStateStore,
        redirect_uri: str,
        ttl_seconds: int,
        *,
        purpose: str = PURPOSE,
        generation: int = 0,
    ):
        self.provider, self.states = provider, states
        self.redirect_uri, self.ttl_seconds = redirect_uri, ttl_seconds
        self.purpose, self.generation = purpose, generation

    async def start(self, binding: str) -> str:
        if not valid_secret(binding):
            raise OAuthStateError("Browser binding unavailable")
        state = OAuthState(
            value=new_secret(),
            provider="instagram",
            creator_id=UUID(int=0),
            redirect_uri=self.redirect_uri,
            expires_at=datetime.now(UTC) + timedelta(seconds=self.ttl_seconds),
            purpose=self.purpose,
            authorization_generation=self.generation,
            browser_binding_digest=digest(BINDING, binding),
        )
        url = await self.provider.build_authorization_request(
            AuthorizationRequest(
                state=state.value,
                redirect_uri=self.redirect_uri,
                scopes=INSTAGRAM_REELS_INSIGHTS_SCOPES,
            )
        )
        await self.states.create(state)
        return url.url

    async def complete(self, state: str, code: str, binding: str) -> None:
        await self.complete_observation(state, code, binding)

    async def complete_observation(
        self, state: str, code: str, binding: str
    ) -> PrivateIdentityObservation:
        proof = await self.states.consume(state, now=datetime.now(UTC))
        if (
            proof is None
            or proof.provider != "instagram"
            or proof.purpose != self.purpose
            or proof.redirect_uri != self.redirect_uri
            or proof.creator_id != UUID(int=0)
            or proof.user_id is not None
            or proof.session_id is not None
            or proof.connection_id is not None
            or proof.authorization_generation != self.generation
            or not valid_secret(binding)
            or proof.browser_binding_digest is None
            or not hmac.compare_digest(proof.browser_binding_digest, digest(BINDING, binding))
        ):
            raise OAuthStateError("Authorization unavailable")
        url = await self.provider.build_authorization_request(
            AuthorizationRequest(
                state="",
                redirect_uri=self.redirect_uri,
                scopes=INSTAGRAM_REELS_INSIGHTS_SCOPES,
            )
        )
        evidence = ContractEvidence(
            authorization=self.provider.authorization_shape(
                url.url,
                self.redirect_uri,
                INSTAGRAM_REELS_INSIGHTS_SCOPES,
            )
        )
        return await self.provider.probe(code, self.redirect_uri, evidence)
