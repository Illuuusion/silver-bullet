"""Default-deny HTTP policy, independent of processing and generation flags."""

import re

from app.infrastructure.read_only import session_revocation

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
REVOCATIONS = {"/api/v1/auth/logout", "/api/v1/auth/logout-all"}
CANARY_AUTH = {"/api/v1/auth/pilot/redeem", "/api/v1/auth/pilot/login"}


def read_only_route(method: str, path: str, canary_auth: bool = False) -> bool:
    if method == "GET" and legal_read_route(path):
        return True
    if method == "POST":
        return path in REVOCATIONS or (canary_auth and path in CANARY_AUTH)
    return method == "GET" and (
        path
        in {
            "/health",
            "/api/v1/auth/session",
            "/api/v1/auth/pilot-availability",
            "/api/v1/onboarding",
            "/api/v1/workspace/accounts",
            "/api/v1/workspace/status",
            "/api/v1/workspace/trends",
            "/api/v1/workspace/trends/library",
            "/api/v1/workspace/insights",
            "/api/v1/workspace/studio/capabilities",
            "/api/v1/workspace/studio/history",
            "/api/v1/workspace/studio/reels",
            "/api/v1/workspace/drafts",
        }
        or bool(
            re.fullmatch(
                rf"/api/v1/workspace/(?:studio/notes/{UUID}|drafts/{UUID}"
                rf"|content/{UUID}/thumbnail|accounts/{UUID}/avatar)",
                path,
            )
        )
    )


def legal_read_route(path: str) -> bool:
    return path == "/api/v1/auth/legal/documents" or bool(re.fullmatch(
        r"/api/v1/auth/legal/documents/[a-z][a-z0-9-]{0,63}/[a-zA-Z0-9._-]{1,64}/(ru|en)", path
    ))


# Imported here so the policy and the transaction exception have a single owner.
__all__ = ["REVOCATIONS", "read_only_route", "session_revocation"]
