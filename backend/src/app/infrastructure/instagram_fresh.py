"""Bounded metadata collection using the existing official hashtag adapter/parser."""

from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

import httpx
from pydantic import SecretStr

from app.infrastructure.instagram_hashtag_trends import (
    InstagramHashtagTrendProvider,
    ProbeStopped,
    publication,
)
from app.infrastructure.instagram_service_auth import credential_failure
from app.trends.fresh import FreshFeed
from app.trends.hashtag import HashtagSearch

# No media URL, cover fetch, raw response, pagination or retry.
FRESH_FIELDS = "id,media_type,permalink,timestamp,like_count,comments_count"


async def collect(
    feed: FreshFeed,
    adapter: InstagramHashtagTrendProvider,
    token: SecretStr,
    account: str,
    version: str,
    tag: str,
    now: datetime,
    *,
    manual: bool = False,
    manual_user: UUID | None = None,
) -> str:
    if feed.synthetic != adapter.synthetic:
        raise ValueError("Catalog and transport provenance must match")
    # Refuse even cached refresh/reservations when public collection is unapproved.
    adapter.guard_collection(manual_user=manual_user if manual else None)
    tag = HashtagSearch.normalize(tag)
    key = feed.key(tag)
    cached = await feed.store.cached(key, now)
    if cached and datetime.fromisoformat(cached["fetched_at"]) > now - timedelta(minutes=15):
        status = cached.get("status")
        return "cached" if status in {"ok", "empty"} else str(status or "invalid_response")
    reserved = await feed.store.reserve_refresh(account + ":" + str(feed.synthetic), tag, now)
    if reserved != "reserved":
        return reserved
    result: dict[str, Any] = {
        "status": "empty",
        "items": [],
        "fetched_at": now.isoformat(),
        "catalog_namespace": feed.namespace,
        "requests_sent": 0,
        "request_diagnostics": [],
    }
    try:
        async with httpx.AsyncClient(
            base_url=f"https://graph.facebook.com/{version}/",
            headers={"Authorization": "Bearer " + token.get_secret_value()},
            transport=adapter.transport,
            timeout=8,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            identity = await feed.store.cached(key + ":id", now)
            if not identity:
                response = await adapter.get(
                    client,
                    "ig_hashtag_search",
                    {"q": tag, "user_id": account, "limit": "1"},
                    result,
                    manual_user=manual_user if manual else None,
                )
                rows = response["data"]
                if not rows:
                    raise ProbeStopped("hashtag_not_found")
                value = rows[0].get("id") if isinstance(rows[0], dict) else None
                if not isinstance(value, str) or not value.isascii() or not value.isdigit():
                    raise ProbeStopped("invalid_response")
                identity = {"id": value, "catalog_namespace": feed.namespace}
                await feed.store.cache(key + ":id", identity, now + timedelta(days=7))
            response = await adapter.get(
                client,
                f"{identity['id']}/recent_media",
                {
                    "user_id": account,
                    "fields": FRESH_FIELDS + ",caption" if manual else FRESH_FIELDS,
                    "limit": "20" if manual else "50",
                },
                result,
                manual_user=manual_user if manual else None,
            )
            items: dict[str, Any] = {}
            for raw in response["data"][: 20 if manual else 50]:
                item = (
                    publication(cast(dict[str, Any], raw), now, version)
                    if isinstance(raw, dict)
                    else None
                )
                if item and item["type"] == "video":
                    # A minimal API projection, never a Generation input.
                    if not manual:
                        item.pop("caption", None)
                    items.setdefault(item["id"], item)
            result.update(items=list(items.values()), status="ok" if items else "empty")
    except ProbeStopped as error:
        result["status"] = (
            credential_failure(
                {
                    "code": (error.error or {}).get("code"),
                    "error_subcode": (error.error or {}).get("subcode"),
                }
            )
            if error.status == "credentials_rejected"
            else error.status
        )
        # Persist numeric diagnostics only; never Meta's arbitrary messages.
        result["error"] = {k: v for k, v in (error.error or {}).items() if k != "message"}
    except httpx.HTTPError:
        result["status"] = "transport_error"
    except ValueError:
        result["status"] = "invalid_response"
    await feed.store.cache(
        key, result, now + (timedelta(minutes=15) if manual else timedelta(hours=24))
    )
    return result["status"]
