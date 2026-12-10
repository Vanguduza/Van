"""Rev 1.3 §§370-374, 404-406, 415, 421 — evidence-backed external runtime readiness.

This is the Exa pattern generalised, exactly as the Rev 1.2 review recommended
and Rev 1.3 §404 adopted: credential locus pinned to the gateway, egress default
off, and a state machine in which **configuration can never reach READY**.
`docs/EXTERNAL_GATES.md` rule 1 — "`CONFIGURED` is not `READY`" — is enforced
here in code rather than asserted in prose.

§415's regression case is the important one: configured credentials plus no
canary evidence must report `CONFIGURED`, never `READY`.
"""

from __future__ import annotations

import json
import time
from enum import Enum

from pydantic import BaseModel, Field, ValidationError

from van_gateway.storage.db import Store


class RuntimeState(str, Enum):
    """§370 — the readiness ladder, plus post-READY failure states."""

    UNCONFIGURED = "UNCONFIGURED"
    CONFIGURED_EGRESS_DISABLED = "CONFIGURED_EGRESS_DISABLED"
    CONFIGURED = "CONFIGURED"
    LIVE_CANARY_RUNNING = "LIVE_CANARY_RUNNING"
    READY = "READY"
    DEGRADED = "DEGRADED"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    POLICY_DISABLED = "POLICY_DISABLED"
    VERSION_MISMATCH = "VERSION_MISMATCH"


class ExternalRuntimeStatus(BaseModel):
    """§371 — the generic status contract every external runtime reports."""

    capability: str
    state: RuntimeState

    configured: bool
    egress_enabled: bool

    credential_locus: str
    runtime_version: str | None = None
    expected_version: str | None = None

    evidence_pointer: str | None = None
    verified_at_ms: int | None = None
    observed_at_ms: int = Field(default_factory=lambda: int(time.time() * 1000))
    evidence_age_ms: int | None = None
    max_evidence_age_ms: int | None = None
    readiness_scope: str = "LAST_RECORDED_CANARY"

    # A current worker response is separate from a persisted functional canary.
    # It cannot refresh the canary timestamp or establish destination reachability.
    live_probe_kind: str | None = None
    live_probe_success: bool | None = None
    live_probe_observed_at_ms: int | None = None
    live_probe_error_code: str | None = None
    live_runtime_version: str | None = None
    live_worker_source_sha256: str | None = None

    contains_secrets: bool = False
    detail: str | None = None
    degraded_code: str | None = None

    @property
    def ready(self) -> bool:
        return self.state is RuntimeState.READY


class ReadinessEvidence(BaseModel):
    """§409 — what a live canary must persist before READY is permitted."""

    capability: str
    evidence_pointer: str
    runtime_version: str
    verified_at_ms: int = Field(default_factory=lambda: int(time.time() * 1000), strict=True, ge=0)
    contains_secrets: bool = False


class _InvalidReadinessEvidence(ValueError):
    """Retain safe receipt references without promoting malformed stored data."""

    def __init__(self, record: object = None) -> None:
        super().__init__("readiness_evidence_invalid")
        self.metadata: dict[str, str | int] = {}
        if isinstance(record, dict) and record.get("contains_secrets", False) is False:
            for key in ("evidence_pointer", "runtime_version"):
                if isinstance(record.get(key), str):
                    self.metadata[key] = record[key]
            timestamp = record.get("verified_at_ms")
            if type(timestamp) is int and timestamp >= 0:
                self.metadata["verified_at_ms"] = timestamp


class ExternalRuntimeRegistry:
    """Resolves readiness for n8n, Stagehand and Browser Harness from durable evidence."""

    KEY_PREFIX = "external_runtime_evidence:"

    def __init__(self, store: Store) -> None:
        self.store = store

    async def record_evidence(self, evidence: ReadinessEvidence) -> ReadinessEvidence:
        if evidence.contains_secrets:
            # §370 — READY requires contains_secrets == false. Refuse to store
            # evidence that admits to carrying secrets rather than sanitising it.
            raise ValueError("readiness_evidence_contains_secrets")
        if type(evidence.verified_at_ms) is not int or evidence.verified_at_ms < 0:
            raise ValueError("readiness_evidence_timestamp_invalid")
        await self.store.execute(
            """
            INSERT INTO runtime_meta(key, value, updated_at_unix_ms) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                                          updated_at_unix_ms=excluded.updated_at_unix_ms
            """,
            (
                self.KEY_PREFIX + evidence.capability,
                evidence.model_dump_json(),
                evidence.verified_at_ms,
            ),
        )
        return evidence

    async def get_evidence(self, capability: str) -> ReadinessEvidence | None:
        row = await self.store.fetchone(
            "SELECT value FROM runtime_meta WHERE key = ?", (self.KEY_PREFIX + capability,)
        )
        if row is None:
            return None
        try:
            record = json.loads(str(row["value"]))
        except (TypeError, ValueError):
            raise _InvalidReadinessEvidence() from None
        # Constructor defaults are for new canaries only. Missing or coerced
        # persisted timestamps must never renew an old receipt at read time.
        if not isinstance(record, dict) or type(record.get("verified_at_ms")) is not int:
            raise _InvalidReadinessEvidence(record)
        try:
            evidence = ReadinessEvidence.model_validate(record)
        except ValidationError:
            raise _InvalidReadinessEvidence(record) from None
        if (evidence.capability != capability or evidence.contains_secrets
                or not evidence.evidence_pointer.strip() or not evidence.runtime_version.strip()):
            raise _InvalidReadinessEvidence(record)
        return evidence

    async def clear_evidence(self, capability: str) -> None:
        await self.store.execute(
            "DELETE FROM runtime_meta WHERE key = ?", (self.KEY_PREFIX + capability,)
        )

    async def resolve(
        self,
        *,
        capability: str,
        configured: bool,
        egress_enabled: bool,
        credential_locus: str = "gateway",
        expected_version: str | None = None,
        policy_enabled: bool = True,
        degraded_code: str | None = None,
        max_evidence_age_ms: int | None = None,
    ) -> ExternalRuntimeStatus:
        """Compute state from configuration plus persisted canary evidence.

        The ordering matters and is deliberate: policy refusal and missing
        configuration are decided before evidence is even consulted, so a stale
        READY receipt can never resurrect a disabled runtime. A caller may bound
        the age of its last canary; the default does not impose a new expiry on
        other providers. Observation time never replaces the receipt timestamp.
        """
        if max_evidence_age_ms is not None and (
            type(max_evidence_age_ms) is not int or max_evidence_age_ms <= 0
        ):
            raise ValueError("max_evidence_age_ms_must_be_positive_integer")
        observed_at_ms = int(time.time() * 1000)
        observation = {
            "observed_at_ms": observed_at_ms,
            "max_evidence_age_ms": max_evidence_age_ms,
        }
        if not policy_enabled:
            return ExternalRuntimeStatus(
                **observation,
                capability=capability, state=RuntimeState.POLICY_DISABLED, configured=configured,
                egress_enabled=False, credential_locus=credential_locus,
                expected_version=expected_version, degraded_code=degraded_code,
                detail="disabled by policy or pending owner approval",
            )
        if not configured:
            return ExternalRuntimeStatus(
                **observation,
                capability=capability, state=RuntimeState.UNCONFIGURED, configured=False,
                egress_enabled=egress_enabled, credential_locus=credential_locus,
                expected_version=expected_version, degraded_code=degraded_code,
            )
        if not egress_enabled:
            return ExternalRuntimeStatus(
                **observation,
                capability=capability, state=RuntimeState.CONFIGURED_EGRESS_DISABLED,
                configured=True, egress_enabled=False, credential_locus=credential_locus,
                expected_version=expected_version, degraded_code=degraded_code,
            )

        try:
            evidence = await self.get_evidence(capability)
        except _InvalidReadinessEvidence as error:
            observation["observed_at_ms"] = int(time.time() * 1000)
            # Keep the stored record unchanged, and retain its reference when it
            # is safe to do so. A malformed timestamp is not a missing canary.
            return ExternalRuntimeStatus(
                **observation, **error.metadata,
                capability=capability, state=RuntimeState.DEGRADED, configured=True,
                egress_enabled=True, credential_locus=credential_locus,
                expected_version=expected_version,
                degraded_code=degraded_code or "READINESS_EVIDENCE_INVALID",
                detail="stored live canary evidence is invalid; recertification required",
            )
        # Observe after the asynchronous read: a canary committed while that
        # read was in flight must not be mistaken for a future-dated receipt.
        observed_at_ms = int(time.time() * 1000)
        observation["observed_at_ms"] = observed_at_ms
        if evidence is None:
            # §415 regression case: configured credentials + no canary == CONFIGURED.
            return ExternalRuntimeStatus(
                **observation,
                capability=capability, state=RuntimeState.CONFIGURED, configured=True,
                egress_enabled=True, credential_locus=credential_locus,
                expected_version=expected_version, degraded_code=degraded_code,
                detail="awaiting live canary evidence",
            )
        evidence_age_ms = observed_at_ms - evidence.verified_at_ms
        if expected_version and evidence.runtime_version != expected_version:
            # §274 — runtime drift. A pinned manifest disagreeing with the live
            # runtime invalidates readiness rather than being silently tolerated.
            return ExternalRuntimeStatus(
                **observation, evidence_age_ms=evidence_age_ms,
                capability=capability, state=RuntimeState.VERSION_MISMATCH, configured=True,
                egress_enabled=True, credential_locus=credential_locus,
                runtime_version=evidence.runtime_version, expected_version=expected_version,
                evidence_pointer=evidence.evidence_pointer, verified_at_ms=evidence.verified_at_ms,
                degraded_code=degraded_code,
                detail=f"observed {evidence.runtime_version}, manifest expects {expected_version}",
            )
        if evidence_age_ms < 0 or (
            max_evidence_age_ms is not None and evidence_age_ms > max_evidence_age_ms
        ):
            future = evidence_age_ms < 0
            return ExternalRuntimeStatus(
                **observation, evidence_age_ms=evidence_age_ms,
                capability=capability, state=RuntimeState.DEGRADED, configured=True,
                egress_enabled=True, credential_locus=credential_locus,
                runtime_version=evidence.runtime_version, expected_version=expected_version,
                evidence_pointer=evidence.evidence_pointer, verified_at_ms=evidence.verified_at_ms,
                degraded_code=degraded_code or (
                    "READINESS_EVIDENCE_TIMESTAMP_FUTURE" if future else "READINESS_EVIDENCE_STALE"
                ),
                detail=("live canary timestamp is in the future" if future else
                        "live canary evidence exceeds the maximum age; recertification required"),
            )
        return ExternalRuntimeStatus(
            **observation, evidence_age_ms=evidence_age_ms,
            capability=capability, state=RuntimeState.READY, configured=True, egress_enabled=True,
            credential_locus=credential_locus, runtime_version=evidence.runtime_version,
            expected_version=expected_version, evidence_pointer=evidence.evidence_pointer,
            verified_at_ms=evidence.verified_at_ms, contains_secrets=False,
        )


__all__ = [
    "ExternalRuntimeRegistry",
    "ExternalRuntimeStatus",
    "ReadinessEvidence",
    "RuntimeState",
]
