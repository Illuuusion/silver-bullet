"""Explicit age-gated handoff. Reads environment configuration, never dotenv."""

import argparse
import asyncio
from uuid import UUID


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--connection-id", type=UUID, required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    from app.config import Settings, get_settings

    Settings.model_config["env_file"] = None
    get_settings.cache_clear()

    async def run() -> None:
        from datetime import datetime

        from sqlalchemy import select, text

        from app.creators.models import Creator
        from app.infrastructure.database import SessionLocal, engine
        from app.infrastructure.persistence.credential_refresh import POLICY, CredentialRefresh
        from app.infrastructure.temporal import (
            TemporalCredentialRefreshLauncher,
            get_temporal_client,
        )
        from app.social.models import SocialConnection, SocialConnectionStatus
        from app.workflows.credential_refresh import CredentialRefreshInput

        try:
            async with SessionLocal() as session:
                row = await session.get(SocialConnection, args.connection_id)
                now = await session.scalar(text("SELECT clock_timestamp()"))
                assert isinstance(now, datetime)
                lifetime = CredentialRefresh.lifetime(row) if row is not None else None
                if (
                    row is None
                    or row.status != SocialConnectionStatus.ACTIVE
                    or lifetime is None
                    or not POLICY.provider_eligible(lifetime, now=now)
                ):
                    print(
                        "REAL REFRESH TEST — PENDING >=24H TOKEN AGE OR VALID ACTIVE AUTHORIZATION"
                    )
                    return
                owner = await session.scalar(
                    select(Creator.owner_user_id).where(Creator.id == row.creator_id)
                )
                if owner is None:
                    print("Refresh unavailable")
                    return
                data = CredentialRefreshInput(
                    connection_id=row.id,
                    owner_id=owner,
                    generation=row.authorization_generation,
                    provider_age_only=True,
                )
            if not args.execute:
                print("Provider eligibility satisfied; no refresh performed")
                return
            if not get_settings().instagram_refresh_enabled:
                print("Refresh disabled; no refresh performed")
                return
            client = await get_temporal_client()
            await TemporalCredentialRefreshLauncher(client).start(data)
            print("Maintenance workflow requested")
        except Exception:
            print("Maintenance unavailable; retry after checking deployment configuration")
        finally:
            await engine.dispose()

    asyncio.run(run())


if __name__ == "__main__":
    main()
