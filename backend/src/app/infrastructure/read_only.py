"""Read transactions by default; only authenticated session revocation may write."""

from contextvars import ContextVar

from sqlalchemy.engine import Connection

from app.config import get_settings

session_revocation: ContextVar[bool] = ContextVar("session_revocation", default=False)
canary_authentication: ContextVar[bool] = ContextVar("canary_authentication", default=False)


def begin_transaction(connection: Connection) -> None:
    if (
        get_settings().read_only_enabled
        and not session_revocation.get()
        and not canary_authentication.get()
    ):
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")


def require_execution() -> None:
    if get_settings().read_only_enabled:
        raise RuntimeError("Execution unavailable in read-only mode")
