"""Separate Facebook Login service credential lifecycle. No user-login credentials."""

import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import httpx
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.trends.fresh import FreshStore

SCOPES = frozenset({"instagram_basic", "pages_show_list", "pages_read_engagement"})


class ServiceSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SB_IG_SERVICE_", env_file=None, extra="ignore", hide_input_in_errors=True
    )
    enabled: bool = False
    policy_approved: bool = False
    owner_approved: bool = False
    schedule_enabled: bool = False
    owner_test_enabled: bool = False
    meta_app_role_confirmed: bool = False
    meta_development_access_confirmed: bool = False
    owner_test_terms_approved: bool = False
    manual_search_enabled: bool = False
    manual_search_user_ids: frozenset[UUID] = frozenset()
    operator_search_enabled: bool = False
    operator_search_user_ids: frozenset[UUID] = frozenset()
    # Optional existing service database: credential, lock and quota remain together.
    database_url: SecretStr | None = None
    app_id: str = Field(default="", pattern=r"^(?:[0-9]{5,40})?$")
    page_id: str = Field(default="", pattern=r"^(?:[0-9]{5,40})?$")
    ig_user_id: str = Field(default="", pattern=r"^(?:[0-9]{5,40})?$")
    graph_version: str = Field(default="v25.0", pattern=r"^v[0-9]{1,3}\.0$")
    app_secret: SecretStr | None = None
    vault_key: SecretStr | None = None
    redirect_uri: str = "https://localhost/operator/instagram-service/callback"

    @field_validator("redirect_uri")
    @classmethod
    def secure_redirect(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("HTTPS operator redirect without credentials or query required")
        return value

    @model_validator(mode="after")
    def distinct_resources(self) -> "ServiceSettings":
        resources = (self.app_id, self.page_id, self.ig_user_id)
        if any(resources) and (not all(resources) or len(set(resources)) != 3):
            raise ValueError("App, Page and Instagram user IDs must all be set and distinct")
        return self

    @property
    def namespace(self) -> str:
        return f"{self.app_id}:{self.ig_user_id}:{self.graph_version}"

    @property
    def allowed(self) -> bool:
        """Compatibility alias: never grants collection from an OAuth-only approval."""
        return self.collection_allowed

    @property
    def collection_allowed(self) -> bool:
        return self.enabled and bool(self.app_id) and self.policy_approved and self.owner_approved

    @property
    def owner_test_allowed(self) -> bool:
        return (
            self.enabled
            and bool(self.app_id)
            and self.owner_approved
            and self.owner_test_enabled
            and self.meta_app_role_confirmed
            and self.meta_development_access_confirmed
            and self.owner_test_terms_approved
        )

    @property
    def oauth_allowed(self) -> bool:
        return self.collection_allowed or self.owner_test_allowed

    def operator_search_allowed(self, user: UUID | None) -> bool:
        return (
            self.owner_test_allowed
            and self.operator_search_enabled
            and user is not None
            and user in self.operator_search_user_ids
        )


class Vault(Protocol):
    async def store(self, secret: str) -> str: ...
    async def retrieve(self, reference: str) -> str | None: ...
    async def delete(self, reference: str) -> None: ...


class ServiceAuthError(Exception):
    """Closed error codes only; external errors/URLs/secrets never cross this boundary."""


def response_token(response: dict[str, Any]) -> SecretStr:
    value = response.get("access_token")
    if not isinstance(value, str) or not value or len(value) > 16_384 or not value.isascii():
        raise ServiceAuthError("invalid_response")
    return SecretStr(value)


def inspect_token(data: dict[str, Any], app: str, now: datetime) -> dict[str, Any]:
    if data.get("app_id") != app:
        raise ServiceAuthError("wrong_app_id")
    if data.get("type") != "USER":
        raise ServiceAuthError("reconnect_required")
    if data.get("is_valid") is False:
        error = data.get("error")
        if isinstance(error, dict):
            error = cast(dict[str, Any], error)
            reason = credential_failure(error)
            raise ServiceAuthError("reconnect_required" if reason == "meta_rejected" else reason)
        raise ServiceAuthError("reconnect_required")
    if data.get("is_valid") is not True:
        raise ServiceAuthError("invalid_response")
    scopes = data.get("scopes")
    if not isinstance(scopes, list):
        raise ServiceAuthError("invalid_response")
    if not all(isinstance(scope, str) for scope in cast(list[Any], scopes)):
        raise ServiceAuthError("invalid_response")
    if not SCOPES.issubset(set(cast(list[str], scopes))):
        raise ServiceAuthError("permissions_denied")
    expiries = [data.get("expires_at"), data.get("data_access_expires_at")]
    if type(expiries[0]) is not int:
        raise ServiceAuthError("invalid_response")
    if expiries[0] <= 0:
        raise ServiceAuthError("reconnect_required")
    if type(expiries[1]) is not int or expiries[1] < 0:
        raise ServiceAuthError("invalid_response")
    valid = [value for value in expiries if type(value) is int and value > 0]
    try:
        expires = datetime.fromtimestamp(min(valid), UTC)
        token_expires = datetime.fromtimestamp(expiries[0], UTC).isoformat()
        data_expires = datetime.fromtimestamp(expiries[1], UTC).isoformat() if expiries[1] else None
    except (ValueError, OverflowError, OSError):
        raise ServiceAuthError("invalid_response") from None
    if expires <= now:
        raise ServiceAuthError("token_expired")
    if not isinstance(data.get("user_id"), str) or not data["user_id"].isdigit():
        raise ServiceAuthError("invalid_response")
    return {
        "state": "active",
        "expires_at": expires.isoformat(),
        "checked_at": now.isoformat(),
        "warning": expires - now <= timedelta(days=7),
        "subject": data["user_id"],
        "permissions": sorted(SCOPES.intersection(cast(list[str], scopes))),
        "token_expires_at": token_expires,
        "data_access_expires_at": data_expires,
    }


def credential_failure(error: dict[str, Any]) -> str:
    """Only explicit deauthorization confirms revocation; generic 190 does not."""
    code, subcode = error.get("code"), error.get("error_subcode")
    if error.get("is_transient") is True:
        return "meta_unavailable"
    if type(code) is not int:
        return "invalid_response"
    if code in {4, 17, 32, 613}:
        return "meta_rate_limit"
    if code == 190:
        if subcode == 458:
            return "access_revoked"
        if subcode == 463:
            return "token_expired"
        return "reconnect_required"
    return "permissions_denied" if code in {10, 200} else "meta_rejected"


class ServiceStore(FreshStore, Protocol):
    async def consume(self, key: str, now: datetime) -> dict[str, Any] | None: ...


class FacebookServiceAuth:
    def __init__(
        self,
        config: ServiceSettings,
        store: ServiceStore,
        vault: Vault,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config, self.store, self.vault, self.transport = config, store, vault, transport

    @property
    def key(self) -> str:
        return "service:" + self.config.namespace

    def guard(self) -> None:
        if not self.config.oauth_allowed or not self.config.app_secret:
            raise ServiceAuthError("disabled")

    def guard_browser(self, binding: str) -> None:
        self.guard()
        if not self.config.collection_allowed and not binding:
            raise ServiceAuthError("operator_browser_required")

    async def start(self, now: datetime, binding: str = "") -> str:
        self.guard_browser(binding)
        state = secrets.token_urlsafe(32)
        await self.store.cache(
            "service-oauth:" + hashlib.sha256(state.encode()).hexdigest(),
            {
                "namespace": self.config.namespace,
                "redirect": self.config.redirect_uri,
                "binding": binding,
            },
            now + timedelta(minutes=10),
        )
        return f"https://www.facebook.com/{self.config.graph_version}/dialog/oauth?" + urlencode(
            {
                "client_id": self.config.app_id,
                "redirect_uri": self.config.redirect_uri,
                "state": state,
                "response_type": "code",
                "scope": ",".join(sorted(SCOPES)),
            }
        )

    async def request(self, path: str, token: SecretStr, params: dict[str, str]) -> dict[str, Any]:
        self.guard()
        # OAuth-only authority can never be used as a generic public-content client.
        if path not in {"oauth/access_token", "debug_token", self.config.page_id} or (
            path == self.config.page_id and params != {"fields": "id,instagram_business_account"}
        ):
            raise ServiceAuthError("public_content_disabled")
        try:
            async with (
                httpx.AsyncClient(
                    base_url=f"https://graph.facebook.com/{self.config.graph_version}/",
                    headers={"Authorization": "Bearer " + token.get_secret_value()},
                    transport=self.transport,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=8,
                ) as client,
                client.stream("GET", path, params=params) as response,
            ):
                # HTTP availability takes precedence over any misleading error body.
                if response.status_code == 429:
                    raise ServiceAuthError("meta_rate_limit")
                if response.status_code >= 500:
                    raise ServiceAuthError("meta_unavailable")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 64_000:
                        raise ServiceAuthError("invalid_response")
                value = json.loads(body)
                if not isinstance(value, dict):
                    raise ServiceAuthError("invalid_response")
                value = cast(dict[str, Any], value)
                error = value.get("error")
                if isinstance(error, dict):
                    error = cast(dict[str, Any], error)
                    reason = credential_failure(error)
                    # debug_token/exchange authenticate the app, not the saved USER token.
                    if path != self.config.page_id and reason in {
                        "access_revoked",
                        "token_expired",
                    }:
                        reason = "reconnect_required"
                    raise ServiceAuthError(reason)
                if not response.is_success:
                    raise ServiceAuthError("meta_rejected")
                return value
        except httpx.HTTPError:
            raise ServiceAuthError("transport_error") from None
        except ValueError:
            raise ServiceAuthError("invalid_response") from None

    def app_token(self) -> SecretStr:
        self.guard()
        assert self.config.app_secret is not None
        return SecretStr(self.config.app_id + "|" + self.config.app_secret.get_secret_value())

    async def validate(self, token: SecretStr, now: datetime) -> dict[str, Any]:
        debug = await self.request(
            "debug_token", self.app_token(), {"input_token": token.get_secret_value()}
        )
        data = debug.get("data")
        if not isinstance(data, dict):
            raise ServiceAuthError("invalid_response")
        metadata = inspect_token(cast(dict[str, Any], data), self.config.app_id, now)
        # A Page ID is used only for relationship validation, never as the IG user_id.
        page = await self.request(
            self.config.page_id, token, {"fields": "id,instagram_business_account"}
        )
        relationship = page.get("instagram_business_account")
        if not isinstance(relationship, dict):
            raise ServiceAuthError("resource_mismatch")
        relationship = cast(dict[str, Any], relationship)
        if (
            page.get("id") != self.config.page_id
            or relationship.get("id") != self.config.ig_user_id
        ):
            raise ServiceAuthError("resource_mismatch")
        return metadata

    async def consume_state(self, state: str, now: datetime, binding: str = "") -> None:
        self.guard_browser(binding)
        key = "service-oauth:" + hashlib.sha256(state.encode()).hexdigest()
        # DELETE RETURNING commits before HTTP, including denied/failed callbacks.
        saved = await self.store.consume(key, now)
        if saved != {
            "namespace": self.config.namespace,
            "redirect": self.config.redirect_uri,
            "binding": binding,
        }:
            raise ServiceAuthError("invalid_state")

    async def connect(self, state: str, code: SecretStr, now: datetime, binding: str = "") -> None:
        await self.consume_state(state, now, binding)
        try:
            short = await self.request(
                "oauth/access_token",
                self.app_token(),
                {
                    "client_id": self.config.app_id,
                    "client_secret": self.config.app_secret.get_secret_value()
                    if self.config.app_secret
                    else "",
                    "redirect_uri": self.config.redirect_uri,
                    "code": code.get_secret_value(),
                },
            )
            short_token = response_token(short)
            short_metadata = await self.validate(short_token, now)
            long = await self.request(
                "oauth/access_token",
                self.app_token(),
                {
                    "grant_type": "fb_exchange_token",
                    "client_id": self.config.app_id,
                    "client_secret": self.config.app_secret.get_secret_value()
                    if self.config.app_secret
                    else "",
                    "fb_exchange_token": short_token.get_secret_value(),
                },
            )
            token = response_token(long)
            metadata = await self.validate(token, now)
            if metadata["subject"] != short_metadata["subject"]:
                raise ServiceAuthError("resource_mismatch")
            if datetime.fromisoformat(metadata["expires_at"]) <= now + timedelta(days=1):
                raise ServiceAuthError("long_lived_token_required")
        except (KeyError, TypeError):
            raise ServiceAuthError("invalid_response") from None
        old = await self.store.cached(self.key, now) or {}
        reference = await self.vault.store(token.get_secret_value())
        try:
            await self.store.cache(
                self.key,
                {**metadata, "vault_reference": reference},
                datetime(2099, 1, 1, tzinfo=UTC),
            )
        except Exception:
            await self.vault.delete(reference)
            raise
        if old.get("vault_reference"):
            await self.vault.delete(old["vault_reference"])

    async def status(self, now: datetime) -> dict[str, Any]:
        """Read-only allowlist projection: never reads the vault or calls Meta."""
        saved = await self.store.cached(self.key, now) or {}
        state = saved.get("state", "not_connected")
        expires, checked = saved.get("expires_at"), saved.get("checked_at")
        if state == "active":
            if (
                not expires
                or datetime.fromisoformat(expires) <= now
                or not checked
                or datetime.fromisoformat(checked) <= now - timedelta(hours=24)
            ):
                state = "reconnect_required"
            elif datetime.fromisoformat(expires) - now <= timedelta(days=7):
                state = "expiring_soon"
        if state == "reconnect_required" and saved.get("reason") == "access_revoked":
            state = "access_revoked"
        if saved.get("reason") == "token_expired" or (
            state == "reconnect_required" and expires and datetime.fromisoformat(expires) <= now
        ):
            state = "token_expired"
        return {
            "state": state,
            "app_id": self.config.app_id,
            "page_id": self.config.page_id,
            "ig_user_id": self.config.ig_user_id,
            "permissions": saved.get("permissions", []),
            "required_permissions": sorted(SCOPES),
            "expires_at": expires,
            "token_expires_at": saved.get("token_expires_at"),
            "data_access_expires_at": saved.get("data_access_expires_at"),
            "checked_at": checked,
            "reason": saved.get("reason"),
        }

    async def cached_token(self, now: datetime, *, manual_user: UUID | None = None) -> SecretStr:
        """Collection uses a recently checked vault credential, never browser credentials."""
        if not self.config.collection_allowed and not self.config.operator_search_allowed(
            manual_user
        ):
            raise ServiceAuthError("public_content_disabled")
        self.guard()
        status = await self.status(now)
        if status["state"] not in {"active", "expiring_soon"}:
            raise ServiceAuthError(status.get("reason") or status["state"])
        saved = await self.store.cached(self.key, now) or {}
        reference = saved.get("vault_reference")
        secret = await self.vault.retrieve(reference) if reference else None
        if not secret:
            raise ServiceAuthError("vault_unavailable")
        return SecretStr(secret)

    async def check(self, now: datetime) -> SecretStr:
        self.guard()
        saved = await self.store.cached(self.key, now) or {}
        reference = saved.get("vault_reference")
        if saved.get("state") != "active" and not reference:
            raise ServiceAuthError("reconnect_required")
        if saved.get("expires_at") and datetime.fromisoformat(saved["expires_at"]) <= now:
            await self.record_failure(now, "token_expired")
            raise ServiceAuthError("token_expired")
        secret = await self.vault.retrieve(reference) if reference else None
        if not secret:
            await self.record_failure(now, "vault_unavailable")
            raise ServiceAuthError("vault_unavailable")
        try:
            token = SecretStr(secret)
            metadata = await self.validate(token, now)
            if metadata["subject"] != saved.get("subject"):
                raise ServiceAuthError("resource_mismatch")
        except ServiceAuthError as error:
            await self.record_failure(now, str(error))
            raise
        await self.store.cache(
            self.key, {**metadata, "vault_reference": reference}, datetime(2099, 1, 1, tzinfo=UTC)
        )
        return token

    async def record_failure(self, now: datetime, reason: str) -> None:
        if reason == "access_revoked":
            await self.disconnect(now, reason)
            return
        saved = await self.store.cached(self.key, now) or {}
        # Keep the reference, ciphertext and last successful checked_at for recovery.
        state = saved.get("state", "reconnect_required")
        if reason in {
            "token_expired",
            "reconnect_required",
            "permissions_denied",
            "wrong_app_id",
            "resource_mismatch",
            "vault_unavailable",
        }:
            state = "reconnect_required"
        await self.store.cache(
            self.key, {**saved, "state": state, "reason": reason}, datetime(2099, 1, 1, tzinfo=UTC)
        )

    async def disconnect(self, now: datetime, reason: str = "reconnect_required") -> None:
        saved = await self.store.cached(self.key, now) or {}
        await self.store.cache(
            self.key,
            {
                **{k: v for k, v in saved.items() if k != "vault_reference"},
                "state": "reconnect_required",
                "reason": reason,
            },
            datetime(2099, 1, 1, tzinfo=UTC),
        )
        if saved.get("vault_reference"):
            await self.vault.delete(saved["vault_reference"])
