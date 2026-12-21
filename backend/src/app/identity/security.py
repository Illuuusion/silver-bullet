"""Purpose-separated digests of high-entropy secrets; conservative email identity."""

import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime

EMAIL_ISSUER = "superapp-email-v1"
SESSION_LIFETIME_DAYS = 7


def normalize_email(value: str) -> str:
    """Trim outer whitespace, preserve local-part case, lowercase ASCII domain.

    V1 accepts ASCII dot-atom addresses only. Plus aliases and dots are preserved;
    no mailbox equivalence is inferred. Local-part case is deliberately significant.
    """
    value = value.strip()
    if len(value) > 254 or value.count("@") != 1:
        raise ValueError("Invalid email identity")
    local, domain = value.rsplit("@", 1)
    if (
        not 1 <= len(local) <= 64
        or not re.fullmatch(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+", local)
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or not domain.isascii()
        or len(domain) > 253
        or any(
            not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in domain.split(".")
        )
    ):
        raise ValueError("Invalid email identity")
    return f"{local}@{domain.lower()}"


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def valid_secret(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is not None


def digest(purpose: str, secret: str) -> str:
    return hashlib.sha256(f"superapp:{purpose}:v1\0{secret}".encode()).hexdigest()


def csrf_token(session_secret: str) -> str:
    # Bootstrap may disclose this token, but it cannot reconstruct the cookie.
    return hmac.new(session_secret.encode(), b"superapp:csrf:v1", hashlib.sha256).hexdigest()


def aware_now(now: datetime | None = None) -> datetime:
    now = now or datetime.now(UTC)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Identity timestamps must be timezone-aware")
    return now.astimezone(UTC)
