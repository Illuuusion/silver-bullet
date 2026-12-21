"""Bounded private comparison state; no domain, session, vault or filesystem ports."""

import json
import logging
import os
from asyncio import get_running_loop
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from time import monotonic
from typing import cast

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.dev.instagram_contract_probe import InstagramContractProbe
from app.identity.security import digest, valid_secret
from app.infrastructure.platforms.instagram.contract_probe import (
    PrivateIdentityObservation,
    json_type,
)
from app.social.application.errors import OAuthStateError

TTL_SECONDS = 1800
MAX_DIAGNOSTICS = 32
FIELDS = ("token_response_user_id", "profile_id", "profile_user_id")
PURPOSE = "instagram_identity_stability"


class Phase(StrEnum):
    INITIAL_AUTH = "INITIAL_AUTH"
    REPEAT_AUTH = "REPEAT_AUTH"
    RECONNECT = "RECONNECT"
    REVOKE_REAUTHORIZE = "REVOKE_REAUTHORIZE"
    USERNAME_RENAME = "USERNAME_RENAME"


@dataclass(frozen=True)
class IdentityEvidence:
    phase: Phase
    successful: bool
    fields: dict[str, dict[str, bool | str]]
    comparisons: dict[str, bool | None]


def comparable(values: dict[str, object], key: str) -> str | None:
    # Empty/malformed IDs are UNKNOWN. Decimal JSON integers and strings compare
    # by exact decimal spelling; never coerce booleans/floats/arrays/objects.
    value = values.get(key)
    if isinstance(value, str) and value and len(value) <= 512:
        return value
    if (
        key != "username"
        and isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value < 10**512
    ):
        return str(value)
    return None


def equal(left: str | None, right: str | None) -> bool | None:
    return left == right if left is not None and right is not None else None


def evidence_for(
    phase: Phase,
    observation: PrivateIdentityObservation,
    baseline: dict[str, object],
    previous: dict[str, object],
) -> IdentityEvidence:
    values = observation.values
    comparisons: dict[str, bool | None] = {}
    for label, left, right in (
        ("token_user_id_equals_profile_id", FIELDS[0], FIELDS[1]),
        ("token_user_id_equals_profile_user_id", FIELDS[0], FIELDS[2]),
        ("profile_id_equals_profile_user_id", FIELDS[1], FIELDS[2]),
    ):
        comparisons[label] = equal(comparable(values, left), comparable(values, right))
    for key, label in zip(FIELDS, ("token_user_id", "profile_id", "profile_user_id"), strict=True):
        comparisons[f"{label}_same_as_baseline"] = equal(
            comparable(values, key), comparable(baseline, key)
        )
        comparisons[f"{label}_same_as_previous_run"] = equal(
            comparable(values, key), comparable(previous, key)
        )
    if phase == Phase.USERNAME_RENAME:
        same_username = equal(comparable(values, "username"), comparable(baseline, "username"))
        comparisons["username_changed"] = None if same_username is None else not same_username
    return IdentityEvidence(
        phase,
        observation.successful,
        {
            key: {
                "present": key in values,
                "json_type": json_type(values[key]) if key in values else "unknown",
            }
            for key in FIELDS
        },
        comparisons,
    )


@dataclass(repr=False)
class PrivateDiagnostic:
    expires_at: float
    cipher: AESGCM = field(repr=False)
    baseline: bytes | None = field(default=None, repr=False)
    previous: bytes | None = field(default=None, repr=False)
    selected: Phase | None = None
    completed: list[Phase] = field(default_factory=lambda: list[Phase]())
    evidence: list[IdentityEvidence] = field(default_factory=lambda: list[IdentityEvidence]())
    generation: int = 0
    pending: bool = False
    completing: bool = False
    connected: bool = False

    def seal(self, values: dict[str, object]) -> bytes:
        # Only bounded valid scalars survive the provider call, encrypted with a
        # per-diagnostic random RAM-only key and a fresh random nonce every time.
        safe = {key: comparable(values, key) for key in (*FIELDS, "username")}
        nonce = os.urandom(12)
        return nonce + self.cipher.encrypt(nonce, json.dumps(safe).encode(), None)

    def open(self, ciphertext: bytes | None) -> dict[str, object]:
        if ciphertext is None:
            return {}
        return cast(
            dict[str, object],
            json.loads(self.cipher.decrypt(ciphertext[:12], ciphertext[12:], None)),
        )

    def status(self) -> dict[str, object]:
        return {
            "current_phase": self.selected,
            "completed_phases": self.completed.copy(),
            "evidence": [asdict(item) for item in self.evidence],
            "pending": self.pending,
            "long_lived_token": "NOT TESTED",
            "refresh": "NOT TESTED",
        }


class PrivateDiagnosticStore:
    """Single-process RAM only. Browser digests are not provider-identity hashes."""

    def __init__(self) -> None:
        self._entries: dict[str, PrivateDiagnostic] = {}

    def get(self, binding: str, *, create: bool = False) -> PrivateDiagnostic:
        if not valid_secret(binding):
            raise OAuthStateError("Diagnostic unavailable")
        now = monotonic()
        self._entries = {
            key: value for key, value in self._entries.items() if value.expires_at > now
        }
        key = digest(PURPOSE, binding)
        if create and key not in self._entries:
            if len(self._entries) >= MAX_DIAGNOSTICS:
                raise OAuthStateError("Diagnostic capacity reached")
            self._entries[key] = PrivateDiagnostic(
                now + TTL_SECONDS, AESGCM(AESGCM.generate_key(bit_length=256))
            )
            get_running_loop().call_later(TTL_SECONDS, self._expire, key, now + TTL_SECONDS)
        entry = self._entries.get(key)
        if entry is None:
            raise OAuthStateError("Diagnostic expired; select initial authorization")
        return entry

    def _expire(self, key: str, expires_at: float) -> None:
        entry = self._entries.get(key)
        if entry is not None and entry.expires_at == expires_at:
            self._entries.pop(key, None)

    def reset(self, binding: str) -> None:
        self._entries.pop(digest(PURPOSE, binding), None)

    def advance(self, binding: str, phase: Phase) -> PrivateDiagnostic:
        entry = self.get(binding, create=phase == Phase.INITIAL_AUTH)
        phases = list(Phase)
        if (
            entry.pending
            or entry.selected is not None
            and entry.selected not in entry.completed
            or len(entry.completed) >= len(phases)
            or phase != phases[len(entry.completed)]
        ):
            raise OAuthStateError("Complete the selected phase before explicitly advancing")
        entry.selected = phase
        return entry


class InstagramIdentityStability:
    def __init__(self, contract: InstagramContractProbe, store: PrivateDiagnosticStore) -> None:
        self.contract, self.store = contract, store

    def prepare(self, entry: PrivateDiagnostic) -> None:
        if entry.selected is None or entry.selected in entry.completed:
            raise OAuthStateError("Select the next phase explicitly")
        self.contract.purpose = f"{PURPOSE}:{entry.selected}"
        self.contract.generation = entry.generation

    async def start(self, binding: str) -> str:
        entry = self.store.get(binding)
        if entry.pending:
            raise OAuthStateError("Diagnostic authorization already pending")
        if entry.selected == Phase.RECONNECT:
            return await self.reconnect(binding)
        return await self._authorize(binding, entry)

    async def reconnect(self, binding: str) -> str:
        """Drop private authorization state, retaining evidence for replacement.

        This isolates the disconnect -> reauthorization -> replacement lifecycle
        from normal connection/account linking. No token is retained in any phase.
        It cannot attest production persistence or ownership reconciliation.
        """
        entry = self.store.get(binding)
        if entry.pending or entry.selected != Phase.RECONNECT or not entry.previous:
            raise OAuthStateError("Select reconnect after repeat authorization")
        entry.connected = False
        return await self._authorize(binding, entry)

    async def _authorize(self, binding: str, entry: PrivateDiagnostic) -> str:
        entry.generation += 1
        self.prepare(entry)
        entry.pending = True
        try:
            return await self.contract.start(binding)
        except Exception:
            entry.pending = False
            raise

    async def complete(self, state: str, code: str, binding: str) -> dict[str, object]:
        entry = self.store.get(binding)
        if not entry.pending or entry.completing:
            raise OAuthStateError("Start the selected phase explicitly")
        self.prepare(entry)
        # Reserve before awaiting: completion, start and advance cannot overlap.
        entry.completing = True
        observation = PrivateIdentityObservation({})
        try:
            observation = await self.contract.complete_observation(state, code, binding)
            # An expired/reset run must not be resurrected by a slow provider call.
            if self.store.get(binding) is not entry:
                raise OAuthStateError("Diagnostic unavailable")
            assert entry.selected is not None
            evidence = evidence_for(
                entry.selected, observation, entry.open(entry.baseline), entry.open(entry.previous)
            )
            entry.evidence.append(evidence)
            entry.evidence = entry.evidence[-10:]
            if observation.successful:
                entry.connected = True
                if entry.selected == Phase.INITIAL_AUTH:
                    entry.baseline = entry.seal(observation.values)
                entry.previous = entry.seal(observation.values)
                entry.completed.append(entry.selected)
            logging.getLogger(__name__).info(
                "instagram_identity_stability %s", json.dumps(asdict(evidence))
            )
            return entry.status()
        finally:
            entry.pending = False
            entry.completing = False
            observation.values.clear()
