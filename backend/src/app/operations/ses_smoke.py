"""Opt-in SES delivery smoke. Never invoked by tests or CI; never prints a link."""

import asyncio
from os import environ

from app.config import get_settings
from app.identity.application import IdentityService
from app.identity.email import MailUnavailable, SignInMail
from app.identity.security import normalize_email
from app.infrastructure.email import SESEmailSender
from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork


async def send_smoke() -> None:
    settings = get_settings()
    recipient = normalize_email(environ.get("APP_AUTH_SES_SMOKE_RECIPIENT", ""))
    if (
        environ.get("RUN_SES_SMOKE") != "1"
        or settings.mail_adapter != "ses"
        or recipient not in settings.pilot_email_allowlist
        or not settings.web_origin
        or not settings.email_sender_address
        or not settings.ses_region
    ):
        raise ValueError(
            "Smoke requires explicit opt-in, allowlisted test recipient and SES config"
        )
    async with SqlAlchemyIdentityUnitOfWork() as uow:
        await uow.identities.lock_email(recipient)
        proof = await IdentityService(uow.identities).create_login_challenge(
            recipient, ttl_seconds=settings.auth_challenge_ttl_seconds
        )
        await uow.commit()
    await SESEmailSender(settings.email_sender_address, settings.ses_region).send(
        SignInMail(
            recipient,
            settings.web_origin + "/auth/email/callback?token=" + proof.secret,
            "en",
            settings.auth_challenge_ttl_seconds,
        )
    )
    # No anonymous cookie is issued by this delivery-only command. Use the browser
    # acceptance procedure for the full sign-in proof. The challenge expires normally.
    print(
        "SES accepted the smoke message. Verify receipt separately; browser sign-in was not tested."
    )


def main() -> None:
    if environ.get("RUN_SES_SMOKE") != "1":
        raise SystemExit("SES smoke is disabled. Explicit opt-in is required.")
    try:
        asyncio.run(send_smoke())
    except (ValueError, MailUnavailable):
        raise SystemExit(
            "SES smoke failed; check configuration and safe delivery event metadata."
        ) from None


if __name__ == "__main__":
    main()
