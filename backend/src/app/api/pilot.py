"""Server-authoritative synthetic pilot capability and default-deny ASGI boundary."""

import ipaddress
import json
import re
from typing import cast
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.oauth_requests import SAFE_OAUTH_ERRORS
from app.api.product_boundary import unique_json_object
from app.api.read_only import (
    CANARY_AUTH,
    REVOCATIONS,
    legal_read_route,
    read_only_route,
    session_revocation,
)
from app.config import get_settings
from app.infrastructure.pilot_limits import PilotLimits
from app.infrastructure.read_only import canary_authentication

UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
POLICY_PATH = "/api/v1/auth/pilot-policy"


def pilot_route(method: str, path: str) -> bool:
    if method == "GET" and legal_read_route(path):
        return True
    if method == "GET":
        return path in {
            "/health",
            "/api/v1/auth/session",
            "/api/v1/auth/pilot-availability",
            "/api/v1/onboarding",
            "/api/v1/workspace/status",
            "/api/v1/workspace/drafts",
        } or bool(re.fullmatch(rf"/api/v1/workspace/drafts/{UUID_PATTERN}(?:/references)?", path))
    if method == "POST":
        return path in {
            "/api/v1/auth/pilot/redeem",
            "/api/v1/auth/pilot/login",
            "/api/v1/auth/logout",
            "/api/v1/auth/logout-all",
            "/api/v1/onboarding",
        } or bool(
            re.fullmatch(
                rf"/api/v1/workspace/(?:decisions/{UUID_PATTERN}/use|drafts/{UUID_PATTERN}/(?:save|prepare))",
                path,
            )
        )
    return False


def loopback(scope: Scope) -> bool:
    try:
        return ipaddress.ip_address(scope.get("client", ("", 0))[0]).is_loopback
    except (ValueError, TypeError):
        return False


def real_pilot_route(method: str, path: str) -> bool:
    if method == "GET" and path == "/api/v1/workspace/trends/library":
        return True
    if method == "GET" and (
        path == "/api/v1/workspace/accounts"
        or re.fullmatch(rf"/api/v1/workspace/accounts/{UUID_PATTERN}/avatar", path)
    ):
        return True
    if method == "POST" and (
        path == "/api/v1/social-connections/instagram/add"
        or re.fullmatch(rf"/api/v1/workspace/accounts/{UUID_PATTERN}/select", path)
    ):
        return True
    if pilot_route(method, path):
        return True
    if method == "GET":
        return path in {
            "/api/v1/social-connections/instagram/status",
            "/api/v1/workspace/insights",
            "/api/v1/workspace/studio/capabilities",
        } or bool(
            re.fullmatch(
                rf"/api/v1/(?:social-accounts/instagram/{UUID_PATTERN}/"
                rf"(?:import-status|imported-content)|workspace/content/{UUID_PATTERN}/thumbnail|workspace/drafts/{UUID_PATTERN}/publications|"
                rf"workspace/decisions/{UUID_PATTERN}/trials/(?:[1-9]|10)/candidate-content)",
                path,
            )
        )
    if method == "POST":
        return path in {
            "/api/v1/social-connections/instagram/start",
            "/api/v1/social-connections/instagram/complete",
            "/api/v1/workspace/ideas/prepare",
        } or bool(
            re.fullmatch(
                rf"/api/v1/(?:social-connections/instagram/{UUID_PATTERN}/disconnect|"
                rf"social-accounts/instagram/{UUID_PATTERN}/(?:import|import-pause)|"
                rf"workspace/content/{UUID_PATTERN}/retry-analysis|"
                rf"workspace/drafts/{UUID_PATTERN}/link-publication|"
                rf"workspace/decisions/{UUID_PATTERN}/(?:accept|reject|abandon|"
                rf"trials/(?:[1-9]|10)/link-content))",
                path,
            )
        )
    return False


def local_studio_route(method: str, path: str) -> bool:
    if path == "/api/v1/workspace/trends/instagram-search" and method in {"GET", "POST"}:
        return True
    library = "/api/v1/workspace/trends/library"
    if method == "POST" and (
        path == library or re.fullmatch(rf"{library}/{UUID_PATTERN}/(?:save|delete|ideas)", path)
    ):
        return True
    prefix = "/api/v1/workspace/studio"
    if method == "GET":
        return path in {f"{prefix}/capabilities", f"{prefix}/history", f"{prefix}/reels"} or bool(
            re.fullmatch(rf"{prefix}/notes/{UUID_PATTERN}", path)
        )
    return method == "POST" and (
        path in {f"{prefix}/notes", f"{prefix}/analyze"}
        or bool(
            re.fullmatch(
                rf"{prefix}/(?:notes/{UUID_PATTERN}/(?:save|generate|delete|restore)|jobs/{UUID_PATTERN}/cancel)",
                path,
            )
        )
    )


class PilotBoundaryMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        settings = get_settings()
        path, method = scope["path"], scope["method"]
        headers = Headers(scope=scope)

        async def fail(status: int) -> None:
            await JSONResponse(
                {"detail": "Request unavailable"},
                status,
                headers={
                    "Cache-Control": "private, no-store",
                    **({"Retry-After": "600"} if status == 429 else {}),
                },
            )(scope, receive, send)

        # Only the local frontend may discover the policy. Never proxy this path
        # to a browser. Uvicorn MUST run --no-proxy-headers on loopback.
        if path == POLICY_PATH:
            if (
                method != "GET"
                or not loopback(scope)
                or headers.get("host", "").split(":")[0] not in {"127.0.0.1", "localhost"}
            ):
                await fail(404)
                return
            await JSONResponse(
                {
                    "enabled": settings.restricted_pilot_enabled,
                    "origin": settings.web_origin if settings.restricted_pilot_enabled else None,
                    **(
                        {
                            "real_user": True,
                            "read_only": settings.read_only_enabled,
                            "canary_auth": settings.canary_auth_enabled,
                            "accepting": settings.read_only_enabled
                            or settings.creator_studio_read_enabled
                            or settings.real_user_pilot_ingress_enabled
                            or settings.creator_studio_enabled
                            or settings.creator_processing_enabled,
                            "studio_local": settings.read_only_enabled
                            or settings.creator_studio_read_enabled
                            or settings.creator_studio_enabled
                            or settings.creator_processing_enabled,
                        }
                        if settings.real_user_pilot_enabled
                        else {}
                    ),
                },
                headers={"Cache-Control": "private, no-store"},
            )(scope, receive, send)
            return
        if not settings.restricted_pilot_enabled:
            await self.app(scope, receive, send)
            return
        studio_local = (
            settings.read_only_enabled
            or settings.creator_studio_read_enabled
            or settings.creator_studio_enabled
            or settings.creator_processing_enabled
        )
        if (
            settings.real_user_pilot_enabled
            and not settings.real_user_pilot_ingress_enabled
            and not studio_local
        ):
            await fail(503)
            return
        origin = settings.web_origin or ""
        if (
            not loopback(scope)
            or headers.getlist("host") != [urlsplit(origin).netloc]
            or any(
                headers.getlist(name)
                for name in ("forwarded", "x-forwarded-host", "x-forwarded-for", "x-real-ip")
            )
        ):
            await fail(404)
            return
        if settings.read_only_enabled and not read_only_route(
            method, path, settings.canary_auth_enabled
        ):
            await fail(403)
            return
        route = real_pilot_route if settings.real_user_pilot_enabled else pilot_route
        if not route(method, path) and not (studio_local and local_studio_route(method, path)):
            await fail(404)
            return
        if method == "POST" and headers.getlist("origin") != [origin]:
            await fail(403)
            return
        query_paths = (
            "/references",
            "/publications",
            "/candidate-content",
            "/studio/reels",
            "/studio/history",
            "/trends/library",
        )
        if scope.get("query_string") and not (
            path.endswith(query_paths)
            if settings.real_user_pilot_enabled
            else path.endswith("/references")
        ):
            await fail(400)
            return
        body = bytearray()
        limit = (
            32768
            if path.endswith(("/save", "/prepare"))
            or "/workspace/studio/" in path
            or "/workspace/trends/library" in path
            else 4096
        )
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > limit:
                await fail(413)
                return
            if not message.get("more_body", False):
                break
        if method == "GET" and body:
            await fail(400)
            return
        if method == "POST" and body:
            try:
                json.loads(body, object_pairs_hook=unique_json_object)
            except (ValueError, UnicodeDecodeError, RecursionError):
                await fail(400)
                return
        key = settings.pilot_rate_key
        assert key is not None
        try:
            limiter = PilotLimits(key.get_secret_value())
            # One conservative network bucket: Next strips all client IP headers.
            # No claim of per-client IP isolation behind the untrusted tunnel.
            if not await limiter.allow("network", "loopback-proxy", 600, 60) or (
                method == "POST"
                and not await limiter.allow("network-write", "loopback-proxy", 120, 60)
            ):
                await fail(429)
                return
            if settings.real_user_pilot_enabled and method == "POST":
                category, maximum, seconds = (
                    ("provider-import", 3, 3600)
                    if path.endswith("/import")
                    else ("provider-oauth", 6, 600)
                    if path.startswith("/api/v1/social-connections/")
                    else ("prepare-idea", 3, 600)
                    if path.endswith("/ideas/prepare")
                    else ("product-write", 120, 60)
                )
                if not await limiter.allow(category, "one-tester", maximum, seconds):
                    await fail(429)
                    return
        except Exception:
            await fail(503)
            return
        consumed = False
        error_response = False
        error_start: Message | None = None
        error_body = bytearray()

        async def bounded_receive() -> Message:
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        async def safe_send(message: Message) -> None:
            nonlocal error_response, error_start
            if message["type"] == "http.response.start":
                error_response = message["status"] >= 400
                message["headers"] = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower()
                    not in {b"cache-control", *({b"content-length"} if error_response else set())}
                ] + [(b"cache-control", b"private, no-store")]
                if error_response:
                    error_start = message
                    return
            elif message["type"] == "http.response.body" and error_response:
                if len(error_body) <= 4096:
                    error_body.extend(message.get("body", b"")[: 4097 - len(error_body)])
                if message.get("more_body", False):
                    return
                detail = "Request unavailable"
                if (
                    path.startswith("/api/v1/social-connections/instagram/")
                    and len(error_body) <= 4096
                ):
                    try:
                        value = json.loads(error_body, object_pairs_hook=unique_json_object)
                        candidate = (
                            cast(dict[str, object], value).get("detail")
                            if isinstance(value, dict)
                            else None
                        )
                        if isinstance(candidate, str) and candidate in SAFE_OAUTH_ERRORS:
                            detail = candidate
                    except (ValueError, UnicodeDecodeError, RecursionError):
                        pass
                assert error_start is not None
                await send(error_start)
                message = {
                    "type": "http.response.body",
                    "body": json.dumps({"detail": detail}).encode(),
                    "more_body": False,
                }
            await send(message)

        token = session_revocation.set(
            settings.read_only_enabled and method == "POST" and path in REVOCATIONS
        )
        auth_token = canary_authentication.set(
            settings.canary_auth_enabled and method == "POST" and path in CANARY_AUTH
        )
        try:
            await self.app(scope, bounded_receive, safe_send)
        except Exception:
            await fail(503)
        finally:
            canary_authentication.reset(auth_token)
            session_revocation.reset(token)
