"""Dynamic, machine-readable Browser Fabric capability registry (Section 7)."""

from __future__ import annotations

import importlib.metadata
import json
import time
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

from van_gateway.automation.external_runtime import ExternalRuntimeRegistry, RuntimeState
from van_gateway.browser.policy import BrowserPolicyEngine
from van_gateway.models import ActionClass
from van_gateway.storage.db import Store


class CapabilityOperationalState(str, Enum):
    INSTALLED = "INSTALLED"
    CONFIGURED = "CONFIGURED"
    RUNNING = "RUNNING"
    HEALTHY = "HEALTHY"
    FUNCTIONALLY_QUALIFIED = "FUNCTIONALLY_QUALIFIED"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"
    INCOMPATIBLE = "INCOMPATIBLE"
    NOT_AUTHORISED = "NOT_AUTHORISED"


class BrowserCapabilityManifest(BaseModel):
    """Standard machine-readable manifest for a Browser Fabric capability."""

    capability_id: str = Field(min_length=1, max_length=120)
    tool_name: str = Field(min_length=1, max_length=160)
    version: str = Field(min_length=1, max_length=64)
    install_location: str = Field(min_length=1, max_length=512)
    invocation_interface: str = Field(min_length=1, max_length=256)
    supported_operations: list[str] = Field(min_length=1)
    input_schema: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] = Field(default_factory=dict)
    auth_requirements: str = "none"
    session_compatibility: list[str] = Field(default_factory=list)
    browser_engine_compatibility: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    resource_requirements: dict[str, Any] = Field(default_factory=dict)
    performance_characteristics: dict[str, Any] = Field(default_factory=dict)
    known_limitations: list[str] = Field(default_factory=list)
    health_check_method: str = "static"
    qualification_status: str = "UNQUALIFIED"
    fallback_capabilities: list[str] = Field(default_factory=list)
    security_boundaries: list[str] = Field(default_factory=list)
    evidence_capabilities: list[str] = Field(default_factory=list)

    # Dynamic runtime evaluation fields (never conflated with installation)
    operational_state: CapabilityOperationalState = CapabilityOperationalState.INSTALLED
    installed: bool = True
    configured: bool = False
    running: bool = False
    healthy: bool = False
    functionally_qualified: bool = False
    health_detail: str = ""
    observed_at_ms: int = Field(default_factory=lambda: int(time.time() * 1000))
    source: str = "builtin"
    enabled: bool = True
    custom_endpoint: str | None = None
    supports_mutation: bool = False
    supports_auth: bool = False
    resource_cost_tier: int = Field(default=1, ge=1, le=5)


def _pkg_version(name: str, fallback: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return fallback


def builtin_capability_manifests() -> list[BrowserCapabilityManifest]:
    """Authoritative manifests for all built-in VAN Browser Fabric capabilities."""
    httpx_ver = _pkg_version("httpx", "0.28.1")
    return [
        BrowserCapabilityManifest(
            capability_id="httpx_http",
            tool_name="HTTPX Read-Only HTTP Client",
            version=httpx_ver,
            install_location="/home/ubuntu/.local/share/van/venvs/808e30cb.../bin/python",
            invocation_interface="python:ScopedHttpxAdapter.fetch",
            supported_operations=["http_get", "http_head", "inspect_structure", "extract_links"],
            input_schema={"type": "object", "required": ["url"], "properties": {"url": {"type": "string"}, "method": {"type": "string", "enum": ["GET", "HEAD"]}}},
            output_schema={"type": "object", "properties": {"status": {"type": "integer"}, "final_url": {"type": "string"}, "content_digest": {"type": "string"}, "forms": {"type": "array"}, "links": {"type": "array"}}},
            auth_requirements="none_public_only",
            session_compatibility=["UNAUTHENTICATED_HTTP"],
            browser_engine_compatibility=["none_http_only"],
            dependencies=["httpx==" + httpx_ver],
            resource_requirements={"memory_mb": 20, "cpu_weight": 5, "launches_browser": False},
            performance_characteristics={"expected_latency_ms": 250, "concurrency_safe": True},
            known_limitations=["Does not execute client-side JavaScript", "Public unauthenticated GET/HEAD only"],
            health_check_method="python_package_import",
            qualification_status="QUALIFIED_PUBLIC_READ",
            fallback_capabilities=["scrapling_http", "scrapling_dynamic"],
            security_boundaries=["public_dns_only", "no_rfc1918_or_loopback", "no_cookies_or_credentials", "512kb_body_cap"],
            evidence_capabilities=["sha256_content_digest", "html_structure_metadata", "injection_assessment"],
            supports_mutation=False,
            supports_auth=False,
            resource_cost_tier=1,
        ),
        BrowserCapabilityManifest(
            capability_id="scrapling_http",
            tool_name="Scrapling Adaptive HTTP Acquisition",
            version="0.4.15",
            install_location="/opt/van-web-acquisition/acquisition_service.py",
            invocation_interface="http://127.0.0.1:9143/fetch/http",
            supported_operations=["http_fetch", "markdown_extract", "inspect_structure"],
            input_schema={"type": "object", "required": ["url", "target_domain"], "properties": {"url": {"type": "string"}, "target_domain": {"type": "string"}}},
            output_schema={"type": "object", "properties": {"status": {"type": "integer"}, "content": {"type": "string"}, "content_digest": {"type": "string"}}},
            auth_requirements="none_public_only",
            session_compatibility=["UNAUTHENTICATED_HTTP"],
            browser_engine_compatibility=["none_curl_cffi"],
            dependencies=["vati-web-acquisition.service", "scrapling==0.4.15"],
            resource_requirements={"memory_mb": 64, "cpu_weight": 10, "launches_browser": False},
            performance_characteristics={"expected_latency_ms": 400, "concurrency_safe": True},
            known_limitations=["Does not execute JavaScript", "Public read-only only"],
            health_check_method="http_get:http://127.0.0.1:9143/health",
            qualification_status="PENDING_LIVE_PROBE",
            fallback_capabilities=["httpx_http", "scrapling_dynamic"],
            security_boundaries=["van-acquisition_user_isolation", "systemd_ip_address_deny", "public_dns_only", "no_profile_access"],
            evidence_capabilities=["sha256_content_digest", "hash_chained_acquisition_ledger", "markdown_main_content"],
            supports_mutation=False,
            supports_auth=False,
            resource_cost_tier=1,
        ),
        BrowserCapabilityManifest(
            capability_id="scrapling_dynamic",
            tool_name="Scrapling Dynamic Browser Acquisition",
            version="0.4.15",
            install_location="/opt/van-web-acquisition/acquisition_service.py",
            invocation_interface="http://127.0.0.1:9143/fetch/browser",
            supported_operations=["dynamic_render", "js_extract", "inspect_rendered_dom"],
            input_schema={"type": "object", "required": ["url", "target_domain"], "properties": {"url": {"type": "string"}, "network_idle": {"type": "boolean"}, "timeout_ms": {"type": "integer"}}},
            output_schema={"type": "object", "properties": {"status": {"type": "integer"}, "content": {"type": "string"}, "content_digest": {"type": "string"}}},
            auth_requirements="none_public_only",
            session_compatibility=["PUBLIC_DYNAMIC_BROWSER"],
            browser_engine_compatibility=["chromium-1243"],
            dependencies=["vati-web-acquisition.service", "chromium-1243", "apparmor:van-browser-playwright-chromium"],
            resource_requirements={"memory_mb": 320, "cpu_weight": 30, "launches_browser": True},
            performance_characteristics={"expected_latency_ms": 3000, "concurrency_safe": False},
            known_limitations=["Public unauthenticated pages only", "No persistent profile or interaction steps"],
            health_check_method="http_get:http://127.0.0.1:9143/health#chromium_ready",
            qualification_status="PENDING_LIVE_PROBE",
            fallback_capabilities=["playwright_deterministic", "browser_harness", "scrapling_http"],
            security_boundaries=["ephemeral_public_context", "sandboxed_chromium_userns", "route_public_dns_guard", "no_auth_profiles"],
            evidence_capabilities=["sha256_content_digest", "hash_chained_acquisition_ledger", "rendered_markdown"],
            supports_mutation=False,
            supports_auth=False,
            resource_cost_tier=3,
        ),
        BrowserCapabilityManifest(
            capability_id="crawlee_crawl",
            tool_name="Crawlee Bounded Multi-Page Crawler",
            version="1.10.2",
            install_location="/opt/van-web-acquisition/acquisition_service.py",
            invocation_interface="http://127.0.0.1:9143/crawl/crawlee",
            supported_operations=["multi_page_crawl", "link_discovery", "site_research"],
            input_schema={"type": "object", "required": ["url", "target_domain"], "properties": {"max_pages": {"type": "integer"}, "max_depth": {"type": "integer"}, "max_concurrency": {"type": "integer"}}},
            output_schema={"type": "object", "properties": {"pages": {"type": "array"}, "discovered_urls": {"type": "array"}, "visited_count": {"type": "integer"}}},
            auth_requirements="none_public_only",
            session_compatibility=["UNAUTHENTICATED_HTTP"],
            browser_engine_compatibility=["none_impit_http"],
            dependencies=["vati-web-acquisition.service", "crawlee==1.10.2"],
            resource_requirements={"memory_mb": 180, "cpu_weight": 20, "launches_browser": False},
            performance_characteristics={"expected_latency_ms": 5000, "max_jobs": 1},
            known_limitations=["Single concurrent crawl job (CRAWLEE_JOB_SLOTS=1)", "Public HTTP pages only"],
            health_check_method="http_get:http://127.0.0.1:9143/health#crawlee_ready",
            qualification_status="PENDING_LIVE_PROBE",
            fallback_capabilities=["katana_recon", "scrapling_http"],
            security_boundaries=["explicit_redirect_scope_check", "host_budget_32", "page_budget_1000", "no_auth_surface"],
            evidence_capabilities=["sha256_content_digest", "hash_chained_acquisition_ledger", "discovered_url_frontier_handoff"],
            supports_mutation=False,
            supports_auth=False,
            resource_cost_tier=2,
        ),
        BrowserCapabilityManifest(
            capability_id="katana_recon",
            tool_name="Katana Scoped Public Endpoint Discovery",
            version="1.4.0",
            install_location="/usr/local/bin/katana",
            invocation_interface="http://127.0.0.1:9143/recon/katana",
            supported_operations=["endpoint_discovery", "js_endpoint_parse", "surface_recon"],
            input_schema={"type": "object", "required": ["url", "target_domain"], "properties": {"depth": {"type": "integer", "minimum": 1, "maximum": 3}, "duration_seconds": {"type": "integer"}}},
            output_schema={"type": "object", "properties": {"endpoints": {"type": "array"}, "endpoint_count": {"type": "integer"}}},
            auth_requirements="none_public_only",
            session_compatibility=["UNAUTHENTICATED_HTTP"],
            browser_engine_compatibility=["none_go_crawler"],
            dependencies=["vati-web-acquisition.service", "/usr/local/bin/katana"],
            resource_requirements={"memory_mb": 128, "cpu_weight": 20, "launches_browser": False},
            performance_characteristics={"expected_latency_ms": 10000, "rate_limit_rps": 5},
            known_limitations=["Max depth 3", "Max 30s bounded duration", "Public endpoints only"],
            health_check_method="http_get:http://127.0.0.1:9143/health#katana_ready",
            qualification_status="PENDING_LIVE_PROBE",
            fallback_capabilities=["crawlee_crawl", "httpx_http"],
            security_boundaries=["-fs rdn scope lock", "-e private-ips", "no custom auth headers", "systemd_ip_address_deny"],
            evidence_capabilities=["endpoint_inventory", "hash_chained_acquisition_ledger"],
            supports_mutation=False,
            supports_auth=False,
            resource_cost_tier=2,
        ),
        BrowserCapabilityManifest(
            capability_id="playwright_deterministic",
            tool_name="Playwright Deterministic Browser Execution",
            version="1.63.0",
            install_location="/opt/van-browser-runtime/node_modules/playwright",
            invocation_interface="http://127.0.0.1:9141",
            supported_operations=["navigate", "page_info", "describe", "click", "fill_ref", "press", "scroll", "wait", "tabs", "screenshot", "upload"],
            input_schema={"type": "object", "required": ["profile_alias", "target_domain"], "properties": {"url": {"type": "string"}, "locator": {"type": "string"}}},
            output_schema={"type": "object", "properties": {"url": {"type": "string"}, "title": {"type": "string"}, "screenshot_digest": {"type": "string"}}},
            auth_requirements="session_broker_lease_plus_secretref",
            session_compatibility=["PUBLIC_DYNAMIC_BROWSER", "ISOLATED_TEMP_BROWSER", "TASK_PERSISTENT_PROFILE"],
            browser_engine_compatibility=["chromium-1243"],
            dependencies=["vati-browser-harness.service", "chromium-1243"],
            resource_requirements={"memory_mb": 384, "cpu_weight": 35, "launches_browser": True},
            performance_characteristics={"expected_latency_ms": 2000, "concurrency_safe": False},
            known_limitations=["Requires BrowserSessionBroker lease & HMAC fence on mutating actions"],
            health_check_method="http_get:http://127.0.0.1:9141/health",
            qualification_status="PENDING_LIVE_PROBE",
            fallback_capabilities=["browser_harness", "scrapling_dynamic"],
            security_boundaries=["lease_fence_hmac", "task_scope_enforcement", "network_effect_guard", "secretref_only_fill"],
            evidence_capabilities=["screenshot_sha256", "dom_digest", "postcondition_verification", "sealed_browser_evidence"],
            supports_mutation=True,
            supports_auth=True,
            resource_cost_tier=4,
        ),
        BrowserCapabilityManifest(
            capability_id="browser_harness",
            tool_name="Browser Harness Deterministic CDP Actuator",
            version="0.1.13",
            install_location="/opt/van-browser-runtime/harness_service.py",
            invocation_interface="https://10.77.0.2:9443/harness",
            supported_operations=["navigate", "page_info", "describe", "describe_focus", "click", "fill_ref", "press", "scroll", "wait", "tabs", "screenshot", "upload", "network_candidates", "release"],
            input_schema={"type": "object", "required": ["task_id", "profile_alias", "target_domain"], "properties": {"url": {"type": "string"}, "locator": {"type": "string"}, "value_ref": {"type": "string"}}},
            output_schema={"type": "object", "properties": {"url": {"type": "string"}, "title": {"type": "string"}, "elements": {"type": "array"}, "screenshot_digest": {"type": "string"}}},
            auth_requirements="mtls_plus_session_broker_lease_plus_hmac_fence",
            session_compatibility=["PUBLIC_DYNAMIC_BROWSER", "ISOLATED_TEMP_BROWSER", "TASK_PERSISTENT_PROFILE"],
            browser_engine_compatibility=["chromium-1243"],
            dependencies=["browser-harness==0.1.13", "cdp-use==1.4.5", "van-browser-core_or_local_harness"],
            resource_requirements={"memory_mb": 384, "cpu_weight": 35, "launches_browser": True},
            performance_characteristics={"expected_latency_ms": 2200, "concurrency_safe": False},
            known_limitations=["Production helper authoring quarantined", "Raw CDP HTTP disabled"],
            health_check_method="mtls_get:/harness/health",
            qualification_status="PENDING_LIVE_PROBE",
            fallback_capabilities=["playwright_deterministic", "owner_persistent_browser", "scrapling_dynamic"],
            security_boundaries=["production_actuator_mode", "hmac_lease_fence", "hmac_effect_mac", "network_write_guard", "sealed_evidence"],
            evidence_capabilities=["screenshot_sha256", "failure_diagnostic_v1", "postcondition_verification", "network_candidates"],
            supports_mutation=True,
            supports_auth=True,
            resource_cost_tier=4,
        ),
        BrowserCapabilityManifest(
            capability_id="stagehand_semantic",
            tool_name="Stagehand Semantic Browser Layer",
            version="4.1.0",
            install_location="/opt/van-browser-runtime/stagehand_service.mjs",
            invocation_interface="https://10.77.0.2:9443/stagehand",
            supported_operations=["semantic_observe", "semantic_extract", "semantic_propose_action"],
            input_schema={"type": "object", "required": ["task_id", "profile_alias", "target_domain", "instruction"]},
            output_schema={"type": "object", "properties": {"controls": {"type": "array"}, "extraction": {"type": "object"}}},
            auth_requirements="production_gate_plus_gateway_model_key",
            session_compatibility=["PUBLIC_DYNAMIC_BROWSER", "TASK_PERSISTENT_PROFILE"],
            browser_engine_compatibility=["chromium-1243"],
            dependencies=["@browserbasehq/stagehand==4.1.0", "browser_harness", "stagehand-model-secret"],
            resource_requirements={"memory_mb": 420, "cpu_weight": 40, "launches_browser": False},
            performance_characteristics={"expected_latency_ms": 4500, "concurrency_safe": False},
            known_limitations=["Requires model_key_present=true and green production gates", "Direct /agent loop forbidden"],
            health_check_method="mtls_get:/stagehand/health+production_gates",
            qualification_status="PENDING_LIVE_PROBE",
            fallback_capabilities=["browser_harness", "playwright_deterministic", "scrapling_dynamic"],
            security_boundaries=["no_direct_agent_loop", "no_model_self_selection", "semantic_last_resort", "untrusted_external_output"],
            evidence_capabilities=["sanitized_observation", "typed_extraction_digest"],
            supports_mutation=False,
            supports_auth=True,
            resource_cost_tier=5,
        ),
        BrowserCapabilityManifest(
            capability_id="session_broker",
            tool_name="VAN Browser Session Broker",
            version="1.5.0",
            install_location="/home/ubuntu/work/van-browser-release-20261211/backend/van_gateway/browser/service.py",
            invocation_interface="python:BrowserSessionBroker",
            supported_operations=["register_profile", "acquire_lease", "renew_lease", "release_lease", "seal_evidence"],
            input_schema={"type": "object", "required": ["profile_alias", "task_id"]},
            output_schema={"type": "object", "properties": {"lease_id": {"type": "string"}, "generation": {"type": "integer"}}},
            auth_requirements="internal_browser_scope",
            session_compatibility=["PUBLIC_DYNAMIC_BROWSER", "ISOLATED_TEMP_BROWSER", "TASK_PERSISTENT_PROFILE", "AUTHORISED_OWNER_PERSISTENT", "HUMAN_ASSISTED_SESSION"],
            browser_engine_compatibility=["all"],
            dependencies=["sqlite:browser_profiles"],
            resource_requirements={"memory_mb": 10, "cpu_weight": 5, "launches_browser": False},
            performance_characteristics={"expected_latency_ms": 15, "concurrency_safe": True},
            known_limitations=["One exclusive lease per profile alias at a time"],
            health_check_method="sqlite_probe:browser_profiles",
            qualification_status="QUALIFIED_NATIVE",
            fallback_capabilities=[],
            security_boundaries=["secretref_only_never_raw_cookies", "generation_fencing", "lease_ttl_enforcement"],
            evidence_capabilities=["lease_audit", "sealed_browser_evidence"],
            supports_mutation=False,
            supports_auth=True,
            resource_cost_tier=1,
        ),
        BrowserCapabilityManifest(
            capability_id="owner_persistent_browser",
            tool_name="Persistent Owner Chromium Context (:99)",
            version="1.63.0",
            install_location="/opt/van-owner-browser/owner_browser_service.mjs",
            invocation_interface="http://127.0.0.1:9144",
            supported_operations=["tabs", "navigate", "page_info", "click", "fill_public", "press", "scroll", "wait", "screenshot", "handover_status", "close_task_tab"],
            input_schema={"type": "object", "required": ["task_id", "profile_alias", "target_domain"], "properties": {"url": {"type": "string"}, "locator": {"type": "string"}}},
            output_schema={"type": "object", "properties": {"url": {"type": "string"}, "title": {"type": "string"}, "captcha_detected": {"type": "boolean"}, "auth_wall_detected": {"type": "boolean"}, "human_intervention": {"type": "object"}}},
            auth_requirements="owner_interactive_session_lease",
            session_compatibility=["AUTHORISED_OWNER_PERSISTENT", "HUMAN_ASSISTED_SESSION"],
            browser_engine_compatibility=["chromium-1243-owner-99"],
            dependencies=["vati-owner-browser.service", "meta-muse-owner-browser.service", "dial-browser-vpn.service"],
            resource_requirements={"memory_mb": 40, "cpu_weight": 15, "launches_browser": False},
            performance_characteristics={"expected_latency_ms": 1800, "concurrency_safe": False},
            known_limitations=["Reuses existing :99 Chromium without launching another", "Refuses password/secret field fills and CAPTCHA bypass", "Never modifies pre-existing owner tabs"],
            health_check_method="http_get:http://127.0.0.1:9144/health",
            qualification_status="PENDING_LIVE_PROBE",
            fallback_capabilities=["browser_harness"],
            security_boundaries=["isolated_task_tab_only", "no_raw_cookie_export", "hmac_lease_fence", "private_ip_ssrf_block", "no_captcha_bypass", "human_novnc_handover_:99"],
            evidence_capabilities=["screenshot_sha256", "captcha_and_auth_signals", "forms_metadata", "content_digest"],
            supports_mutation=True,
            supports_auth=True,
            resource_cost_tier=2,
        ),
    ]


class DynamicCapabilityRegistry:
    """Discovers, live-probes, persists and projects Browser Fabric capabilities."""

    def __init__(
        self,
        store: Store,
        *,
        policy: BrowserPolicyEngine | None = None,
        httpx_adapter: Any | None = None,
        acquisition_runtime: Any | None = None,
        harness_adapter: Any | None = None,
        stagehand_adapter: Any | None = None,
        owner_browser_adapter: Any | None = None,
        local_harness_url: str = "http://127.0.0.1:9141",
    ) -> None:
        self.store = store
        self.policy = policy or BrowserPolicyEngine()
        self.httpx_adapter = httpx_adapter
        self.acquisition_runtime = acquisition_runtime
        self.harness_adapter = harness_adapter
        self.stagehand_adapter = stagehand_adapter
        self.owner_browser_adapter = owner_browser_adapter
        self.local_harness_url = (local_harness_url or "").rstrip("/")
        self.runtime_evidence = ExternalRuntimeRegistry(store)
        self._cache: dict[str, BrowserCapabilityManifest] = {}

    async def sync_builtins(self, *, now_ms: int | None = None) -> None:
        now = int(time.time() * 1000) if now_ms is None else now_ms
        existing_rows = await self.store.fetchall(
            "SELECT capability_id, source, enabled FROM browser_capability_manifests"
        )
        existing = {str(r["capability_id"]): dict(r) for r in existing_rows}
        for manifest in builtin_capability_manifests():
            prev = existing.get(manifest.capability_id)
            enabled = int(prev["enabled"]) if prev is not None else 1
            manifest_json = manifest.model_dump_json()
            await self.store.execute(
                """
                INSERT INTO browser_capability_manifests(
                  capability_id, manifest_json, source, enabled, created_at_ms, updated_at_ms
                ) VALUES (?, ?, 'builtin', ?, ?, ?)
                ON CONFLICT(capability_id) DO UPDATE SET
                  manifest_json = excluded.manifest_json,
                  updated_at_ms = excluded.updated_at_ms
                WHERE browser_capability_manifests.source = 'builtin'
                """,
                (manifest.capability_id, manifest_json, enabled, now, now),
            )

    async def register_capability(
        self,
        manifest: BrowserCapabilityManifest,
        *,
        source: str = "custom",
        enabled: bool = True,
        now_ms: int | None = None,
    ) -> BrowserCapabilityManifest:
        now = int(time.time() * 1000) if now_ms is None else now_ms
        stored = manifest.model_copy(update={"source": source, "enabled": enabled, "observed_at_ms": now})
        if stored.capability_id not in {
            "httpx_http", "scrapling_http", "scrapling_dynamic", "crawlee_crawl", "katana_recon",
            "playwright_deterministic", "browser_harness", "stagehand_semantic",
            "session_broker", "owner_persistent_browser",
        }:
            stored = await self._probe_manifest(
                stored,
                acq_health=None,
                acq_detail="",
                local_harness=(False, None, ""),
                now_ms=now,
            )
        await self.store.execute(
            """
            INSERT INTO browser_capability_manifests(
              capability_id, manifest_json, source, enabled, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(capability_id) DO UPDATE SET
              manifest_json = excluded.manifest_json,
              source = excluded.source,
              enabled = excluded.enabled,
              updated_at_ms = excluded.updated_at_ms
            """,
            (stored.capability_id, stored.model_dump_json(), source, 1 if enabled else 0, now, now),
        )
        self._cache[stored.capability_id] = stored
        return stored

    async def _probe_local_harness(self) -> tuple[bool, str | None, str]:
        if not self.local_harness_url:
            return False, None, "local harness unconfigured"
        try:
            async with httpx.AsyncClient(base_url=self.local_harness_url, timeout=3.0) as client:
                r = await client.get("/health")
            if r.status_code != 200:
                return False, None, f"local harness HTTP {r.status_code}"
            d = r.json()
            return d.get("ok") is True, d.get("runtime_version"), "local harness /health ok"
        except Exception as exc:
            return False, None, f"local harness unreachable: {type(exc).__name__}"

    async def _probe_acquisition_worker(self) -> tuple[dict[str, Any] | None, str]:
        if self.acquisition_runtime is None:
            return None, "acquisition runtime adapter not wired"
        try:
            return await self.acquisition_runtime.probe_health(), "acquisition /health ok"
        except Exception as exc:
            return None, f"acquisition /health failed: {exc}"

    async def _probe_custom_health(self, manifest: BrowserCapabilityManifest) -> tuple[bool, str]:
        method = manifest.health_check_method or ""
        if method.startswith("http_get:"):
            url = method.split(":", 1)[1]
            parsed = urlsplit(url)
            if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
                return False, "custom health URL must be loopback"
            try:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    resp = await client.get(url)
                return resp.status_code == 200, f"HTTP {resp.status_code}"
            except Exception as exc:
                return False, f"probe failed: {type(exc).__name__}"
        return True, "static custom capability available"

    async def _probe_manifest(
        self,
        manifest: BrowserCapabilityManifest,
        *,
        acq_health: dict[str, Any] | None,
        acq_detail: str,
        local_harness: tuple[bool, str | None, str],
        now_ms: int,
    ) -> BrowserCapabilityManifest:
        if not manifest.enabled:
            return manifest.model_copy(update={
                "operational_state": CapabilityOperationalState.NOT_AUTHORISED,
                "healthy": False,
                "functionally_qualified": False,
                "health_detail": "capability disabled in registry",
                "observed_at_ms": now_ms,
            })

        cid = manifest.capability_id
        update: dict[str, Any] = {"observed_at_ms": now_ms}

        if cid == "httpx_http":
            update.update(
                installed=True, configured=True, running=True, healthy=True,
                functionally_qualified=True,
                operational_state=CapabilityOperationalState.FUNCTIONALLY_QUALIFIED,
                qualification_status="FUNCTIONALLY_QUALIFIED",
                health_detail=f"httpx {_pkg_version('httpx', '0.28.1')} ready",
            )
        elif cid == "session_broker":
            try:
                await self.store.fetchone("SELECT COUNT(*) FROM browser_profiles")
                update.update(
                    installed=True, configured=True, running=True, healthy=True,
                    functionally_qualified=True,
                    operational_state=CapabilityOperationalState.FUNCTIONALLY_QUALIFIED,
                    qualification_status="FUNCTIONALLY_QUALIFIED",
                    health_detail="browser_profiles & lease broker ready",
                )
            except Exception as exc:
                update.update(
                    installed=True, configured=True, running=False, healthy=False,
                    functionally_qualified=False,
                    operational_state=CapabilityOperationalState.DEGRADED,
                    health_detail=f"broker DB check failed: {exc}",
                )
        elif cid in {"scrapling_http", "scrapling_dynamic", "crawlee_crawl", "katana_recon"}:
            if acq_health is None:
                update.update(
                    installed=True, configured=True, running=False, healthy=False,
                    functionally_qualified=False,
                    operational_state=CapabilityOperationalState.UNAVAILABLE,
                    qualification_status="UNAVAILABLE",
                    health_detail=acq_detail,
                )
            else:
                ev_map = {
                    "scrapling_http": ("web_acquisition", bool(acq_health.get("scrapling")), "scrapling"),
                    "scrapling_dynamic": ("web_acquisition_scrapling_browser", bool(acq_health.get("chromium_ready")), "scrapling"),
                    "crawlee_crawl": ("web_acquisition_crawlee", bool(acq_health.get("crawlee_ready")), "crawlee"),
                    "katana_recon": ("web_acquisition_katana", bool(acq_health.get("katana_ready")), "katana"),
                }
                ev_cap, worker_ready, ver_key = ev_map[cid]
                ev = None
                try:
                    ev = await self.runtime_evidence.get_evidence(ev_cap)
                except Exception:
                    ev = None
                ver = str(acq_health.get(ver_key) or manifest.version)
                if not worker_ready:
                    update.update(
                        installed=bool(acq_health.get(ver_key)), configured=True, running=True,
                        healthy=False, functionally_qualified=False,
                        operational_state=CapabilityOperationalState.DEGRADED,
                        qualification_status="WORKER_NOT_READY",
                        health_detail=f"{cid} reported not ready by acquisition worker",
                    )
                elif ev is not None:
                    update.update(
                        installed=True, configured=True, running=True, healthy=True,
                        functionally_qualified=True, version=ver,
                        operational_state=CapabilityOperationalState.FUNCTIONALLY_QUALIFIED,
                        qualification_status=f"QUALIFIED:{ev.evidence_pointer}",
                        health_detail=f"live worker ready & certified ({ev.evidence_pointer})",
                    )
                else:
                    update.update(
                        installed=True, configured=True, running=True, healthy=True,
                        functionally_qualified=False, version=ver,
                        operational_state=CapabilityOperationalState.HEALTHY,
                        qualification_status="HEALTHY_AWAITING_CANARY",
                        health_detail="worker reports ready; certification canary pending",
                    )
        elif cid == "playwright_deterministic":
            ok, ver, detail = local_harness
            if ok:
                update.update(
                    installed=True, configured=True, running=True, healthy=True,
                    functionally_qualified=True,
                    operational_state=CapabilityOperationalState.FUNCTIONALLY_QUALIFIED,
                    qualification_status="QUALIFIED_LOCAL_PLAYWRIGHT_HARNESS",
                    health_detail=f"local harness {ver or '0.1.13'} + Playwright 1.63.0 healthy",
                )
            else:
                update.update(
                    installed=True, configured=True, running=False, healthy=False,
                    functionally_qualified=False,
                    operational_state=CapabilityOperationalState.DEGRADED,
                    qualification_status="DEGRADED",
                    health_detail=detail,
                )
        elif cid == "browser_harness":
            if self.harness_adapter is None:
                ok, ver, detail = local_harness
                update.update(
                    installed=True, configured=ok, running=ok, healthy=ok,
                    functionally_qualified=False,
                    operational_state=CapabilityOperationalState.HEALTHY if ok else CapabilityOperationalState.UNAVAILABLE,
                    health_detail=detail,
                )
            else:
                st = await self.harness_adapter.status()
                live_ok = st.live_probe_success is True
                qualified = st.state is RuntimeState.READY and live_ok
                op_state = (
                    CapabilityOperationalState.FUNCTIONALLY_QUALIFIED
                    if qualified
                    else CapabilityOperationalState.HEALTHY if live_ok
                    else CapabilityOperationalState.DEGRADED if st.configured
                    else CapabilityOperationalState.UNAVAILABLE
                )
                # Keep fallback note if remote mTLS is down but local harness works
                detail = st.detail or (st.live_probe_error_code or st.state.value)
                if not live_ok and local_harness[0]:
                    op_state = CapabilityOperationalState.HEALTHY
                    detail = f"remote harness {detail}; local harness fallback healthy"
                update.update(
                    installed=True, configured=st.configured, running=live_ok or local_harness[0],
                    healthy=live_ok or local_harness[0], functionally_qualified=qualified,
                    operational_state=op_state,
                    qualification_status=st.state.value,
                    health_detail=detail,
                )
        elif cid == "stagehand_semantic":
            if self.stagehand_adapter is None:
                update.update(
                    installed=True, configured=False, running=False, healthy=False,
                    functionally_qualified=False,
                    operational_state=CapabilityOperationalState.UNAVAILABLE,
                    qualification_status="UNCONFIGURED",
                    health_detail="stagehand adapter not wired",
                )
            else:
                st = await self.stagehand_adapter.status()
                if st.state is RuntimeState.READY and st.live_probe_success is True:
                    update.update(
                        installed=True, configured=True, running=True, healthy=True,
                        functionally_qualified=True,
                        operational_state=CapabilityOperationalState.FUNCTIONALLY_QUALIFIED,
                        qualification_status="FUNCTIONALLY_QUALIFIED",
                        health_detail="stagehand live & production gates green",
                    )
                elif st.state is RuntimeState.POLICY_DISABLED:
                    update.update(
                        installed=True, configured=False, running=True, healthy=False,
                        functionally_qualified=False,
                        operational_state=CapabilityOperationalState.NOT_AUTHORISED,
                        qualification_status=st.state.value,
                        health_detail=st.detail or "production gate or model key pending",
                    )
                else:
                    update.update(
                        installed=True, configured=st.configured, running=bool(st.live_probe_success),
                        healthy=bool(st.live_probe_success), functionally_qualified=False,
                        operational_state=CapabilityOperationalState.DEGRADED,
                        qualification_status=st.state.value,
                        health_detail=st.detail or st.degraded_code or "stagehand unavailable",
                    )
        elif cid == "owner_persistent_browser":
            if self.owner_browser_adapter is None:
                update.update(
                    installed=True, configured=False, running=False, healthy=False,
                    functionally_qualified=False,
                    operational_state=CapabilityOperationalState.UNAVAILABLE,
                    qualification_status="UNCONFIGURED",
                    health_detail="owner browser adapter not wired",
                )
            else:
                st = await self.owner_browser_adapter.status()
                ok = st.state is RuntimeState.READY
                update.update(
                    installed=True, configured=st.configured, running=ok, healthy=ok,
                    functionally_qualified=ok,
                    operational_state=(
                        CapabilityOperationalState.FUNCTIONALLY_QUALIFIED
                        if ok
                        else CapabilityOperationalState.DEGRADED
                    ),
                    qualification_status=st.state.value,
                    health_detail=st.detail or st.degraded_code or st.state.value,
                )
        else:
            ok, detail = await self._probe_custom_health(manifest)
            update.update(
                installed=True, configured=True, running=ok, healthy=ok,
                functionally_qualified=ok,
                operational_state=(
                    CapabilityOperationalState.FUNCTIONALLY_QUALIFIED
                    if ok
                    else CapabilityOperationalState.DEGRADED
                ),
                qualification_status="CUSTOM_QUALIFIED" if ok else "CUSTOM_DEGRADED",
                health_detail=detail,
            )

        return manifest.model_copy(update=update)

    async def discover(
        self,
        *,
        refresh: bool = True,
        requires_auth: bool | None = None,
        mutating: bool | None = None,
        target_domain: str | None = None,
        action_class: ActionClass | None = None,
    ) -> list[BrowserCapabilityManifest]:
        """Discover all registered capabilities with live operational state."""
        await self.sync_builtins()
        rows = await self.store.fetchall(
            "SELECT capability_id, manifest_json, source, enabled FROM browser_capability_manifests "
            "ORDER BY capability_id"
        )
        now = int(time.time() * 1000)
        if refresh or not self._cache:
            acq_health, acq_detail = await self._probe_acquisition_worker()
            local_harness = await self._probe_local_harness()
        else:
            acq_health, acq_detail, local_harness = None, "cached", (False, None, "cached")

        results: list[BrowserCapabilityManifest] = []
        for row in rows:
            manifest = BrowserCapabilityManifest.model_validate_json(str(row["manifest_json"]))
            manifest = manifest.model_copy(update={
                "source": str(row["source"]),
                "enabled": bool(row["enabled"]),
            })
            if refresh or manifest.capability_id not in self._cache:
                manifest = await self._probe_manifest(
                    manifest,
                    acq_health=acq_health,
                    acq_detail=acq_detail,
                    local_harness=local_harness,
                    now_ms=now,
                )
                self._cache[manifest.capability_id] = manifest
            else:
                manifest = self._cache[manifest.capability_id]
            manifest = self.project_for_assignment(
                manifest,
                requires_auth=requires_auth,
                mutating=mutating,
                target_domain=target_domain,
                action_class=action_class,
            )
            results.append(manifest)
        return results

    def project_for_assignment(
        self,
        manifest: BrowserCapabilityManifest,
        *,
        requires_auth: bool | None = None,
        mutating: bool | None = None,
        target_domain: str | None = None,
        action_class: ActionClass | None = None,
    ) -> BrowserCapabilityManifest:
        """Distinguish INCOMPATIBLE and NOT_AUTHORISED for a specific assignment."""
        if manifest.operational_state in {
            CapabilityOperationalState.UNAVAILABLE,
            CapabilityOperationalState.DEGRADED,
            CapabilityOperationalState.NOT_AUTHORISED,
        }:
            return manifest
        if action_class in {ActionClass.A4, ActionClass.A5}:
            return manifest.model_copy(update={
                "operational_state": CapabilityOperationalState.NOT_AUTHORISED,
                "health_detail": f"action class {action_class.value} requires explicit owner biometric authorization",
            })
        if mutating is True:
            if not manifest.supports_mutation:
                return manifest.model_copy(update={
                    "operational_state": CapabilityOperationalState.INCOMPATIBLE,
                    "health_detail": "read-only capability incompatible with mutating requirement",
                })
            if target_domain and target_domain not in self.policy.policy.admitted_domains:
                return manifest.model_copy(update={
                    "operational_state": CapabilityOperationalState.NOT_AUTHORISED,
                    "health_detail": f"domain {target_domain} is not admitted for mutation in config/browser/domains.yaml",
                })
        if requires_auth is True and not manifest.supports_auth:
            return manifest.model_copy(update={
                "operational_state": CapabilityOperationalState.INCOMPATIBLE,
                "health_detail": "public-only capability cannot access authenticated contexts",
            })
        return manifest

    async def get(self, capability_id: str, *, refresh: bool = True) -> BrowserCapabilityManifest | None:
        caps = await self.discover(refresh=refresh)
        return next((c for c in caps if c.capability_id == capability_id), None)

    async def health_summary(self) -> dict[str, Any]:
        caps = await self.discover(refresh=True)
        by_state: dict[str, int] = {}
        for cap in caps:
            by_state[cap.operational_state.value] = by_state.get(cap.operational_state.value, 0) + 1
        return {
            "total_capabilities": len(caps),
            "by_operational_state": by_state,
            "capabilities": [
                {
                    "capability_id": c.capability_id,
                    "tool_name": c.tool_name,
                    "version": c.version,
                    "operational_state": c.operational_state.value,
                    "installed": c.installed,
                    "configured": c.configured,
                    "running": c.running,
                    "healthy": c.healthy,
                    "functionally_qualified": c.functionally_qualified,
                    "qualification_status": c.qualification_status,
                    "health_detail": c.health_detail,
                }
                for c in caps
            ],
        }


__all__ = [
    "BrowserCapabilityManifest",
    "CapabilityOperationalState",
    "DynamicCapabilityRegistry",
    "builtin_capability_manifests",
]
