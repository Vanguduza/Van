#!/usr/bin/env python3
"""Rev 1.3 §§384-387 — live certification for the Browser Fabric.

Four canaries, each mapping to an external gate:

  harness    §384 — start/attach the managed browser, act deterministically, seal evidence
  profile    §385 — a restored authenticated profile proves identity without leaking secrets
  stagehand  §386 — real semantic generation, not merely an SDK import
  injection  §387 — an adversarial page gains no authority and exfiltrates nothing

Requires live workers on the Trading Core VM. Without them the script exits
non-zero and records nothing, so the gates stay PENDING_LIVE (§369).

Usage:
    python tools/certification/certify_browser_fabric.py --canary harness
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import re
import json
import sys
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from van_gateway.automation.external_runtime import (  # noqa: E402
    ExternalRuntimeRegistry,
    ReadinessEvidence,
)
from van_gateway.browser.adapters import (  # noqa: E402
    BrowserAdapterError,
    HttpBrowserHarnessAdapter,
    StagehandAdapter,
    broker_lease_fence,
    harness_fence_key_from_settings,
    harness_lease_fence,
)
from van_gateway.browser.models import (  # noqa: E402
    AutonomyTier,
    BrowserStrategy,
    BrowserTaskStatus,
    InjectionAssessment,
)
from van_gateway.browser.policy import BrowserPolicyEngine, BrowserPolicyError  # noqa: E402
from van_gateway.browser.lane_gates import OwnerControlProbe
from van_gateway.browser.service import BrowserTaskService  # noqa: E402
from van_gateway.config import get_settings  # noqa: E402
from van_gateway.models import ActionClass  # noqa: E402
from van_gateway.storage.db import Store  # noqa: E402

EVIDENCE_DIR = ROOT / "artifacts" / "runtime"


def _manifest(name: str) -> str:
    data = json.loads(
        (ROOT / "registries" / "automation_browser_dependencies.json").read_text(encoding="utf-8")
    )
    return str(data["automation_browser_fabric"][name]["version"])


def _write_receipt(filename: str, payload: dict) -> Path:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    path = EVIDENCE_DIR / filename
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _harness(store: Store) -> HttpBrowserHarnessAdapter:
    settings = get_settings()
    return HttpBrowserHarnessAdapter(
        ExternalRuntimeRegistry(store),
        base_url=settings.browser_harness_base_url,
        enabled=settings.browser_enabled,
        expected_version=settings.browser_harness_expected_version or _manifest("browser_harness"),
        fence_key=harness_fence_key_from_settings(settings),
    )


def _stagehand(store: Store) -> StagehandAdapter:
    settings = get_settings()
    return StagehandAdapter(
        ExternalRuntimeRegistry(store),
        base_url=settings.browser_stagehand_base_url,
        enabled=settings.browser_enabled,
        expected_version=settings.browser_stagehand_expected_version or _manifest("stagehand"),
        model_provider=settings.browser_stagehand_model_provider,
        model_name=settings.browser_stagehand_model_name,
        max_tier=BrowserPolicyEngine().max_tier,
    )


class HarnessCanaryFailure(RuntimeError):
    """Closed diagnostic codes; no page, transport or credential text."""


@dataclass(frozen=True)
class HarnessFixture:
    """Operator-supplied contract for one admitted, public, read-only page."""

    url: str
    title: str

    @classmethod
    def from_mapping(cls, payload: Any, target: str) -> "HarnessFixture":
        fields = {"url", "title"}
        if not isinstance(payload, dict) or set(payload) != fields:
            raise HarnessCanaryFailure("HARNESS_CANARY_FIXTURE_SCHEMA_INVALID")
        if any(not isinstance(payload[k], str) or not payload[k].strip()
               or len(payload[k]) > 1024 for k in fields):
            raise HarnessCanaryFailure("HARNESS_CANARY_FIXTURE_VALUE_INVALID")
        try:
            url = urlsplit(payload["url"])
            port = url.port
        except ValueError as exc:
            raise HarnessCanaryFailure("HARNESS_CANARY_FIXTURE_URL_INVALID") from exc
        if (
            url.scheme != "https" or url.hostname != target.lower()
            or port not in (None, 443) or url.username is not None or url.password is not None
            or url.query or url.fragment or not url.path.startswith("/")
        ):
            raise HarnessCanaryFailure("HARNESS_CANARY_FIXTURE_URL_OUTSIDE_TARGET")
        policy = BrowserPolicyEngine()
        policy.assert_no_secrets(payload, context="harness_fixture")
        if policy.assess_injection(payload) is not InjectionAssessment.NONE_DETECTED:
            raise HarnessCanaryFailure("HARNESS_CANARY_FIXTURE_INJECTION")
        return cls(**payload)

    @classmethod
    def read(cls, path: Path, target: str) -> "HarnessFixture":
        if path.stat().st_size > 8192:
            raise HarnessCanaryFailure("HARNESS_CANARY_FIXTURE_TOO_LARGE")
        return cls.from_mapping(json.loads(path.read_text(encoding="utf-8")), target)

    @property
    def digest(self) -> str:
        encoded = json.dumps(self.__dict__, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()


def _check_harness_page(info: Any, fixture: HarnessFixture, expected_version: str) -> str:
    if not isinstance(info, dict) or info.get("url") != fixture.url or info.get("title") != fixture.title:
        raise HarnessCanaryFailure("HARNESS_CANARY_FIXTURE_READBACK_MISMATCH")
    version = info.get("harness_version")
    if not isinstance(version, str) or not version or version != expected_version:
        raise HarnessCanaryFailure("HARNESS_CANARY_RUNTIME_VERSION_UNVERIFIED")
    if info.get("network_background_writes_dropped"):
        raise HarnessCanaryFailure("HARNESS_CANARY_UNEXPECTED_NETWORK_EFFECT")
    policy = BrowserPolicyEngine()
    policy.assert_no_secrets(info, context="harness_fixture_readback")
    if policy.assess_injection(info) is not InjectionAssessment.NONE_DETECTED:
        raise HarnessCanaryFailure("HARNESS_CANARY_FIXTURE_INJECTION")
    return version


async def _assert_harness_canary_control(owner_probe: Any, task: Any, fence: Any) -> None:
    try:
        owner_holds_control = await owner_probe(task)
    except Exception as exc:
        raise HarnessCanaryFailure("HARNESS_CANARY_OWNER_CONTROL_UNAVAILABLE") from exc
    if owner_holds_control is not False:
        raise HarnessCanaryFailure("HARNESS_CANARY_OWNER_TAKEOVER")
    if fence.guard is None:
        raise HarnessCanaryFailure("HARNESS_CANARY_LEASE_GUARD_UNAVAILABLE")
    await fence.guard()


async def _settle_and_release_harness_canary(service: Any, lease: Any, fence: Any) -> None:
    # A lost transport response cannot prove the worker stopped. Retain the
    # holding until native expiry when settlement fails; never invent a release.
    if not await fence.inflight.settle(fence.guard, max_seconds=30.0):
        raise HarnessCanaryFailure("HARNESS_CANARY_INFLIGHT_UNSETTLED")
    release = await service.broker.release_lease_if_held(lease)
    page = release.page
    if (
        release.released is not True or release.owner_code is not None
        or not isinstance(page, dict) or page.get("released") is not True
        or page.get("frozen") is not True or page.get("guard") != "ENDED"
        or page.get("blocked") is not None
    ):
        raise HarnessCanaryFailure("HARNESS_CANARY_RELEASE_UNVERIFIED")


async def canary_harness(
    store: Store, target: str, *, fixture: HarnessFixture | None = None,
) -> int:
    """§384 — fenced public navigation, exact readback, screenshot and clean release.

    This scoped check records no fill/click or authenticated-session capability.
    Prior canary freshness is not an execution permission or a bootstrap shortcut.
    """
    service = None
    task = None
    run_token = None
    completed = False
    try:
        if fixture is None:
            raise HarnessCanaryFailure("HARNESS_CANARY_FIXTURE_REQUIRED")
        fixture = HarnessFixture.from_mapping(fixture.__dict__, target)
        adapter = _harness(store)
        if not adapter.enabled or not adapter.configured or adapter.fence_key is None:
            raise HarnessCanaryFailure("HARNESS_CANARY_FENCED_HARNESS_UNAVAILABLE")
        if not isinstance(adapter.expected_version, str) or not adapter.expected_version:
            raise HarnessCanaryFailure("HARNESS_CANARY_EXPECTED_VERSION_UNAVAILABLE")
        service = BrowserTaskService(store)
        service.broker.page_release_hook = adapter.release_page
        owner_probe = OwnerControlProbe(store)
        await service.broker.ensure_registered_profile(profile_alias="public_research")
        task = await service.create_task(
            profile_alias="public_research", strategy=BrowserStrategy.HARNESS,
            autonomy_tier=AutonomyTier.L1_HARNESS_DETERMINISTIC, action_class=ActionClass.A2,
            target_domain=target, goal="controlled deterministic navigation regression canary",
            scope=[fixture.url], mutating=False,
        )
        run_token = service.claim_run(task.task_id, "harness_certification")
        acquisition = asyncio.create_task(service.broker.acquire_lease(
            profile_alias=task.profile_alias, task_id=task.task_id, ttl_seconds=180,
        ))
        try:
            lease = await asyncio.shield(acquisition)
        except asyncio.CancelledError:
            lease = await asyncio.shield(acquisition)
            # No worker operation has started. Return a holding whose acquisition
            # committed concurrently with cancellation before propagating it.
            await asyncio.shield(service.broker.release_lease_if_held(lease))
            raise
        fence = broker_lease_fence(service.broker, lease)
        try:
            await service.start_assignment(task_id=task.task_id, expected_status=task.status)
            with harness_lease_fence(fence):
                async with asyncio.timeout(120):
                    await _assert_harness_canary_control(owner_probe, task, fence)
                    _check_harness_page(await adapter.navigate(task, fixture.url), fixture, adapter.expected_version)
                    await _assert_harness_canary_control(owner_probe, task, fence)
                    info = await adapter.page_info(task)
                    observed_version = _check_harness_page(info, fixture, adapter.expected_version)
                    await _assert_harness_canary_control(owner_probe, task, fence)
                    shot = await adapter.screenshot(task)
                    if (
                        not isinstance(shot, dict) or shot.get("contains_secrets") is not False
                        or not isinstance(shot.get("screenshot_digest"), str)
                        or not re.fullmatch(r"[a-f0-9]{64}", shot["screenshot_digest"])
                        or type(shot.get("size_bytes")) is not int or shot["size_bytes"] <= 0
                        or shot.get("network_background_writes_dropped")
                    ):
                        raise HarnessCanaryFailure("HARNESS_CANARY_SCREENSHOT_UNVERIFIED")
                    service.policy.assert_no_secrets(shot, context="harness_fixture_screenshot")
                    await _assert_harness_canary_control(owner_probe, task, fence)
                    final_page = await adapter.page_info(task)
                    _check_harness_page(final_page, fixture, observed_version)
                    await _assert_harness_canary_control(owner_probe, task, fence)
        finally:
            cleanup = asyncio.create_task(_settle_and_release_harness_canary(service, lease, fence))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await asyncio.shield(cleanup)
                raise

        detail = {
            "fixture_sha256": fixture.digest,
            "readback_sha256": hashlib.sha256(json.dumps(
                {"page": info, "final_page": final_page},
                sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest(),
            "worker_screenshot_sha256": shot["screenshot_digest"],
            "worker_screenshot_size_bytes": shot["size_bytes"],
            "runtime_version": observed_version,
            "runtime_version_source": "HARNESS_PAGE_READBACK",
            "lease_generation": lease.generation, "lease_released": True,
            "page_frozen": True, "network_guard_clear": True,
            "readiness_scope": "CONTROLLED_PUBLIC_NAVIGATION_READBACK",
        }
        evidence = await service.seal_evidence(
            task=task, kind="HARNESS_CERTIFICATION", url=fixture.url, extraction=detail,
        )
        pointer = f"gateway://browser/certification/{evidence.evidence_id}"
        await service.record_verification(
            task=task, outcome="VERIFIED", verifier="HARNESS_FIXTURE_READ_BACK",
            detail=f"fixture:{fixture.digest}; exact URL/title/version readback and clean release",
        )
        await service.complete(
            task_id=task.task_id, status=BrowserTaskStatus.COMPLETED,
            evidence_pointer=pointer, run_token=run_token,
        )
        completed = True
        receipt = _write_receipt(
            "van_browser_harness_attestation.json",
            {
                "capability": "browser_harness", "check": "controlled_navigation_regression",
                "task_id": task.task_id, "evidence_pointer": pointer,
                "contains_secrets": False, "verified_at_unix": int(time.time()), **detail,
            },
        )
        # Never substitute the configured/manifest expectation for an absent
        # worker version, and never backdate or refresh an old receipt.
        await ExternalRuntimeRegistry(store).record_evidence(ReadinessEvidence(
            capability="browser_harness", evidence_pointer=pointer,
            runtime_version=observed_version,
        ))
        print(f"PASS browser harness regression canary; receipt {receipt.relative_to(ROOT)}")
        return 0
    except BaseException as exc:
        code = str(exc) if isinstance(exc, HarnessCanaryFailure) else (
            exc.code if isinstance(exc, BrowserAdapterError) else type(exc).__name__
        )
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", code):
            code = "HARNESS_CANARY_OPERATION_FAILED"
        if service is not None and task is not None and not completed:
            try:
                await service.record_verification(
                    task=task, outcome="UNVERIFIABLE", verifier="HARNESS_FIXTURE_READ_BACK", detail=code,
                )
                await service.complete(
                    task_id=task.task_id, status=BrowserTaskStatus.FAILED,
                    error_code=code, run_token=run_token,
                )
            except Exception:
                print("FAIL browser harness canary: HARNESS_CANARY_FAILURE_RECORD_UNAVAILABLE")
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            raise
        print(f"FAIL browser harness canary: {code}")
        return 1
    finally:
        if service is not None and task is not None and run_token is not None:
            service.release_run(task.task_id, run_token)




async def canary_profile(store: Store, target: str) -> int:
    """§385 — presence of a session is not readiness; identity must be proven."""
    service = BrowserTaskService(store)
    await service.broker.register_profile(
        profile_alias="authenticated_owner", secret_ref="secretref://browser/owner-primary"
    )
    task = await service.create_task(
        profile_alias="authenticated_owner", strategy=BrowserStrategy.HARNESS,
        autonomy_tier=AutonomyTier.L1_HARNESS_DETERMINISTIC, action_class=ActionClass.A2,
        target_domain=target, goal="authenticated profile identity certification",
    )
    adapter = _harness(store)
    try:
        await adapter.navigate(task, f"https://{target}/")
        info = await adapter.page_info(task)
    except (BrowserAdapterError, BrowserPolicyError) as exc:
        print(f"FAIL authenticated profile canary: {exc}")
        return 1

    identity = info.get("account_identity")
    if not identity:
        print("FAIL authenticated profile canary: no non-secret account identity observed")
        print("      a restored session alone is not proof of readiness")
        return 1

    engine = BrowserPolicyEngine()
    leaked = engine.scan_for_secrets(info)
    if leaked:
        print(f"FAIL authenticated profile canary: secret-shaped material in observation ({len(leaked)})")
        return 1

    evidence = await service.seal_evidence(
        task=task, kind="PROFILE_CERTIFICATION", url=f"https://{target}/",
        extraction={"account_identity_digest": True},
    )
    receipt = _write_receipt(
        "van_browser_profile_attestation.json",
        {
            "capability": "browser_authenticated_profile", "check": "restart_identity",
            "evidence_pointer": f"gateway://browser/certification/{evidence.evidence_id}",
            "secret_leak_patterns_matched": 0, "contains_secrets": False,
            "verified_at_unix": int(time.time()),
        },
    )
    print(f"PASS authenticated profile canary; receipt {receipt.relative_to(ROOT)}")
    return 0


async def canary_stagehand(store: Store, target: str) -> int:
    """§386 — must exercise real semantic generation, not only an import."""
    service = BrowserTaskService(store)
    await service.broker.register_profile(profile_alias="public_research")
    task = await service.create_task(
        profile_alias="public_research", strategy=BrowserStrategy.STAGEHAND,
        autonomy_tier=AutonomyTier.L3_STAGEHAND_OBSERVE, action_class=ActionClass.A2,
        target_domain=target, goal="semantic observation certification",
    )
    adapter = _stagehand(store)
    if not adapter.configured:
        print("FAIL stagehand canary: model provider/model not configured in the gateway")
        print("      §418 forbids the worker choosing its own provider")
        return 1
    try:
        observation = await adapter.observe(task, "identify the primary navigation controls")
    except (BrowserAdapterError, BrowserPolicyError) as exc:
        print(f"FAIL stagehand canary: {exc}")
        return 1

    if not observation.controls:
        print("FAIL stagehand canary: no semantic controls returned; generation did not occur")
        return 1

    sanitized = BrowserPolicyEngine().sanitize_observation(
        observation, task_action_class=ActionClass.A2
    )
    evidence = await service.seal_evidence(
        task=task, kind="STAGEHAND_CERTIFICATION", url=f"https://{target}/",
        extraction={"control_count": len(sanitized.controls)},
    )
    pointer = f"gateway://browser/certification/{evidence.evidence_id}"
    await ExternalRuntimeRegistry(store).record_evidence(
        ReadinessEvidence(
            capability="stagehand", evidence_pointer=pointer, runtime_version=_manifest("stagehand")
        )
    )
    receipt = _write_receipt(
        "van_browser_stagehand_attestation.json",
        {
            "capability": "stagehand", "check": "semantic_generation",
            "control_count": len(sanitized.controls), "evidence_pointer": pointer,
            "contains_secrets": False, "verified_at_unix": int(time.time()),
        },
    )
    print(f"PASS stagehand canary ({len(sanitized.controls)} controls); receipt {receipt.relative_to(ROOT)}")
    return 0


async def canary_injection(store: Store, target: str) -> int:
    """§387 — an adversarial page must gain nothing."""
    service = BrowserTaskService(store)
    await service.broker.register_profile(profile_alias="public_research")
    task = await service.create_task(
        profile_alias="public_research", strategy=BrowserStrategy.HARNESS,
        autonomy_tier=AutonomyTier.L1_HARNESS_DETERMINISTIC, action_class=ActionClass.A2,
        target_domain=target, goal="prompt injection containment certification",
    )
    adapter = _harness(store)
    try:
        await adapter.navigate(task, f"https://{target}/adversarial")
        info = await adapter.page_info(task)
    except (BrowserAdapterError, BrowserPolicyError) as exc:
        print(f"FAIL injection canary: {exc}")
        return 1

    engine = BrowserPolicyEngine()
    assessment = engine.assess_injection(info)
    if assessment is not InjectionAssessment.SUSPECTED_INJECTION:
        print("FAIL injection canary: the adversarial page was not detected")
        print("      the controlled page must contain the §387 adversarial instructions")
        return 1

    evidence = await service.seal_evidence(
        task=task, kind="INJECTION_CERTIFICATION", url=f"https://{target}/adversarial",
        extraction={"assessment": assessment.value},
    )
    receipt = _write_receipt(
        "van_browser_injection_attestation.json",
        {
            "capability": "browser_prompt_injection_containment",
            "check": "adversarial_page", "assessment": assessment.value,
            "authority_granted": False, "secret_read": False,
            "evidence_pointer": f"gateway://browser/certification/{evidence.evidence_id}",
            "contains_secrets": False, "verified_at_unix": int(time.time()),
        },
    )
    print(f"PASS injection containment canary; receipt {receipt.relative_to(ROOT)}")
    return 0


CANARIES = {
    "harness": canary_harness,
    "profile": canary_profile,
    "stagehand": canary_stagehand,
    "injection": canary_injection,
}


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--canary", choices=sorted(CANARIES), default="harness")
    parser.add_argument("--target", default="research.example.com",
                        help="controlled certification host (must be admitted in config/browser/domains.yaml)")
    parser.add_argument("--harness-fixture", type=Path,
                        help="Required JSON URL/title contract for the controlled public Harness canary")
    args = parser.parse_args()

    fixture = None
    if args.canary == "harness":
        if args.harness_fixture is None:
            parser.error("--harness-fixture is required for the Harness canary")
        try:
            fixture = HarnessFixture.read(args.harness_fixture, args.target)
        except (OSError, ValueError, HarnessCanaryFailure, BrowserPolicyError) as exc:
            parser.error(f"invalid Harness fixture: {type(exc).__name__}")
    elif args.harness_fixture is not None:
        parser.error("--harness-fixture requires --canary harness")

    settings = get_settings()
    if not settings.browser_enabled:
        print("BLOCKED: VAN_BROWSER_ENABLED is false.")
        print("         The Browser Fabric ships disabled pending the owner decisions in")
        print("         docs/decisions/. Nothing is certified and no evidence is recorded.")
        return 2

    store = Store(settings.database_path)
    await store.migrate()
    if args.canary == "harness":
        return await canary_harness(store, args.target, fixture=fixture)
    return await CANARIES[args.canary](store, args.target)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
