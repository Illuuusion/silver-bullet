"""Bound product requests and prevent shared caching and internal error disclosure."""

import json
import logging

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)
MAX_PRODUCT_BODY_BYTES = 4096


def unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


class ProductBoundaryMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(
            (
                "/api/v1/decisions",
                "/api/v1/recommendations",
                "/api/v1/workspace",
                "/api/v1/creator-accounts",
                "/api/v1/auth",
                "/api/v1/onboarding",
                "/api/v1/social-connections/instagram",
                "/api/v1/social-accounts/instagram",
            )
        ):
            await self.app(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            limit = (
                32768
                if scope["path"].startswith("/api/v1/recommendations")
                or scope["path"].startswith("/api/v1/workspace/studio/")
                or scope["path"].startswith("/api/v1/workspace/trends/library")
                or (
                    scope["path"].startswith("/api/v1/workspace/drafts/")
                    and scope["path"].endswith(("/save", "/prepare"))
                )
                else MAX_PRODUCT_BODY_BYTES
            )
            if len(body) > limit:
                await JSONResponse(
                    {"detail": "Request body too large"},
                    413,
                    headers={"Cache-Control": "private, no-store"},
                )(scope, receive, send)
                return
            if not message.get("more_body", False):
                break
        if (
            scope["path"].startswith("/api/v1/recommendations")
            or (scope["path"].startswith("/api/v1/workspace/studio/") and bool(body))
            or (scope["path"].startswith("/api/v1/workspace/trends/library") and bool(body))
            or scope["path"]
            in {
                "/api/v1/auth/email/complete",
                "/api/v1/auth/legal/accept",
                "/api/v1/auth/legal/pending/accept",
                "/api/v1/auth/legal/consent",
                "/api/v1/social-connections/instagram/complete",
                "/api/v1/social-connections/instagram/mock/consent",
            }
        ) and scope["method"] == "POST":
            try:
                json.loads(body, object_pairs_hook=unique_json_object)
            except (ValueError, UnicodeDecodeError, RecursionError):
                await JSONResponse(
                    {"detail": "Invalid JSON body"},
                    400,
                    headers={"Cache-Control": "private, no-store"},
                )(scope, receive, send)
                return
        consumed = False
        started = False

        async def bounded_receive() -> Message:
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        async def private_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message["headers"] = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != b"cache-control"
                ] + [(b"cache-control", b"private, no-store")]
            await send(message)

        try:
            await self.app(scope, bounded_receive, private_send)
        except Exception as error:
            logger.error(
                "creator_product_failed error_type=%s",
                type(error).__name__,
                extra={"error_type": type(error).__name__},
            )
            if not started:
                await JSONResponse({"detail": "Request could not be completed"}, 500)(
                    scope, receive, private_send
                )
