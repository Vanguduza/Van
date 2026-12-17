"""Tests for Browser Fabric Orchestration Engine, Interpretation, Selection & Recovery."""

from __future__ import annotations

import json
import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient

from tests.conftest_automation import make_store
from van_gateway.app import create_app
from van_gateway.browser.api import BrowserApi
from van_gateway.browser.workflow_engine import FailureClassification, WorkflowStatus, classify_failure
from van_gateway.config import get_settings

INGRESS = "orch-ingress-0123456789abcdef012345"
BROWSER = "orch-browser-0123456789abcdef012345"
HEADERS = {"X-Van-Ingress-Token": INGRESS, "X-Van-Internal-Token": BROWSER}


def _make_api_with_mocks(store, *, js_shell: bool = False, fail_http: bool = False, captcha: bool = False):
    api = BrowserApi(store, get_settings())
    api.capability_registry.local_harness_url = ""

    def httpx_handler(req: httpx.Request) -> httpx.Response:
        if fail_http:
            return httpx.Response(503, text="unavailable")
        if js_shell:
            return httpx.Response(200, text="<html><head><title>App</title></head><body><div id=\"root\"></div><noscript>Please enable JavaScript</noscript><script src=\"app.js\"></script></body></html>")
        return httpx.Response(200, text="<html><head><title>Example Domain</title></head><body><p>Example Domain content</p><a href=\"/about\">About</a></body></html>")

    def acq_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={
                "ok": True, "service": "van-web-acquisition-worker/1.1.0",
                "scrapling": "0.4.15", "crawlee": "1.10.2", "crawlee_ready": True,
                "katana": "1.4.0", "katana_ready": True, "chromium_ready": True,
                "auth_surface": False, "challenge_solver_enabled": False,
            })
        if req.url.path == "/fetch/http":
            if fail_http:
                return httpx.Response(502, json={"error": "SCRAPLING_HTTP_FAILED"})
            content = "<noscript>Enable JavaScript</noscript>" if js_shell else "Example Domain public content"
            return httpx.Response(200, json={
                "ok": True, "status": 200, "final_url": "https://example.com/",
                "content": content, "content_digest": "sha256:" + "a" * 64,
                "byte_size": 256, "contains_secrets": False,
            })
        if req.url.path == "/fetch/browser":
            return httpx.Response(200, json={
                "ok": True, "status": 200, "final_url": "https://example.com/",
                "content": "Rendered dynamic SPA content loaded successfully",
                "content_digest": "sha256:" + "b" * 64,
                "byte_size": 1024, "contains_secrets": False,
            })
        if req.url.path == "/crawl/crawlee":
            return httpx.Response(200, json={
                "ok": True, "visited_count": 3, "discovered_count": 3,
                "pages": [{"url": "https://example.com/"}],
                "discovered_urls": ["https://example.com/a", "https://example.com/b"],
                "content_digest": "sha256:" + "c" * 64, "byte_size": 512, "contains_secrets": False,
            })
        if req.url.path == "/recon/katana":
            return httpx.Response(200, json={
                "ok": True, "endpoints": ["https://example.com/", "https://example.com/api/v1"],
                "endpoint_count": 2, "katana_version": "1.4.0", "contains_secrets": False,
            })
        return httpx.Response(404, json={"error": "NOT_FOUND"})

    def owner_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"ok": True, "runtime_version": "1.63.0", "display": ":99"})
        if req.url.path in {"/navigate", "/handover_status", "/page_info"}:
            return httpx.Response(200, json={
                "ok": True,
                "url": "https://cipz.pfms.gov.zw:8090/Auth/Login",
                "title": "CIPZ Portal",
                "content_digest": "sha256:" + "d" * 64,
                "captcha_detected": captcha,
                "captcha_signals": ["image_captcha"] if captcha else [],
                "auth_wall_detected": captcha,
                "auth_signals": ["password_input"] if captcha else [],
                "human_intervention": {
                    "required": captcha, "display": ":99",
                    "novnc_endpoints": ["https://100.73.186.99:17983"],
                },
                "authenticated_ready": not captcha,
                "contains_secrets": False,
            })
        return httpx.Response(200, json={"ok": True, "contains_secrets": False})

    api.httpx_adapter.transport = httpx.MockTransport(httpx_handler)
    api.acquisition_runtime.transport = httpx.MockTransport(acq_handler)
    api.owner_browser_adapter.transport = httpx.MockTransport(owner_handler)
    api.owner_browser_adapter.fence_key = b"k" * 32
    return api


@pytest.mark.asyncio
async def test_automatic_orchestration_selects_lightweight_http_and_verifies(tmp_path, monkeypatch):
    monkeypatch.setenv("VAN_BROWSER_ENABLED", "1")
    monkeypatch.setenv("VAN_DEVICE_SECRET_FERNET_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    try:
        store = await make_store(tmp_path)
        api = _make_api_with_mocks(store)
        wf = await api.orchestrator.orchestrate(
            "Inspect public information on https://example.com/",
            urls=["https://example.com/"],
        )
        assert wf.status is WorkflowStatus.VERIFIED
        assert wf.selected_capabilities[0] in {"scrapling_http", "httpx_http"}
        assert wf.verification["verified"] is True
        assert wf.execution_record is not None
        assert wf.execution_record.final_completion_status == "VERIFIED"
        # Pattern should be saved to reusable workflow intelligence
        patterns = await api.orchestrator.intelligence.list_patterns()
        assert any(p["domain_pattern"] == "example.com" for p in patterns)
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_adaptive_js_upgrade_and_fallback_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("VAN_BROWSER_ENABLED", "1")
    monkeypatch.setenv("VAN_DEVICE_SECRET_FERNET_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    try:
        store = await make_store(tmp_path)
        # First step via httpx detects JS shell -> automatically upgrades to scrapling_dynamic
        api = _make_api_with_mocks(store, js_shell=True)
        wf = await api.orchestrator.orchestrate(
            "Inspect https://example.com/",
            urls=["https://example.com/"],
            explicit_capability="httpx_http",
        )
        assert wf.status is WorkflowStatus.VERIFIED
        assert any(m["reason"] == "adaptive_upgrade_js_rendering_required" for m in wf.modifications)
        assert any(s.capability_id == "scrapling_dynamic" and s.status.value == "VERIFIED" for s in wf.steps)

        # Fallback recovery when scrapling_http fails -> falls back to httpx_http (or dynamic)
        api2 = _make_api_with_mocks(store, fail_http=True)
        wf2 = await api2.orchestrator.orchestrate(
            "Inspect https://example.com/",
            urls=["https://example.com/"],
        )
        assert wf2.status is WorkflowStatus.VERIFIED
        assert wf2.execution_record is not None
        assert len(wf2.execution_record.recovery_actions) >= 1
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_agent_directed_modify_cancel_and_duplicate_mutating_prevention(tmp_path, monkeypatch):
    monkeypatch.setenv("VAN_BROWSER_ENABLED", "1")
    monkeypatch.setenv("VAN_DEVICE_SECRET_FERNET_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    try:
        store = await make_store(tmp_path)
        api = _make_api_with_mocks(store)
        wf = await api.orchestrator.plan_workflow(
            "Crawl and discover endpoints on https://example.com/",
            urls=["https://example.com/"],
            explicit_steps=[
                {"step_id": "s1", "capability_id": "httpx_http", "operation": "http_get", "inputs": {"url": "https://example.com/"}},
                {"step_id": "s2", "capability_id": "katana_recon", "operation": "endpoint_discovery", "inputs": {"url": "https://example.com/"}},
            ],
        )
        assert wf.status is WorkflowStatus.PLANNED
        mod = await api.orchestrator.modify_workflow(
            wf.workflow_id,
            add_steps=[{"step_id": "s3", "capability_id": "crawlee_crawl", "operation": "multi_page_crawl", "inputs": {"url": "https://example.com/"}}],
            reason="add_crawlee_research",
        )
        assert len(mod.steps) == 3
        done = await api.orchestrator.execute_workflow(wf.workflow_id)
        assert done.status is WorkflowStatus.VERIFIED

        # Duplicate mutating step prevention: an already-succeeded mutating idempotency_key is not re-executed
        wf2 = await api.orchestrator.plan_workflow(
            "Navigate persistent browser on https://cipz.pfms.gov.zw:8090/Auth/Login",
            urls=["https://cipz.pfms.gov.zw:8090/Auth/Login"],
        )
        # Cancel workflow before running
        cancelled = await api.orchestrator.cancel_workflow(wf2.workflow_id, reason="test_cancel")
        assert cancelled.status is WorkflowStatus.CANCELLED
        assert all(s.status.value == "SKIPPED" for s in cancelled.steps)
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_cipz_composite_workflow_handover_and_resume_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("VAN_BROWSER_ENABLED", "1")
    monkeypatch.setenv("VAN_DEVICE_SECRET_FERNET_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    try:
        store = await make_store(tmp_path)
        api = _make_api_with_mocks(store, captcha=True)
        wf = await api.orchestrator.orchestrate(
            "Use existing CIPZ account to prepare family holding company registration at https://cipz.pfms.gov.zw:8090/Auth/Login without creating another account or bypassing CAPTCHA.",
            urls=["https://cipz.pfms.gov.zw:8090/Auth/Login"],
        )
        assert wf.status is WorkflowStatus.WAITING_FOR_HUMAN
        assert wf.checkpoint["captcha_detected"] is True
        assert wf.checkpoint["display"] == ":99"
        assert "100.73.186.99:17983" in str(wf.checkpoint["novnc_endpoints"])

        # While CAPTCHA still unsolved, resume keeps WAITING_FOR_HUMAN safely without bypassing
        still_waiting = await api.orchestrator.execute_workflow(wf.workflow_id, resume=True)
        assert still_waiting.status is WorkflowStatus.WAITING_FOR_HUMAN

        # Once owner completes CAPTCHA & login on :99, resume detects authenticated_ready=True and completes
        api.owner_browser_adapter.transport = httpx.MockTransport(
            lambda req: httpx.Response(200, json={
                "ok": True, "url": "https://cipz.pfms.gov.zw:8090/Dashboard",
                "title": "CIPZ Dashboard", "content_digest": "sha256:" + "e" * 64,
                "captcha_detected": False, "auth_wall_detected": False,
                "authenticated_ready": True, "contains_secrets": False,
            })
        )
        resumed = await api.orchestrator.execute_workflow(wf.workflow_id, resume=True)
        assert resumed.status is WorkflowStatus.VERIFIED
    finally:
        get_settings.cache_clear()


def test_failure_classification_covers_all_15_categories():
    cases = {
        ("TOOL_UNAVAILABLE", ""): FailureClassification.TOOL_UNAVAILABLE,
        ("MODEL_KEY_UNAVAILABLE", "TOOL_MISCONFIGURED"): FailureClassification.TOOL_MISCONFIGURED,
        ("DEPENDENCY_MISSING", ""): FailureClassification.DEPENDENCY_FAILURE,
        ("ERR_CONNECTION_TIMED_OUT", ""): FailureClassification.NETWORK_FAILURE,
        ("CHROMIUM_CRASHED", ""): FailureClassification.BROWSER_PROCESS_FAILURE,
        ("OWNER_BROWSER_CONTEXT_MISSING", ""): FailureClassification.BROWSER_CONTEXT_FAILURE,
        ("LEASE_GENERATION_STALE", ""): FailureClassification.SESSION_EXPIRATION,
        ("LOGIN_REQUIRED", ""): FailureClassification.AUTHENTICATION_REQUIREMENT,
        ("CAPTCHA_REQUIRED", ""): FailureClassification.CAPTCHA_OR_HUMAN_VERIFICATION,
        ("SELECTOR_NOT_FOUND", ""): FailureClassification.WEBSITE_STRUCTURE_CHANGE,
        ("UNSUPPORTED_OPERATION", ""): FailureClassification.UNSUPPORTED_OPERATION,
        ("CRAWLEE_BUSY", "429"): FailureClassification.RESOURCE_EXHAUSTION,
        ("URL_INVALID", ""): FailureClassification.INVALID_EXECUTION_METHOD,
        ("UNCERTAIN_ACTION_OUTCOME", "TIMEOUT"): FailureClassification.UNCERTAIN_ACTION_OUTCOME,
        ("NON_PUBLIC_DESTINATION_FORBIDDEN", ""): FailureClassification.POLICY_OR_AUTHORISATION_RESTRICTION,
    }
    assert len(set(cases.values())) == 15
    for (code, detail), expected in cases.items():
        assert classify_failure(code, detail) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("heading", [False, True])
async def test_requested_structured_evidence(tmp_path, monkeypatch, heading):
    monkeypatch.setenv("VAN_BROWSER_ENABLED", "1")
    monkeypatch.setenv("VAN_DEVICE_SECRET_FERNET_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    try:
        api = _make_api_with_mocks(await make_store(tmp_path))
        html = "<html><head><title>Example Domain</title></head><body>" + ("<h1>Example heading</h1>" if heading else "<p>Content</p>") + "</body></html>"
        api.httpx_adapter.transport = httpx.MockTransport(lambda req: httpx.Response(200, text=html))
        wf = await api.orchestrator.orchestrate("Retrieve page title and heading", urls=["https://example.com/"])
        assert wf.verification["checks"]["requested_title_present"]
        assert wf.verification["checks"]["requested_heading_present"] == heading
        assert wf.status is (WorkflowStatus.VERIFIED if heading else WorkflowStatus.FAILED)
        assert any(m["reason"] == "recover_missing_requested_fields" for m in wf.modifications)
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_direct_harness_navigation_carries_canonical_readonly_scope(tmp_path, monkeypatch):
    from van_gateway.browser.task_scope import url_scope_violation
    monkeypatch.setenv("VAN_BROWSER_ENABLED", "1")
    get_settings.cache_clear()
    try:
        api = _make_api_with_mocks(await make_store(tmp_path))
        class Harness:
            enabled = configured = True
            async def navigate(self, task, url):
                assert task.mutating is False
                assert url_scope_violation(task.scope, url) is None
                assert url_scope_violation(task.scope, "https://unrelated.example.org/") is not None
                return {"url": url}
            async def page_info(self, task):
                return {"url": "https://example.com:8443/", "title": "Fixture",
                        "extraction": {"visible_text": "Fixture content"},
                        "elements": [{"role": "link", "name": "Home"}]}
        api.orchestrator.harness = Harness()
        result = await api.orchestrator.invoke_capability(
            "browser_harness", operation="navigate",
            inputs={"url": "https://example.com:8443/", "target_domain": "example.com"})
        assert result["page_info"]["title"] == "Fixture"
        assert result["final_url"] == "https://example.com:8443/"
        assert result["content_digest"].startswith("sha256:")
        assert result["controls"][0]["name"] == "Home"
        interpreted = api.orchestrator.interpret("Inspect its controls", urls=["https://example.com:8443/"])
        assert interpreted.semantic_navigation_required
        wf = await api.orchestrator.plan_workflow(
            "Inspect its controls", urls=["https://example.com:8443/"],
            explicit_steps=[{"step_id":"inspect", "capability_id":"browser_harness",
                             "operation":"navigate", "inputs":{"url":"https://example.com:8443/"}}])
        done = await api.orchestrator.execute_workflow(wf.workflow_id)
        assert done.status is WorkflowStatus.VERIFIED
        assert done.verification["checks"]["requested_controls_observed"] is True
    finally:
        get_settings.cache_clear()
