"""Opt-in authenticated profile check; never part of CI or full OAuth acceptance."""

import asyncio
import os

from app.config import get_settings
from app.infrastructure.platforms.instagram.oauth import (
    InstagramOAuthConfig,
    InstagramOAuthProvider,
)


async def run() -> int:
    if os.environ.get("RUN_REAL_INSTAGRAM_SMOKE") != "1":
        print("NOT RUN: explicitly enable the real provider smoke")
        return 2
    token = os.environ.get("APP_INSTAGRAM_SMOKE_ACCESS_TOKEN")
    account_resource_id = os.environ.get("APP_INSTAGRAM_SMOKE_ACCOUNT_ID")
    if not token or not account_resource_id:
        print("BLOCKED: configure an explicit test credential and account")
        return 2
    try:
        settings = get_settings()
        if (
            settings.instagram_integration_mode != "real"
            or not settings.instagram_contract_verified
        ):
            print("BLOCKED: the official provider contract must be verified first")
            return 2
        provider = InstagramOAuthProvider(InstagramOAuthConfig.from_settings(settings))
        profile = await provider.discover_account(token)
        if profile.provider_account_id != account_resource_id:
            print("FAILED: test account identity did not match")
            return 1
    except Exception:
        print("FAILED: provider profile verification unavailable")
        return 1
    print("PASSED: authenticated profile matched the configured test account")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
