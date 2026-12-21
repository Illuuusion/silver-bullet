"""Provider adapters. No message, recipient, link or SDK error is logged."""

import asyncio
import logging
from html import escape
from typing import Protocol, cast

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.identity.email import MailUnavailable, SignInMail

logger = logging.getLogger(__name__)


def mail_content(mail: SignInMail) -> tuple[str, str, str]:
    if mail.language == "ru":
        subject = "Silver Bullet — вход"
        action = "Войти"
        notice = f"Ссылка одноразовая и действует {mail.ttl_seconds // 60} минут."
    else:
        subject = "Silver Bullet — sign in"
        action = "Sign in"
        notice = f"This single-use link expires in {mail.ttl_seconds // 60} minutes."
    text = f"Silver Bullet\n\n{action}: {mail.url}\n\n{notice}\n"
    html = (
        f'<h1>Silver Bullet</h1><p><a href="{escape(mail.url, quote=True)}">'
        f"{action}</a></p><p>{notice}</p>"
    )
    return subject, text, html


class SESClient(Protocol):
    def send_email(self, **kwargs: object) -> object: ...
    def close(self) -> None: ...


class SESEmailSender:
    def __init__(self, sender: str, region: str, client: SESClient | None = None) -> None:
        self.sender, self.region, self.client = sender, region, client

    def _send(self, mail: SignInMail) -> None:
        # Credential discovery is deferred and uses only the standard AWS chain.
        client = self.client or cast(
            SESClient,
            boto3.client(  # pyright: ignore[reportUnknownMemberType]
                "ses",
                region_name=self.region,
                config=Config(
                    connect_timeout=2,
                    read_timeout=3,
                    retries={"mode": "standard", "total_max_attempts": 2},
                ),
            ),
        )
        subject, text, html = mail_content(mail)
        try:
            client.send_email(
                Source=self.sender,
                Destination={"ToAddresses": [mail.recipient]},
                Message={
                    "Subject": {"Data": subject, "Charset": "UTF-8"},
                    "Body": {
                        "Text": {"Data": text, "Charset": "UTF-8"},
                        "Html": {"Data": html, "Charset": "UTF-8"},
                    },
                },
            )
        finally:
            if self.client is None:
                client.close()

    async def send(self, mail: SignInMail) -> None:
        try:
            await asyncio.wait_for(asyncio.to_thread(self._send, mail), timeout=12)
        except (BotoCoreError, ClientError, ValueError, TimeoutError):
            logger.warning("auth_mail_delivery_failed")
            raise MailUnavailable from None


class CapturingEmailSender:
    """Explicit development/tests only; bounded memory capture, never ordinary logs."""

    def __init__(self) -> None:
        self.messages: list[SignInMail] = []

    async def send(self, mail: SignInMail) -> None:
        self.messages[:] = (self.messages + [mail])[-20:]
