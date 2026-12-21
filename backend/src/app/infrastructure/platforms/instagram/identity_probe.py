"""Allowlisted, non-secret evidence. Never serialize a provider response."""

import json
import logging
from dataclasses import asdict, dataclass


@dataclass(frozen=True, kw_only=True)
class InstagramIdentityEvidence:
    issuer: str
    token_response_user_id_present: bool
    profile_id: str
    profile_user_id: str
    account_type: str | None
    username: str | None


def record_identity_evidence(evidence: InstagramIdentityEvidence) -> None:
    # JSON escapes control characters. Only an explicitly development-enabled
    # composition installs this sink; never emit raw payloads or exception values.
    logging.getLogger(__name__).info("instagram_identity_probe %s", json.dumps(asdict(evidence)))
