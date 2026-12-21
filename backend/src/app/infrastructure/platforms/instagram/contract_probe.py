"""Development diagnostic adapter: shapes only, no canonical identity or credentials."""

import json
import logging
from dataclasses import asdict, dataclass, field
from typing import cast
from urllib.parse import parse_qsl, urlsplit

import httpx

from app.infrastructure.platforms.instagram.oauth import (
    INSTAGRAM_REELS_INSIGHTS_SCOPES,
    InstagramAuthorizationUrl,
    InstagramOAuthAdapterError,
    InstagramOAuthConfig,
    InstagramOAuthProvider,
)
from app.social.application.connection_dtos import AuthorizationRequest

# Unknown field names could themselves contain secrets. Record their count only.
FIELDS = frozenset(
    {
        "access_token",
        "token_type",
        "user_id",
        "permissions",
        "scope",
        "expires_in",
        "data",
        "id",
        "username",
        "name",
        "account_type",
        "error",
        "message",
        "type",
        "code",
        "error_type",
        "error_message",
        "error_code",
        "error_subcode",
        "fbtrace_id",
        "permission",
        "status",
        "paging",
    }
)
AUTHORIZATION_PATHS = frozenset({"/oauth/authorize", "/oauth/authorize/"})


def json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unknown"


@dataclass(frozen=True)
class ResponseShape:
    outcome: str
    fields: dict[str, str] = field(default_factory=lambda: dict[str, str]())
    unknown_field_count: int = 0
    data_item_fields: dict[str, str] = field(default_factory=lambda: dict[str, str]())
    error_fields: dict[str, str] = field(default_factory=lambda: dict[str, str]())


def known_fields(body: dict[str, object]) -> dict[str, str]:
    return {key: json_type(body[key]) for key in sorted(FIELDS & body.keys())}


@dataclass(frozen=True)
class AuthorizationShape:
    host: str
    path: str
    parameter_names: tuple[str, ...]
    requested_scopes: tuple[str, ...]
    redirect_uri_equal: bool


@dataclass
class ContractEvidence:
    schema_version: int = 1
    authorization: AuthorizationShape | None = None
    short_token: ResponseShape = field(default_factory=lambda: ResponseShape("NOT EXECUTED"))
    permissions: ResponseShape = field(default_factory=lambda: ResponseShape("NOT EXECUTED"))
    granted_requested_scopes: tuple[str, ...] = ()
    profile: ResponseShape = field(default_factory=lambda: ResponseShape("NOT EXECUTED"))
    long_token: ResponseShape = field(default_factory=lambda: ResponseShape("NOT EXECUTED"))
    refresh: ResponseShape = field(default_factory=lambda: ResponseShape("NOT EXECUTED"))


@dataclass(repr=False)
class PrivateIdentityObservation:
    """Transient adapter values. Never serialize, log, or return to a browser."""

    values: dict[str, object] = field(repr=False)
    successful: bool = False


def record_contract_evidence(evidence: ContractEvidence) -> None:
    logging.getLogger(__name__).info("instagram_contract_probe %s", json.dumps(asdict(evidence)))


class InstagramContractProbeProvider:
    def __init__(
        self,
        config: InstagramOAuthConfig,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if urlsplit(config.authorization_url).path not in AUTHORIZATION_PATHS:
            raise InstagramOAuthAdapterError("invalid_authorization_configuration")
        self.config = config
        self.authorization = InstagramOAuthProvider(config)
        self.transport = transport

    async def build_authorization_request(
        self, request: AuthorizationRequest
    ) -> InstagramAuthorizationUrl:
        return await self.authorization.build_authorization_request(request)

    def authorization_shape(
        self, url: str, redirect_uri: str, scopes: tuple[str, ...]
    ) -> AuthorizationShape:
        parts = urlsplit(url)
        parameters = dict(parse_qsl(parts.query))
        return AuthorizationShape(
            host=parts.hostname or "",
            path=parts.path if parts.path in AUTHORIZATION_PATHS else "UNRECOGNIZED",
            parameter_names=tuple(sorted(parameters)),
            requested_scopes=scopes,
            redirect_uri_equal=parameters.get("redirect_uri") == redirect_uri,
        )

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> tuple[dict[str, object], ResponseShape]:
        # Credentials can occur in URLs. Enforce suppression at each request,
        # including children explicitly enabled after diagnostic composition.
        for name in ("httpx", "httpcore"):
            logger = logging.getLogger(name)
            logger.disabled = True
            logger.setLevel(logging.CRITICAL + 1)
        for name, logger in logging.Logger.manager.loggerDict.items():
            if isinstance(logger, logging.Logger) and name.startswith(("httpcore.", "httpx.")):
                logger.disabled = True
                logger.setLevel(logging.CRITICAL + 1)
        try:
            async with httpx.AsyncClient(
                timeout=self.config.timeout_seconds,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                response = await client.request(method, url, params=params, data=data)
        except httpx.HTTPError:
            return {}, ResponseShape("NETWORK ERROR")
        outcome = f"HTTP {response.status_code // 100}xx"
        try:
            raw: object = response.json()
        except ValueError:
            return {}, ResponseShape(outcome)
        if not isinstance(raw, dict):
            return {}, ResponseShape(outcome)
        body = cast(dict[str, object], raw)
        response_data = body.get("data")
        item: dict[str, object] = (
            cast(dict[str, object], response_data[0])
            if isinstance(response_data, list)
            and response_data
            and isinstance(response_data[0], dict)
            else {}
        )
        error = body.get("error")
        shape = ResponseShape(
            outcome,
            known_fields(body),
            len(body.keys() - FIELDS),
            known_fields(item),
            known_fields(cast(dict[str, object], error)) if isinstance(error, dict) else {},
        )
        return (body if response.is_success and "error" not in body else {}), shape

    async def probe(
        self, code: str, redirect_uri: str, evidence: ContractEvidence
    ) -> PrivateIdentityObservation:
        observation = PrivateIdentityObservation({})
        try:
            body, evidence.short_token = await self._request(
                "POST",
                self.config.token_url,
                data={
                    "client_id": self.config.app_id,
                    "client_secret": self.config.app_secret,
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect_uri,
                    "code": code,
                },
            )
            data = body.get("data")
            token_body = (
                cast(dict[str, object], data[0])
                if (isinstance(data, list) and data and isinstance(data[0], dict))
                else body
            )
            token = token_body.get("access_token")
            if "user_id" in token_body:
                observation.values["token_response_user_id"] = token_body["user_id"]
            if not isinstance(token, str) or not token:
                return observation
            # Do not impose the unverified production response invariants on the probe.
            permissions = token_body.get("permissions", token_body.get("scope"))
            if isinstance(permissions, str):
                granted = permissions.replace(",", " ").split()
            elif isinstance(permissions, list):
                granted = [
                    value for value in cast(list[object], permissions) if isinstance(value, str)
                ]
            else:
                granted = []

            evidence.granted_requested_scopes = tuple(
                scope for scope in INSTAGRAM_REELS_INSIGHTS_SCOPES if scope in granted
            )
            evidence.permissions = ResponseShape(
                "EXTRACTED" if permissions is not None else "ABSENT", known_fields(token_body)
            )
            profile, evidence.profile = await self._request(
                "GET",
                f"{self.config.graph_base_url}/{self.config.graph_api_version}/me",
                params={"fields": "id,user_id,username,name,account_type", "access_token": token},
            )
            observation.values = {
                target: source[key]
                for target, source, key in (
                    ("token_response_user_id", token_body, "user_id"),
                    ("profile_id", profile, "id"),
                    ("profile_user_id", profile, "user_id"),
                    ("username", profile, "username"),
                )
                if key in source
            }
            observation.successful = bool(profile) and all(
                scope in evidence.granted_requested_scopes
                for scope in INSTAGRAM_REELS_INSIGHTS_SCOPES
            )
            # No long-token exchange or refresh: fresh short-token contract is sufficient
            # for this bounded probe; refresh age eligibility has not been established.
        finally:
            record_contract_evidence(evidence)
        return observation
