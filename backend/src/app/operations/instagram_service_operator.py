"""Private operator ASGI factory; run only behind private HTTPS, without access logs.

No dotenv, worker, scheduler, startup check, user session or Meta call on startup.
"""

import logging
import os


def create_app():
    from app.config import Settings

    # This dedicated process must receive all configuration from its deployment.
    Settings.model_config["env_file"] = None
    logging.disable(logging.CRITICAL)
    if not os.environ.get("APP_DATABASE_URL"):
        raise ValueError("An explicit operator database is required")
    if Settings().read_only_enabled:
        raise ValueError("Service OAuth is unavailable in read-only mode")

    from app.api.instagram_service_operator import OperatorSettings, create_operator_app
    from app.infrastructure.database import SessionLocal
    from app.infrastructure.instagram_service_auth import FacebookServiceAuth
    from app.infrastructure.instagram_service_operator import InstagramServiceOperator
    from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore
    from app.infrastructure.token_vault import PostgresEncryptedTokenVault

    config = OperatorSettings()  # pyright: ignore[reportCallIssue] -- required env settings
    # The private console can be prepared before approval; lifecycle guards still
    # reject start/connect/check until scoped OAuth approval and the secret exist.
    if not config.vault_key or (config.oauth_allowed and not config.app_secret):
        raise ValueError("Service OAuth is missing deployment secrets")
    store = SqlHashtagStore(SessionLocal)
    auth = FacebookServiceAuth(
        config, store, PostgresEncryptedTokenVault(config.vault_key.get_secret_value())
    )
    return create_operator_app(config, InstagramServiceOperator(auth, store))
