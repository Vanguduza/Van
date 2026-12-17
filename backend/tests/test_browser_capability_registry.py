"""Tests for VAN Browser Fabric Dynamic Capability Registry (Section 7)."""

from __future__ import annotations

import json
import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient

from tests.conftest_automation import make_store
from van_gateway.app import create_app
from van_gateway.automation.external_runtime import ExternalRuntimeRegistry, ReadinessEvidence
from van_gateway.browser.capability_registry import (
    BrowserCapabilityManifest,
    CapabilityOperationalState,
)
from van_gateway.config import get_settings

INGRESS = "cap-reg-ingress-0123456789abcdef012345"
BROWSER = "cap-reg-browser-0123456789abcdef012345"
HEADERS = {"X-Van-Ingress-Token": INGRESS, "X-Van-Internal-Token": BROWSER}


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("VAN_DATABASE_PATH", str(tmp_path / "capreg.sqlite3"))
    monkeypatch.setenv("VAN_HERMES_BASE_URL", "http://hermes.invalid")
    monkeypatch.setenv("VAN_GOOGLE_TOKEN_FERNET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("VAN_DEVICE_SECRET_FERNET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("VAN_INGRESS_TOKEN", INGRESS)
    monkeypatch.setenv("VAN_INTERNAL_CONTROL_TOKEN", "")
    monkeypatch.setenv("VAN_INTERNAL_CONTROL_SCOPED_TOKENS", f"browser,runtime:{BROWSER}")
    monkeypatch.setenv("VAN_DEVICE_ENROLMENT_TOKEN", "")
    monkeypatch.setenv("VAN_OBSERVABILITY_TOKEN", "")
    monkeypatch.setenv("VAN_BROWSER_ENABLED", "1")
    get_settings.cache_clear()
    try:
        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            yield ac, app
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_builtin_auto_discovery_and_manifest_completeness(client):
    ac, app = client
    await app.state.store.migrate()
    resp = await ac.get("/v1/browser/capabilities?refresh=false", headers=HEADERS)
    assert resp.status_code == 200, resp.text
    caps = resp.json()["capabilities"]
    by_id = {c["capability_id"]: c for c in caps}
    expected = {
        "httpx_http", "scrapling_http", "scrapling_dynamic", "crawlee_crawl",
        "katana_recon", "playwright_deterministic", "browser_harness",
        "stagehand_semantic", "session_broker", "owner_persistent_browser",
    }
    assert expected.issubset(by_id.keys())
    required_keys = {
        "capability_id", "tool_name", "version", "install_location", "invocation_interface",
        "supported_operations", "input_schema", "output_schema", "auth_requirements",
        "session_compatibility", "browser_engine_compatibility", "dependencies",
        "resource_requirements", "performance_characteristics", "known_limitations",
        "health_check_method", "qualification_status", "fallback_capabilities",
        "security_boundaries", "evidence_capabilities", "operational_state",
    }
    for cap in caps:
        assert required_keys.issubset(cap.keys())


@pytest.mark.asyncio
async def test_live_health_distinguishes_installed_running_vs_qualified(tmp_path, monkeypatch):
    store = await make_store(tmp_path)
    monkeypatch.setenv("VAN_BROWSER_ENABLED", "1")
    get_settings.cache_clear()
    from van_gateway.browser.api import BrowserApi

    api = BrowserApi(store, get_settings())
    # Mock acquisition worker where scrapling=0.4.15 & chromium_ready=True, katana_ready=False, NO canary evidence yet
    def acq_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={
                "ok": True,
                "service": "van-web-acquisition-worker/1.1.0",
                "scrapling": "0.4.15",
                "crawlee": "1.10.2",
                "crawlee_ready": True,
                "katana": None,
                "katana_ready": False,
                "chromium_ready": True,
                "auth_surface": False,
                "challenge_solver_enabled": False,
            })
        return httpx.Response(404, json={"error": "NOT_FOUND"})

    api.acquisition_runtime.transport = httpx.MockTransport(acq_handler)
    api.owner_browser_adapter.transport = httpx.MockTransport(
        lambda r: httpx.Response(503, json={"ok": False, "error": "CDP_DOWN"})
    )
    api.capability_registry.local_harness_url = ""

    caps = await api.capability_registry.discover(refresh=True)
    by_id = {c.capability_id: c for c in caps}

    # Installed + running + healthy without canary evidence -> HEALTHY, NOT FUNCTIONALLY_QUALIFIED
    assert by_id["scrapling_http"].operational_state is CapabilityOperationalState.HEALTHY
    assert by_id["scrapling_http"].functionally_qualified is False
    # Katana binary missing -> DEGRADED
    assert by_id["katana_recon"].operational_state is CapabilityOperationalState.DEGRADED
    # Owner browser down -> DEGRADED
    assert by_id["owner_persistent_browser"].operational_state is CapabilityOperationalState.DEGRADED

    # Record certification evidence for scrapling_http -> promotes to FUNCTIONALLY_QUALIFIED
    reg = ExternalRuntimeRegistry(store)
    await reg.record_evidence(ReadinessEvidence(
        capability="web_acquisition",
        evidence_pointer="web-acquisition-evidence://wacqev_test",
        runtime_version="van-web-acquisition-worker/1.1.0",
    ))
    caps2 = await api.capability_registry.discover(refresh=True)
    by_id2 = {c.capability_id: c for c in caps2}
    assert by_id2["scrapling_http"].operational_state is CapabilityOperationalState.FUNCTIONALLY_QUALIFIED
    assert by_id2["scrapling_http"].functionally_qualified is True


@pytest.mark.asyncio
async def test_dynamic_custom_capability_registration_and_projection(client):
    ac, app = client
    await app.state.store.migrate()
    custom = BrowserCapabilityManifest(
        capability_id="custom_structured_parser",
        tool_name="Custom Structured HTML Extractor",
        version="1.0.0",
        install_location="/opt/van-custom/parser.py",
        invocation_interface="http://127.0.0.1:9999/parse",
        supported_operations=["extract_tables"],
        auth_requirements="none",
        session_compatibility=["UNAUTHENTICATED_HTTP"],
        browser_engine_compatibility=["none"],
        health_check_method="static",
        qualification_status="CUSTOM_QUALIFIED",
        custom_endpoint="http://127.0.0.1:9999/parse",
        supports_mutation=False,
        supports_auth=False,
    )
    reg = await ac.post(
        "/v1/browser/capabilities/register",
        headers=HEADERS,
        json={"manifest": custom.model_dump(mode="json"), "source": "custom", "enabled": True},
    )
    assert reg.status_code == 200, reg.text

    # Public discovery sees custom capability immediately
    disc = await ac.post("/v1/browser/capabilities/discover", headers=HEADERS, json={"refresh": False})
    assert disc.status_code == 200
    by_id = {c["capability_id"]: c for c in disc.json()["capabilities"]}
    assert "custom_structured_parser" in by_id
    assert by_id["custom_structured_parser"]["operational_state"] == "FUNCTIONALLY_QUALIFIED"

    # Assignment requiring auth marks public-only capability INCOMPATIBLE; non-admitted mutation marks NOT_AUTHORISED
    disc_auth = await ac.post(
        "/v1/browser/capabilities/discover",
        headers=HEADERS,
        json={"refresh": False, "requires_auth": True},
    )
    auth_map = {c["capability_id"]: c for c in disc_auth.json()["capabilities"]}
    assert auth_map["custom_structured_parser"]["operational_state"] == "INCOMPATIBLE"

    disc_mut = await ac.post(
        "/v1/browser/capabilities/discover",
        headers=HEADERS,
        json={"refresh": False, "mutating": True, "target_domain": "unadmitted.example"},
    )
    mut_map = {c["capability_id"]: c for c in disc_mut.json()["capabilities"]}
    assert mut_map["browser_harness"]["operational_state"] == "NOT_AUTHORISED"
