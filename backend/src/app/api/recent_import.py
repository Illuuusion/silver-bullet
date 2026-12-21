"""HTTP composition gate for the mock-first bounded import."""

from fastapi import HTTPException

from app.config import get_settings
from app.infrastructure.recent_import_runtime import build_recent_import
from app.social.application.recent_import import RecentContentImport


def get_recent_import() -> RecentContentImport:
    if (
        get_settings().instagram_integration_mode == "real"
        and not get_settings().instagram_contract_verified
    ):
        raise HTTPException(503, "Content import is unavailable")
    return build_recent_import()
