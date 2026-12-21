"""Bounded credential evidence collection; never persists or activates a connection."""

import asyncio
from dataclasses import asdict, dataclass, replace

from app.infrastructure.platforms.instagram.oauth import (
    HttpxInstagramHttpClient,
    InstagramHttpClient,
    InstagramOAuthAdapterError,
    InstagramOAuthConfig,
    InstagramOAuthProvider,
    required_access_token,
    required_long_token_lifetime,
)


@dataclass(frozen=True)
class UpgradeEvidence:
    exchange_http_success: bool = False
    response_field_names: tuple[str, ...] = ()
    access_token_present: bool = False
    token_type_valid: bool = False
    expires_in_present: bool = False
    expires_in_type: str = "absent"
    expiry_consistent_with_60_days: bool = False
    returned_token_same: bool | None = None
    profile_id_same: bool | None = None
    profile_user_id_same: bool | None = None
    basic_capability_verified: bool = False
    media_listing_executed: bool = False
    insights_request_executed: bool = False
    insights_http_success: bool = False
    insights_response_valid: bool = False
    insights_auth_error: bool | None = None
    insights_capability_verified: bool = False
    insights_not_testable: bool = False
    failure_phase: str | None = None
    failure_classification: str | None = None
    failure_http_status: int | None = None
    ownership_generation_unchanged: bool | None = None
    diagnostic_succeeded: bool = False

    def sanitized(self) -> dict[str, object]:
        return asdict(self)


class InstagramCredentialDiagnostic:
    """Development-only caller supplies a frozen authenticated ownership snapshot.

    Capability evidence is bounded to this adapter's profile and Reel insights
    operations. It does not assert universal grants or infer scopes from exchange.
    Neither token nor profile response escapes this object, including on failure.
    """

    def __init__(
        self, config: InstagramOAuthConfig, http_client: InstagramHttpClient | None = None
    ) -> None:
        if config.graph_base_url.rstrip("/") != "https://graph.instagram.com":
            raise InstagramOAuthAdapterError("invalid_authorization_configuration")
        self.config = config
        self.client = http_client or HttpxInstagramHttpClient(
            timeout_seconds=config.timeout_seconds
        )

    async def inspect(
        self, short_token: str, *, expected_subject: str, expected_resource: str
    ) -> UpgradeEvidence:
        # One bounded attempt, no retry and no refresh; no long token is retained.
        try:
            async with asyncio.timeout(45):
                return await self._inspect(short_token, expected_subject, expected_resource)
        except TimeoutError:
            return UpgradeEvidence(
                failure_phase="overall_deadline", failure_classification="network"
            )

    async def _inspect(
        self, short_token: str, expected_subject: str, expected_resource: str
    ) -> UpgradeEvidence:
        evidence = UpgradeEvidence()
        phase = "short_profile"
        try:
            before = await self._profile(short_token)
            if before.get("id") != expected_subject or before.get("user_id") != expected_resource:
                return evidence
            phase = "exchange"
            response = await self.client.request_json(
                "GET",
                "https://graph.instagram.com/access_token",
                params={
                    "grant_type": "ig_exchange_token",
                    "client_secret": self.config.app_secret,
                    "access_token": short_token,
                },
            )
            token, lifetime = response.get("access_token"), response.get("expires_in")
            try:
                required_long_token_lifetime(response)
                valid_lifetime = True
            except InstagramOAuthAdapterError:
                valid_lifetime = False
            evidence = replace(
                evidence,
                exchange_http_success=True,
                # Unknown keys could themselves carry private data; never echo them.
                response_field_names=tuple(
                    sorted(set(response) & {"access_token", "token_type", "expires_in"})
                ),
                access_token_present=isinstance(token, str) and bool(token),
                token_type_valid=response.get("token_type") == "bearer",
                expires_in_present="expires_in" in response,
                expires_in_type=(
                    "integer"
                    if type(lifetime) is int
                    else "invalid"
                    if lifetime is not None
                    else "absent"
                ),
                expiry_consistent_with_60_days=valid_lifetime,
            )
            new_token = required_access_token(response)
            if not evidence.token_type_valid or not valid_lifetime:
                return evidence
            evidence = replace(evidence, returned_token_same=new_token == short_token)
            phase = "long_profile"
            after = await self._profile(new_token)
            evidence = replace(
                evidence,
                profile_id_same=after.get("id") == expected_subject,
                profile_user_id_same=after.get("user_id") == expected_resource,
            )
            if not evidence.profile_id_same or not evidence.profile_user_id_same:
                return evidence
            evidence = replace(evidence, basic_capability_verified=True)
            provider = InstagramOAuthProvider(self.config, self.client)
            phase = "media_listing"
            evidence = replace(evidence, media_listing_executed=True)
            # One small page, no pagination/import/download. An empty/non-Reel
            # page cannot establish that the entire account has no suitable media.
            page = await provider.list_content_page(
                new_token, expected_resource, cursor=None, page_size=10
            )
            if not page.items:
                return replace(evidence, insights_not_testable=True, insights_auth_error=False)
            phase = "insights"
            evidence = replace(evidence, insights_request_executed=True)
            metrics = await provider.get_content_metrics(
                new_token, page.items[0].provider_content_id
            )
            # Empty/unknown-only/nonfinite observations are not positive capability
            # evidence, even though the adapter tolerates missing optional metrics.
            structurally_valid = all(
                observation.metric_value.is_finite() for observation in metrics.observations
            )
            verified = bool(metrics.observations) and structurally_valid
            return replace(
                evidence,
                insights_http_success=True,
                insights_response_valid=structurally_valid,
                insights_auth_error=False,
                insights_capability_verified=verified,
            )
        except (InstagramOAuthAdapterError, TimeoutError) as error:
            kind = error.kind if isinstance(error, InstagramOAuthAdapterError) else "timeout"
            classification = (
                "network"
                if kind in {"timeout", "network_failure"}
                else "parser"
                if kind == "malformed_response"
                else "provider"
            )
            return replace(
                evidence,
                failure_phase=phase,
                failure_classification=classification,
                failure_http_status=(
                    error.status_code if isinstance(error, InstagramOAuthAdapterError) else None
                ),
                insights_auth_error=(
                    True
                    if phase == "insights" and kind == "authentication_or_permission_failure"
                    else None
                ),
            )

    async def _profile(self, token: str) -> dict[str, object]:
        return await self.client.request_json(
            "GET",
            f"https://graph.instagram.com/{self.config.graph_api_version}/me",
            params={"fields": "id,user_id", "access_token": token},
        )
