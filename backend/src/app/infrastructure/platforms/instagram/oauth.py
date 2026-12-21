"""Instagram API with Instagram Login OAuth adapter.

All Instagram-specific URL, HTTP, response, and error behavior stays in this module.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from typing import Protocol, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from app.config import Settings
from app.infrastructure.platforms.instagram.identity_probe import InstagramIdentityEvidence
from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.connection_dtos import (
    AuthorizationRequest,
    AuthorizationResult,
    ProviderIdentity,
    TokenSet,
)
from app.social.application.content_listing_dtos import ContentPage, ProviderContentItem
from app.social.application.errors import OAuthProviderError
from app.social.application.metrics_dtos import ContentMetricsResult, ProviderMetricObservation
from app.social.application.provider_capabilities import ProviderCapabilities

INSTAGRAM_PROVIDER = "instagram"
MAX_ACCESS_TOKEN_LENGTH = 8192
LONG_TOKEN_SECONDS = 60 * 24 * 60 * 60
# Application plausibility policy, not a provider guarantee: a one-day margin
# around the documented 60-day lifecycle allows elapsed time/timing variation.
LONG_TOKEN_LIFETIME_MARGIN_SECONDS = 24 * 60 * 60
MIN_LONG_TOKEN_LIFETIME_SECONDS = LONG_TOKEN_SECONDS - LONG_TOKEN_LIFETIME_MARGIN_SECONDS
MAX_TOKEN_LIFETIME_SECONDS = LONG_TOKEN_SECONDS + LONG_TOKEN_LIFETIME_MARGIN_SECONDS
INSTAGRAM_REELS_INSIGHTS_SCOPES = (
    "instagram_business_basic",
    "instagram_business_manage_insights",
)
INSTAGRAM_MEDIA_FIELDS = (
    "id,caption,media_type,media_product_type,permalink,timestamp,thumbnail_url,media_url,username,"
    "like_count,comments_count"
)
INSTAGRAM_REEL_INSIGHT_METRICS = (
    "views",
    "reach",
    "likes",
    "comments",
    "shares",
    "saved",
    "ig_reels_video_view_total_time",
    "ig_reels_avg_watch_time",
)
INSTAGRAM_CANONICAL_METRICS = {
    "views": "views",
    "reach": "reach",
    "likes": "likes",
    "comments": "comments",
    "shares": "shares",
    "saved": "saves",
    "ig_reels_video_view_total_time": "watch_time_total_ms",
    "ig_reels_avg_watch_time": "watch_time_average_ms",
}


class InstagramOAuthAdapterError(OAuthProviderError):
    """Sanitized Instagram OAuth failure; never includes an authorization code or token."""

    def __init__(
        self, kind: str, *, status_code: int | None = None, retry_after: float | None = None
    ) -> None:
        self.status_code = status_code
        super().__init__(kind, retry_after=retry_after)


@dataclass(frozen=True, kw_only=True)
class InstagramOAuthConfig:
    app_id: str
    app_secret: str
    graph_api_version: str
    authorization_url: str
    token_url: str
    graph_base_url: str
    timeout_seconds: float = 10.0

    @classmethod
    def from_settings(cls, settings: Settings) -> "InstagramOAuthConfig":
        if (
            settings.instagram_app_id is None
            or settings.instagram_app_secret is None
            or settings.instagram_authorization_url is None
        ):
            raise ValueError(
                "Instagram OAuth requires APP_INSTAGRAM_APP_ID, APP_INSTAGRAM_APP_SECRET, "
                "and APP_INSTAGRAM_AUTHORIZATION_URL"
            )
        return cls(
            app_id=settings.instagram_app_id,
            app_secret=settings.instagram_app_secret.get_secret_value(),
            graph_api_version=settings.instagram_graph_api_version,
            authorization_url=settings.instagram_authorization_url,
            token_url=settings.instagram_token_url,
            graph_base_url=settings.instagram_graph_base_url.rstrip("/"),
        )


@dataclass(frozen=True, kw_only=True)
class InstagramAuthorizationUrl:
    url: str


class InstagramHttpClient(Protocol):
    async def request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> dict[str, object]: ...


class HttpxInstagramHttpClient:
    """Minimal HTTP boundary with explicit timeout and sanitized provider failures."""

    def __init__(
        self, *, timeout_seconds: float, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._timeout = httpx.Timeout(timeout_seconds)
        self._transport = transport

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> dict[str, object]:
        safe_read = method == "GET" and urlsplit(url).path.rsplit("/", 1)[-1] in {
            "media",
            "insights",
            "me",
        }
        for attempt in range(2 if safe_read else 1):
            try:
                return await self._request_json(method, url, params=params, data=data)
            except InstagramOAuthAdapterError as error:
                if not safe_read or attempt or not error.retryable or error.kind == "rate_limited":
                    raise
                await asyncio.sleep(0.5)
        raise AssertionError("unreachable")

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> dict[str, object]:
        # GET exchange/refresh queries contain credentials. Enforce this at the
        # transport boundary, including CLI/worker composition outside lifespan.
        for name in ("httpx", "httpcore"):
            logger = logging.getLogger(name)
            logger.disabled = True
            logger.setLevel(logging.CRITICAL + 1)
        for name, logger in logging.Logger.manager.loggerDict.items():
            if isinstance(logger, logging.Logger) and name.startswith("httpcore."):
                logger.disabled = True
                logger.setLevel(logging.CRITICAL + 1)
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, follow_redirects=False, transport=self._transport
            ) as client:
                response = await client.request(method, url, params=params, data=data)
        except httpx.TimeoutException:
            raise InstagramOAuthAdapterError("timeout") from None
        except httpx.HTTPError:
            raise InstagramOAuthAdapterError("network_failure") from None
        if response.is_redirect:
            raise InstagramOAuthAdapterError("unexpected_redirect")
        if response.is_error:
            # Graph authorization errors can use HTTP 400. Inspect only allowlisted
            # numeric codes; never propagate message, trace ID or provider operands.
            try:
                failure = response.json()
            except ValueError:
                failure = None
            raise InstagramOAuthAdapterError(
                (
                    "invalid_authorization_code"
                    if response.status_code == 400
                    and data is not None
                    and data.get("grant_type") == "authorization_code"
                    and _graph_error_kind(failure, response.status_code) == "provider_rejected"
                    else _graph_error_kind(failure, response.status_code)
                ),
                status_code=response.status_code,
                retry_after=retry_after_seconds(response.headers.get("Retry-After")),
            )
        try:
            body = response.json()
        except ValueError:
            raise InstagramOAuthAdapterError("malformed_response") from None
        if not isinstance(body, dict):
            raise InstagramOAuthAdapterError("malformed_response")
        if "error" in body:
            raise InstagramOAuthAdapterError(
                _graph_error_kind(cast(dict[str, object], body), 200),
                retry_after=retry_after_seconds(response.headers.get("Retry-After")),
            )
        return cast(dict[str, object], body)


class InstagramOAuthProvider:
    """OAuthProvider implementation for Meta's Instagram API with Instagram Login."""

    provider = INSTAGRAM_PROVIDER
    capabilities = ProviderCapabilities(
        platform=INSTAGRAM_PROVIDER,
        account_identifier_namespace="instagram-graph-user",
        credential_lifecycle="exchange_and_refresh",
        metrics=frozenset(INSTAGRAM_CANONICAL_METRICS.values()),
        media_kinds=frozenset({"video", "image"}),
        sync_modes=frozenset({"recent", "catalog", "metrics"}),
        provider_side_revocation=False,
    )

    def __init__(
        self,
        config: InstagramOAuthConfig,
        http_client: InstagramHttpClient | None = None,
        *,
        evidence_sink: Callable[[InstagramIdentityEvidence], None] | None = None,
    ) -> None:
        if not config.app_id.strip():
            raise InstagramOAuthAdapterError("invalid_authorization_configuration")
        self._config = config
        self._evidence_sink = evidence_sink
        self._http_client = http_client or HttpxInstagramHttpClient(
            timeout_seconds=config.timeout_seconds
        )

    async def build_authorization_request(
        self, request: AuthorizationRequest
    ) -> InstagramAuthorizationUrl:
        unsupported_scopes = set(request.scopes) - set(INSTAGRAM_REELS_INSIGHTS_SCOPES)
        if unsupported_scopes:
            raise InstagramOAuthAdapterError("unsupported_scope")
        parts = urlsplit(self._config.authorization_url)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        parameters = dict(pairs)
        if (
            parts.scheme != "https"
            or parts.netloc != "www.instagram.com"
            or parts.username
            or parts.password
            or parts.fragment
            or len(parameters) != len(pairs)
            or set(parameters)
            - {
                "client_id",
                "redirect_uri",
                "response_type",
                "scope",
                "state",
                "enable_fb_login",
                "force_authentication",
                "auth_type",
            }
            or parameters.get("client_id") != self._config.app_id
            or parameters.get("redirect_uri") != request.redirect_uri
            or parameters.get("response_type") != "code"
            or set(parameters.get("scope", "").split(",")) != set(request.scopes)
        ):
            raise InstagramOAuthAdapterError("invalid_authorization_configuration")
        return InstagramAuthorizationUrl(
            url=_with_query_parameter(self._config.authorization_url, "state", request.state)
        )

    async def exchange_code(
        self, authorization_code: str, redirect_uri: str
    ) -> AuthorizationResult:
        short_lived = await self._http_client.request_json(
            "POST",
            self._config.token_url,
            data={
                "client_id": self._config.app_id,
                "client_secret": self._config.app_secret,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
                "code": authorization_code,
            },
        )
        short_token = required_access_token(short_lived)
        if "expires_in" in short_lived:
            _required_token_lifetime(short_lived)
        # Token user_id belongs to a separate app-scoped contract; validate its shape only.
        _required_id(short_lived, "user_id")
        short_profile = await self._account_response(short_token)
        short_subject = _required_id(short_profile, "id")
        short_account = _required_id(short_profile, "user_id")
        long_lived = await self._extend_access_token(short_token)
        access_token = _required_long_lived_token(long_lived)
        profile = await self._account_response(access_token)
        if (
            _required_id(profile, "user_id") != short_account
            or _required_id(profile, "id") != short_subject
        ):
            raise InstagramOAuthAdapterError("identity_mismatch")
        if self._evidence_sink is not None:
            self._evidence_sink(
                InstagramIdentityEvidence(
                    issuer=self._config.app_id,
                    token_response_user_id_present="user_id" in short_lived,
                    profile_id=_required_id(profile, "id"),
                    profile_user_id=_required_id(profile, "user_id"),
                    account_type=_optional_string(profile, "account_type"),
                    username=_optional_string(profile, "username"),
                )
            )
        identity = ProviderIdentity(
            subject_id=_required_id(profile, "id"), issuer=self._config.app_id
        )
        return AuthorizationResult(
            identity=identity,
            provider_account_id=_required_id(profile, "user_id"),
            tokens=TokenSet(
                access_token=access_token,
                refresh_token=None,
                granted_scopes=_granted_scopes(short_lived),
                access_token_expires_at=_expires_at(long_lived),
                refresh_token_expires_at=None,
            ),
        )

    async def exchange_login_code(
        self, authorization_code: str, redirect_uri: str
    ) -> AuthorizationResult:
        """Identity-only exchange; no unverified credential upgrade or refresh."""
        response = await self._http_client.request_json(
            "POST",
            self._config.token_url,
            data={
                "client_id": self._config.app_id,
                "client_secret": self._config.app_secret,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
                "code": authorization_code,
            },
        )
        token = required_access_token(response)
        profile = await self._account_response(token)
        subject = _required_string(profile, "id")
        resource = _required_string(profile, "user_id")
        if (
            not subject.isascii()
            or not subject.isdecimal()
            or len(subject) > 255
            or not resource.isascii()
            or not resource.isdecimal()
            or len(resource) > 255
            or _required_id(response, "user_id") != subject
        ):
            raise InstagramOAuthAdapterError("identity_mismatch")
        grants = _granted_scopes(response)
        if ("permissions" in response or "scope" in response) and (
            not grants or any(not grant.strip() for grant in grants)
        ):
            raise InstagramOAuthAdapterError("missing_profile_permission")
        return AuthorizationResult(
            identity=ProviderIdentity(subject_id=subject, issuer=self._config.app_id),
            provider_account_id=resource,
            tokens=TokenSet(
                access_token=token,
                refresh_token=None,
                granted_scopes=grants,
                access_token_expires_at=_expires_at(response),
                refresh_token_expires_at=None,
            ),
        )

    async def refresh_token(self, refresh_token: str) -> AuthorizationResult:
        refreshed = await self._http_client.request_json(
            "GET",
            f"{self._config.graph_base_url}/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": refresh_token},
        )
        access_token = _required_long_lived_token(refreshed)
        profile = await self._account_response(access_token)
        identity = ProviderIdentity(
            subject_id=_required_id(profile, "id"), issuer=self._config.app_id
        )
        return AuthorizationResult(
            identity=identity,
            provider_account_id=_required_id(profile, "user_id"),
            tokens=TokenSet(
                access_token=access_token,
                refresh_token=None,
                granted_scopes=(),
                access_token_expires_at=_expires_at(refreshed),
                refresh_token_expires_at=None,
            ),
        )

    async def revoke(self, access_token: str) -> None:
        # Instagram Login documents token expiry/refresh but no stable per-token revoke endpoint.
        # Local disconnect deletes the vault secret; Meta deauthorization uses a callback.
        del access_token

    async def discover_account(self, access_token: str) -> DiscoveredProviderAccount:
        response = await self._account_response(access_token)
        return DiscoveredProviderAccount(
            provider=self.provider,
            identifier_namespace=self.capabilities.account_identifier_namespace,
            provider_account_id=_required_id(response, "user_id"),
            identity=ProviderIdentity(
                subject_id=_required_id(response, "id"), issuer=self._config.app_id
            ),
            handle=_optional_string(response, "username"),
            display_name=_optional_string(response, "name"),
            account_type=_optional_string(response, "account_type"),
            raw_payload={
                key: response[key]
                for key in (
                    "id",
                    "user_id",
                    "username",
                    "name",
                    "account_type",
                    "profile_picture_url",
                )
                if key in response
            },
            provider_api_version=self._config.graph_api_version,
            fetched_at=datetime.now(UTC),
        )

    async def list_content_page(
        self,
        access_token: str,
        provider_account_id: str,
        *,
        cursor: str | None,
        page_size: int | None,
    ) -> ContentPage:
        params = {
            "fields": INSTAGRAM_MEDIA_FIELDS,
            "access_token": access_token,
        }
        if cursor is not None:
            params["after"] = cursor
        if page_size is not None:
            params["limit"] = str(page_size)
        response = await self._http_client.request_json(
            "GET",
            f"{self._config.graph_base_url}/{self._config.graph_api_version}/{provider_account_id}/media",
            params=params,
        )
        data = response.get("data")
        if not isinstance(data, list):
            raise InstagramOAuthAdapterError("malformed_response")
        items: list[ProviderContentItem] = []
        for media in cast(list[object], data):
            if not isinstance(media, dict):
                raise InstagramOAuthAdapterError("malformed_response")
            try:
                mapped = _map_reel(
                    cast(dict[str, object], media),
                    self._config.graph_api_version,
                    provider_account_id,
                )
            except InstagramOAuthAdapterError:
                # One malformed publication must not discard its valid neighbours.
                continue
            if mapped is not None:
                items.append(mapped)
        return ContentPage(
            items=tuple(items),
            next_cursor=_next_cursor(response),
            skipped_count=len(cast(list[object], data)) - len(items),
        )

    async def get_content_metrics(
        self, access_token: str, provider_content_id: str
    ) -> ContentMetricsResult:
        response = await self._http_client.request_json(
            "GET",
            f"{self._config.graph_base_url}/{self._config.graph_api_version}/{provider_content_id}/insights",
            params={
                "metric": ",".join(INSTAGRAM_REEL_INSIGHT_METRICS),
                "access_token": access_token,
            },
        )
        data = response.get("data")
        if not isinstance(data, list):
            raise InstagramOAuthAdapterError("malformed_response")
        fetched_at = datetime.now(UTC)
        observations: list[ProviderMetricObservation] = []
        for item in cast(list[object], data):
            if not isinstance(item, dict):
                raise InstagramOAuthAdapterError("malformed_response")
            metric = _required_string(cast(dict[str, object], item), "name")
            canonical = INSTAGRAM_CANONICAL_METRICS.get(metric)
            if canonical is None:
                continue
            values = cast(dict[str, object], item).get("values")
            if not isinstance(values, list) or not values:
                continue
            first = cast(list[object], values)[0]
            if not isinstance(first, dict):
                raise InstagramOAuthAdapterError("malformed_response")
            value = cast(dict[str, object], first).get("value")
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise InstagramOAuthAdapterError("malformed_response")
            try:
                decimal_value = Decimal(str(value))
            except InvalidOperation as error:
                raise InstagramOAuthAdapterError("malformed_response") from error
            if not decimal_value.is_finite() or not 0 <= decimal_value < 100_000_000_000_000:
                raise InstagramOAuthAdapterError("malformed_response")
            observations.append(
                ProviderMetricObservation(
                    metric_name=canonical, metric_value=decimal_value, observed_at=fetched_at
                )
            )
        return ContentMetricsResult(
            observations=tuple(observations),
            raw_payload=response,
            provider_api_version=self._config.graph_api_version,
            fetched_at=fetched_at,
        )

    async def _extend_access_token(self, short_token: str) -> dict[str, object]:
        return await self._http_client.request_json(
            "GET",
            f"{self._config.graph_base_url}/access_token",
            params={
                "grant_type": "ig_exchange_token",
                "client_secret": self._config.app_secret,
                "access_token": short_token,
            },
        )

    async def _account_response(self, access_token: str) -> dict[str, object]:
        response = await self._http_client.request_json(
            "GET",
            f"{self._config.graph_base_url}/{self._config.graph_api_version}/me",
            params={
                "fields": "id,user_id,username,name,account_type,profile_picture_url",
                "access_token": access_token,
            },
        )
        return response


def required_access_token(response: dict[str, object]) -> str:
    """Validate an opaque credential without changing or exposing its contents."""
    value = response.get("access_token")
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_ACCESS_TOKEN_LENGTH:
        raise InstagramOAuthAdapterError("malformed_response")
    if "token_type" in response and response["token_type"] != "bearer":
        raise InstagramOAuthAdapterError("malformed_response")
    return value


def _required_long_lived_token(response: dict[str, object]) -> str:
    token = required_access_token(response)
    if response.get("token_type") != "bearer":
        raise InstagramOAuthAdapterError("malformed_response")
    required_long_token_lifetime(response)
    return token


def required_long_token_lifetime(response: dict[str, object]) -> int:
    """Validate newly exchanged/refreshed remaining lifetime; preserve it exactly."""
    lifetime = _required_token_lifetime(response)
    if lifetime < MIN_LONG_TOKEN_LIFETIME_SECONDS:
        raise InstagramOAuthAdapterError("malformed_response")
    return lifetime


def _required_token_lifetime(response: dict[str, object]) -> int:
    lifetime = response.get("expires_in")
    if type(lifetime) is not int or not 0 < lifetime <= MAX_TOKEN_LIFETIME_SECONDS:
        raise InstagramOAuthAdapterError("malformed_response")
    return lifetime


def _required_string(response: dict[str, object], field: str) -> str:
    value = response.get(field)
    if not isinstance(value, str) or not value:
        raise InstagramOAuthAdapterError("malformed_response")
    return value


def _required_id(response: dict[str, object], field: str) -> str:
    value = response.get(field)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return str(value)
    identifier = _required_string(response, field)
    if not identifier.strip():
        raise InstagramOAuthAdapterError("malformed_response")
    return identifier


def _optional_string(response: dict[str, object], field: str) -> str | None:
    value = response.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise InstagramOAuthAdapterError("malformed_response")
    return value


def _optional_media_reference(response: dict[str, object], field: str) -> str | None:
    value = response.get(field)
    if not isinstance(value, str) or not 0 < len(value) <= 2048:
        return None
    try:
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.fragment
        ):
            return None
        _ = url.port
    except ValueError:
        return None
    # DNS, redirects and public-address pinning remain the downloader's boundary.
    return value


def _map_reel(
    response: dict[str, object], provider_api_version: str, provider_account_id: str
) -> ProviderContentItem | None:
    media_product_type = _optional_string(response, "media_product_type")
    media_type = _optional_string(response, "media_type")
    # The API distinguishes the surface from the underlying media type. A VIDEO alone is
    # not necessarily a Reel, so only the documented REELS + VIDEO combination is ingested.
    if media_product_type != "REELS" or media_type != "VIDEO":
        return None
    fetched_at = datetime.now(UTC)
    counts = tuple(
        ProviderMetricObservation(
            metric_name=name, metric_value=Decimal(value), observed_at=fetched_at
        )
        for field, name in (("like_count", "likes"), ("comments_count", "comments"))
        if isinstance(value := response.get(field), int)
        and not isinstance(value, bool)
        and value >= 0
    )
    return ProviderContentItem(
        provider=INSTAGRAM_PROVIDER,
        provider_account_id=provider_account_id,
        provider_content_id=_required_id(response, "id"),
        kind="short_video",
        caption=_optional_string(response, "caption"),
        permalink=_optional_string(response, "permalink"),
        published_at=_optional_datetime(response, "timestamp"),
        duration_seconds=None,
        media_url=_optional_media_reference(response, "media_url"),
        thumbnail_url=_optional_media_reference(response, "thumbnail_url"),
        raw_payload=response,
        provider_api_version=provider_api_version,
        fetched_at=fetched_at,
        current_metrics=counts,
    )


def _next_cursor(response: dict[str, object]) -> str | None:
    paging = response.get("paging")
    if paging is None:
        return None
    if not isinstance(paging, dict):
        raise InstagramOAuthAdapterError("malformed_response")
    typed_paging = cast(dict[str, object], paging)
    cursors = typed_paging.get("cursors")
    if cursors is None:
        if typed_paging.get("next"):
            raise InstagramOAuthAdapterError("malformed_response")
        return None
    if not isinstance(cursors, dict):
        raise InstagramOAuthAdapterError("malformed_response")
    # A cursor alone can describe the terminal page; only a next link means more.
    if not typed_paging.get("next"):
        return None
    after = cast(dict[str, object], cursors).get("after")
    if after is None:
        raise InstagramOAuthAdapterError("malformed_response")
    if not isinstance(after, str) or not after:
        raise InstagramOAuthAdapterError("malformed_response")
    return after


def retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        if value.isascii() and value.isdecimal():
            return float(int(value))
        date = parsedate_to_datetime(value)
        if date.tzinfo is not None:
            return max(0.0, (date - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def _optional_datetime(response: dict[str, object], field: str) -> datetime | None:
    value = _optional_string(response, field)
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise InstagramOAuthAdapterError("malformed_response") from error
    if parsed.tzinfo is None:
        raise InstagramOAuthAdapterError("malformed_response")
    return parsed


def _expires_at(response: dict[str, object]) -> datetime | None:
    if "expires_in" not in response:
        return None
    return datetime.now(UTC) + timedelta(seconds=_required_token_lifetime(response))


def _granted_scopes(response: dict[str, object]) -> tuple[str, ...]:
    permissions = response.get("permissions", response.get("scope"))
    if permissions is None:
        return ()
    if isinstance(permissions, str):
        return tuple(scope for scope in permissions.replace(",", " ").split() if scope)
    if isinstance(permissions, list):
        scopes: list[str] = []
        for scope in cast(list[object], permissions):
            if not isinstance(scope, str):
                raise InstagramOAuthAdapterError("malformed_response")
            scopes.append(scope)
        return tuple(scopes)
    raise InstagramOAuthAdapterError("malformed_response")


def _graph_error_kind(body: object, status_code: int) -> str:
    error = cast(dict[str, object], body).get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        error = cast(dict[str, object], error)
        code = error.get("code")
        if type(code) is int:
            if code == 190:
                return "invalid_token"
            if code == 10 or 200 <= code <= 299:
                return "permission_denied"
            if code in {4, 17, 32, 613}:
                return "rate_limited"
            if code == 368:
                return "account_restricted"
        if error.get("is_transient") is True:
            return "provider_unavailable"
    return _error_kind(status_code)


def _error_kind(status_code: int) -> str:
    if status_code == 400:
        return "provider_rejected"
    if status_code in {401, 403}:
        return "authentication_or_permission_failure"
    if status_code == 429:
        return "rate_limited"
    if 500 <= status_code <= 599:
        return "provider_unavailable"
    return "provider_failure"


def _with_query_parameter(url: str, name: str, value: str) -> str:
    parts = urlsplit(url)
    query = [(key, item) for key, item in parse_qsl(parts.query) if key != name]
    query.append((name, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


class InstagramLoginProvider(InstagramOAuthProvider):
    async def exchange_code(
        self, authorization_code: str, redirect_uri: str
    ) -> AuthorizationResult:
        return await self.exchange_login_code(authorization_code, redirect_uri)
