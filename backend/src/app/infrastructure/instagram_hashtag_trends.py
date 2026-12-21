"""Official Facebook Graph GET-only initial probe. No OAuth or owner credential reuse."""

import json
import os
import re
import stat
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr

from app.infrastructure.instagram_service_auth import ServiceSettings
from app.trends.contracts import ProviderInfo, TrendItem
from app.trends.hashtag import HashtagSearch, HashtagStore
from app.trends.library import publication_url

FIELDS = "id,media_type,permalink,timestamp,caption,like_count,comments_count,media_url"
PROVIDER = "instagram-hashtag-facebook"


def safe_error_message(value: Any, token: str) -> str | None:
    if not isinstance(value, str):
        return None
    # Keep useful Meta diagnostics, but drop the whole message if it may echo a secret.
    if token in value or re.search(
        r"access_token|appsecret|cookie|bearer|https?://|[A-Za-z0-9._|@-]{20,}", value, re.I
    ):
        return "Сообщение Meta скрыто: содержит потенциально секретные данные."
    return " ".join(value.split())[:1000]


class ProbeCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    access_token: SecretStr
    ig_user_id: str
    facebook_app_id: str
    graph_version: str


def credentials(path: Path) -> ProbeCredentials:
    # A dedicated local file, never dotenv, login vault, app secret or browser input.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ValueError("Private owner credential file required")
        body = handle.read(16385)
        if len(body) > 16384:
            raise ValueError("Credential file too large")
        value = ProbeCredentials.model_validate_json(body)
    if (
        not re.fullmatch(r"[0-9]{5,40}", value.ig_user_id)
        or not re.fullmatch(r"[0-9]{5,40}", value.facebook_app_id)
        or not re.fullmatch(r"v[0-9]{1,3}\.0", value.graph_version)
        or not re.fullmatch(r"[A-Za-z0-9._|-]{20,8192}", value.access_token.get_secret_value())
    ):
        raise ValueError("Invalid dedicated probe configuration")
    return value


def cover_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 4096:
        return None
    try:
        url = urlsplit(value)
        if (
            url.scheme == "https"
            and not url.username
            and not url.password
            and url.port in (None, 443)
            and not url.fragment
            and url.hostname
            and any(
                url.hostname.endswith("." + domain) for domain in ("cdninstagram.com", "fbcdn.net")
            )
            and not re.search(r"access_token|appsecret|cookie", value, re.I)
        ):
            return value
    except ValueError:
        pass
    return None


def publication(raw: dict[str, Any], now: datetime, version: str) -> dict[str, Any] | None:
    identity = raw.get("id")
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9]{1,80}", identity):
        return None
    link = None
    if isinstance(raw.get("permalink"), str):
        with suppress(ValueError):
            _, _, link = publication_url(raw["permalink"])
    at = None
    timestamp_status = "invalid" if "timestamp" in raw else "missing"
    if isinstance(raw.get("timestamp"), str):
        try:
            date = datetime.fromisoformat(raw["timestamp"].strip().replace("Z", "+00:00"))
            if date.tzinfo is not None and date.utcoffset() is not None:
                date = date.astimezone(UTC)
                at = date.isoformat()
                # Fetch time is captured before the HTTP round trip. A later source
                # timestamp is metadata to flag, not a parsing failure to discard.
                timestamp_status = "future" if date > now else "valid"
        except (ValueError, OverflowError):
            pass
    raw_kind = raw.get("media_type")
    kind = {"IMAGE": "image", "VIDEO": "video", "CAROUSEL_ALBUM": "carousel"}.get(
        raw_kind if isinstance(raw_kind, str) else "", "unknown"
    )

    def count(key: str) -> int | None:
        value = raw.get(key)
        return value if type(value) is int and value >= 0 else None

    caption = raw.get("caption")
    # Hashtag edges do not establish media_product_type=REELS. Never infer from URL/VIDEO.
    return {
        "id": identity,
        "type": kind,
        "reel_confirmed": False,
        "permalink": link,
        "published_at": at,
        "timestamp_status": timestamp_status,
        "caption": caption[:2200] if isinstance(caption, str) else None,
        "like_count": count("like_count"),
        "comments_count": count("comments_count"),
        # media_url for VIDEO is a video: never render or download it.
        "cover": cover_url(raw.get("media_url")) if kind == "image" else None,
        "source": PROVIDER,
        "api_version": version,
        "fetched_at": now.isoformat(),
        "returned_fields": sorted(set(raw) & set(FIELDS.split(","))),
    }


class ProbeStopped(Exception):
    def __init__(self, status: str, error: dict[str, Any] | None = None) -> None:
        self.status, self.error = status, error
        super().__init__(status)


class InstagramHashtagTrendProvider:
    def __init__(
        self,
        store: HashtagStore,
        *,
        owner_id: UUID | None = None,
        enabled: bool = False,
        credential_path: Path | None = None,
        synthetic: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        service_config: ServiceSettings | None = None,
    ) -> None:
        if synthetic != (transport is not None):
            raise ValueError("Synthetic probes require an explicit offline transport")
        if synthetic and not isinstance(transport, httpx.MockTransport):
            raise ValueError("Synthetic probes require MockTransport")
        self.store, self.owner_id, self.enabled = store, owner_id, enabled
        self.credential_path, self.synthetic, self.transport = credential_path, synthetic, transport
        self.service_config = service_config or ServiceSettings()

    def guard_collection(self, *, manual_user: UUID | None = None) -> None:
        if (
            not self.synthetic
            and not self.service_config.collection_allowed
            and not self.service_config.operator_search_allowed(manual_user)
        ):
            raise ProbeStopped("public_content_disabled")

    def info(self) -> ProviderInfo:
        return ProviderInfo(
            id=PROVIDER,
            name="Instagram Hashtag Search",
            platform="instagram",
            synthetic=self.synthetic,
            active=False,
            max_age_hours=1,
            growth_allowed=False,
            status="explicit_search_required" if self.enabled else "disabled",
        )

    async def discover(self, now: datetime) -> tuple[TrendItem, ...]:
        # Existing generic feed reads never cause a probe or mix fixtures into live results.
        return ()

    async def current(self, owner: UUID, now: datetime) -> dict[str, Any]:
        if owner != self.owner_id:
            return {"status": "owner_only", "items": {"popular": [], "recent": []}}
        status = self.status()
        if status["status"] not in {"ready_for_probe", "synthetic"}:
            return status
        if self.synthetic:
            app, account, version = "123456", "123456", "v25.0"
        else:
            if self.credential_path is None:
                return status
            config = credentials(self.credential_path)
            app, account, version = config.facebook_app_id, config.ig_user_id, config.graph_version
        prefix = f"{owner}:{app}:{account}:{version}:{self.synthetic}:study"
        cached = await self.store.cached(prefix + ":results", now)
        return {**cached, "cache_hit": True} if cached else status

    def status(self) -> dict[str, Any]:
        status = "synthetic" if self.synthetic else "disabled"
        if self.enabled and not self.synthetic:
            status = "missing_credentials"
            if self.credential_path:
                try:
                    credentials(self.credential_path)
                    status = "ready_for_probe"
                except (OSError, ValueError):
                    status = "invalid_credentials"
        return {
            "status": status,
            "synthetic": self.synthetic,
            "source": PROVIDER,
            "items": {"popular": [], "recent": []},
            "live_test": "not_run",
            "live_reason": "missing_credentials" if self.synthetic else status,
        }

    async def search(self, owner: UUID, body: HashtagSearch, now: datetime) -> dict[str, Any]:
        result = self.status()
        if owner != self.owner_id:
            return {**result, "status": "owner_only"}
        if result["status"] not in {"ready_for_probe", "synthetic"}:
            return result
        if not self.synthetic and body.hashtag != "study":
            return {**result, "status": "probe_study_only"}
        try:
            self.guard_collection()
        except ProbeStopped as error:
            return {**result, "status": error.status}
        try:
            config = (
                ProbeCredentials(
                    access_token=SecretStr("synthetic-token-never-live"),
                    ig_user_id="123456",
                    facebook_app_id="123456",
                    graph_version="v25.0",
                )
                if self.synthetic
                else credentials(self.credential_path)
                if self.credential_path
                else None
            )
        except (OSError, ValueError):
            return {**result, "status": "invalid_credentials"}
        if config is None:
            return {**result, "status": "missing_credentials"}
        account = config.ig_user_id
        prefix = (
            f"{owner}:{config.facebook_app_id}:{account}:"
            f"{config.graph_version}:{self.synthetic}:{body.hashtag}"
        )
        cached = await self.store.cached(prefix + ":results", now)
        if cached:
            return {**cached, "cache_hit": True}
        reservation = await self.store.reserve(account + f":{self.synthetic}", body.hashtag, now)
        if reservation != "reserved":
            return {**result, "status": reservation}
        result.update(
            hashtag=body.hashtag,
            fetched_at=now.isoformat(),
            cache_hit=False,
            api_version=config.graph_version,
            live_test="not_run" if self.synthetic else "attempted",
            requests_sent=0,
            request_diagnostics=[],
        )
        try:
            async with httpx.AsyncClient(
                base_url=f"https://graph.facebook.com/{config.graph_version}/",
                headers={"Authorization": "Bearer " + config.access_token.get_secret_value()},
                transport=self.transport,
                timeout=8,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                hashtag = await self.store.cached(prefix + ":id", now)
                if not hashtag:
                    response = await self.get(
                        client,
                        "ig_hashtag_search",
                        {
                            "q": body.hashtag,
                            "user_id": config.ig_user_id,
                            "limit": "1",
                        },
                        result,
                    )
                    rows = response["data"]
                    if not rows:
                        raise ProbeStopped("hashtag_not_found")
                    hashtag = {"id": rows[0].get("id") if isinstance(rows[0], dict) else None}
                    if not isinstance(hashtag["id"], str) or not hashtag["id"].isdigit():
                        raise ProbeStopped("invalid_response")
                    await self.store.cache(prefix + ":id", hashtag, now + timedelta(days=7))
                result["hashtag_id"] = hashtag["id"]
                for mode, edge in (("popular", "top_media"), ("recent", "recent_media")):
                    response = await self.get(
                        client,
                        f"{hashtag['id']}/{edge}",
                        {
                            "user_id": config.ig_user_id,
                            "fields": FIELDS,
                            "limit": "10",
                        },
                        result,
                    )
                    items: dict[str, dict[str, Any]] = {}
                    for raw in response["data"][:10]:
                        item = (
                            publication(cast(dict[str, Any], raw), now, config.graph_version)
                            if isinstance(raw, dict)
                            else None
                        )
                        if item:
                            items.setdefault(item["id"], item)
                    result["items"][mode] = list(items.values())
                result["status"] = "ok" if any(result["items"].values()) else "empty"
                result["live_test"] = "not_run" if self.synthetic else "successful"
        except ProbeStopped as error:
            result.update(status=error.status, error=error.error)
            if not self.synthetic and error.error:
                result["live_test"] = "rejected"
        except (httpx.HTTPError, json.JSONDecodeError, ValueError):
            # Never log request URLs, headers, response messages or exception strings.
            result["status"] = "transport_error"
        # Only normalized projections/errors, never paging URLs or raw payloads.
        await self.store.cache(prefix + ":results", result, now + timedelta(minutes=15))
        return result

    async def get(
        self,
        client: httpx.AsyncClient,
        path: str,
        params: dict[str, str],
        result: dict[str, Any],
        *,
        manual_user: UUID | None = None,
    ) -> dict[str, Any]:
        self.guard_collection(manual_user=manual_user)
        if (
            not self.service_config.collection_allowed
            and not self.synthetic
            and path != "ig_hashtag_search"
            and not re.fullmatch(r"[0-9]+/recent_media", path)
        ):
            raise ProbeStopped("public_content_disabled")
        result["requests_sent"] += 1
        async with client.stream("GET", path, params=params) as response:
            diagnostic = {
                "endpoint": path.rsplit("/", 1)[-1],
                "http_status": response.status_code,
            }
            result["request_diagnostics"].append(diagnostic)
            if response.status_code == 429 or response.status_code >= 500:
                raise ProbeStopped(
                    "meta_rate_limit" if response.status_code == 429 else "meta_unavailable",
                    {"http_status": response.status_code},
                )
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                if len(content) > 512_000:
                    raise ProbeStopped("invalid_response")
            raw = json.loads(content)
        if not isinstance(raw, dict):
            raise ProbeStopped("invalid_response")
        raw = cast(dict[str, Any], raw)
        if "error" in raw:
            error: dict[str, Any] = (
                cast(dict[str, Any], raw["error"]) if isinstance(raw["error"], dict) else {}
            )
            code, subcode = error.get("code"), error.get("error_subcode")
            code = code if type(code) is int else None
            subcode = subcode if type(subcode) is int else None
            status = (
                "meta_unavailable"
                if error.get("is_transient") is True
                else "credentials_rejected"
                if code == 190
                else "permissions_denied"
                if code in {10, 200}
                else "meta_rate_limit"
                if code in {4, 17, 32, 613}
                else "invalid_request"
                if code == 100
                else "meta_rejected"
            )
            # Numeric diagnostics are exact; arbitrary Meta messages may echo secrets.
            raise ProbeStopped(
                status,
                {
                    "http_status": response.status_code,
                    "code": code if type(code) is int else None,
                    "subcode": subcode if type(subcode) is int else None,
                    "message": safe_error_message(
                        error.get("message"),
                        client.headers["Authorization"].removeprefix("Bearer "),
                    ),
                },
            )
        if not response.is_success or not isinstance(raw.get("data"), list):
            raise ProbeStopped("invalid_response", {"http_status": response.status_code})
        diagnostic["result_count"] = len(raw["data"])
        return raw
