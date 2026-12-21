"""Операторский процесс: consent, connect, check, refresh, purge, disconnect.

Не регистрируется в основном worker/outbox. По умолчанию полностью выключен.
OAuth code и state вводятся через getpass, не через аргументы командной строки.
"""

import argparse
import asyncio
import getpass
import json
import logging
from datetime import UTC, datetime

from pydantic import SecretStr
from sqlalchemy import text

from app.config import get_settings
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.instagram_fresh import collect
from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider
from app.infrastructure.instagram_service_auth import (
    FacebookServiceAuth,
    ServiceAuthError,
    ServiceSettings,
)
from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore, cache_key
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.trends.fresh import TOPICS, FreshFeed


async def run(args: argparse.Namespace) -> None:
    config = ServiceSettings()
    # Test OAuth is browser-only. All CLI actions retain the collection-policy gate,
    # before locks, purge, token checks, vault access or any provider I/O.
    if args.action != "purge" and not config.collection_allowed:
        raise ServiceAuthError("public_content_disabled")
    if args.scheduled and not config.schedule_enabled:
        raise ServiceAuthError("schedule_disabled")
    if args.action == "purge":
        await SqlHashtagStore(SessionLocal).purge_fresh(datetime.now(UTC), config.namespace)
        print("Просроченные данные каталога удалены")
        return
    # Refuse before any DB/vault/provider I/O. No credentials file is consulted.
    if not config.collection_allowed or not config.vault_key or not config.app_secret:
        raise ServiceAuthError("disabled")
    if get_settings().read_only_enabled:
        raise ServiceAuthError("read_only")
    store = SqlHashtagStore(SessionLocal)
    auth = FacebookServiceAuth(
        config, store, PostgresEncryptedTokenVault(config.vault_key.get_secret_value())
    )
    feed = FreshFeed(store, config.namespace)
    lock = int(cache_key("service-lock:" + config.namespace)[:15], 16)
    # Dedicated operator session lock serializes token rotation, revocation and collection.
    async with SessionLocal() as session:
        acquired = await session.scalar(text("SELECT pg_try_advisory_lock(:lock)"), {"lock": lock})
        if not acquired:
            raise ServiceAuthError("operation_in_progress")
        try:
            now = datetime.now(UTC)
            await store.purge_fresh(now, config.namespace)
            if args.action == "consent":
                print(await auth.start(now))  # Public authorization URL: no code/token/app secret.
            elif args.action == "connect":
                await auth.connect(
                    getpass.getpass("Состояние OAuth: "),
                    SecretStr(getpass.getpass("Код OAuth: ")),
                    now,
                )
                print("Служебное подключение сохранено в зашифрованном vault")
            elif args.action == "disconnect":
                await auth.disconnect(now)
                await store.purge_fresh(now, config.namespace, revoke=True)
                print("Требуется повторное подключение; каталог очищен")
            else:
                try:
                    token = await auth.check(now)
                except ServiceAuthError:
                    state = await store.cached(auth.key, now) or {}
                    if state.get("reason") == "access_revoked":
                        await store.purge_fresh(now, config.namespace, revoke=True)
                    raise
                if args.action == "check":
                    state = await store.cached(auth.key, now) or {}
                    print(
                        json.dumps(
                            {
                                k: state.get(k)
                                for k in ("state", "expires_at", "warning", "checked_at")
                            }
                        )
                    )
                else:
                    tags = (args.tag,) if args.tag else TOPICS[args.category]
                    adapter = InstagramHashtagTrendProvider(store, service_config=config)
                    outcomes = {}
                    failure = None
                    for tag in tags[:3]:
                        status = await collect(
                            feed, adapter, token, config.ig_user_id, config.graph_version, tag, now
                        )
                        outcomes[tag] = status
                        if status not in {"ok", "empty", "cached"}:
                            await auth.record_failure(now, status)
                        if status == "access_revoked":
                            await store.purge_fresh(now, config.namespace, revoke=True)
                        if status not in {"ok", "empty", "cached"}:
                            failure = status
                            break
                    print(json.dumps(outcomes, ensure_ascii=False))
                    if failure:
                        raise ServiceAuthError(failure)
        finally:
            await session.execute(text("SELECT pg_advisory_unlock(:lock)"), {"lock": lock})


async def main() -> None:
    # Graph debug/exchange uses documented secret parameters server-side. Disable URL logs.
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("consent", "connect", "check", "refresh", "purge", "disconnect")
    )
    parser.add_argument("--category", choices=tuple(TOPICS), default="study")
    parser.add_argument("--tag", default="")
    parser.add_argument("--scheduled", action="store_true")
    try:
        await run(parser.parse_args())
    except ServiceAuthError as error:
        raise SystemExit("Служебный Instagram: " + str(error)) from None
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
