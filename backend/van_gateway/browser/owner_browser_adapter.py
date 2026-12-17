"""Adapter for the persistent owner Chromium browser on display :99 (CDP 9225)."""

from __future__ import annotations

from typing import Any

import httpx

from van_gateway.automation.external_runtime import (
    ExternalRuntimeRegistry,
    ExternalRuntimeStatus,
    RuntimeState,
)
from van_gateway.browser.adapters import (
    BrowserAdapterError,
    current_harness_lease_fence,
    harness_fence_mac,
    load_harness_fence_key,
)
from van_gateway.browser.models import BrowserTask, InjectionAssessment
from van_gateway.browser.policy import BrowserPolicyEngine


class HttpOwnerPersistentBrowserAdapter:
    """Typed client for `vati-owner-browser.service` (127.0.0.1:9144 -> :99 CDP 9225)."""

    CAPABILITY = "owner_persistent_browser"
    MUTATING_PATHS = frozenset({
        "/navigate", "/click", "/fill_public", "/press", "/scroll", "/close_task_tab",
    })

    def __init__(
        self,
        registry: ExternalRuntimeRegistry,
        *,
        base_url: str = "http://127.0.0.1:9144",
        enabled: bool = True,
        fence_key: bytes | None = None,
        fence_key_file: str = "",
        timeout_seconds: float = 40.0,
        transport: httpx.AsyncBaseTransport | None = None,
        policy: BrowserPolicyEngine | None = None,
    ) -> None:
        self.registry = registry
        self.base_url = (base_url or "").rstrip("/")
        self.enabled = enabled
        self.fence_key = fence_key
        if self.fence_key is None and fence_key_file:
            try:
                self.fence_key = load_harness_fence_key(fence_key_file)
            except (OSError, ValueError):
                self.fence_key = None
        self.timeout_seconds = timeout_seconds
        self.transport = transport
        self.policy = policy or BrowserPolicyEngine()

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def _assert_usable(self) -> None:
        if not self.enabled:
            raise BrowserAdapterError("OWNER_BROWSER_DISABLED")
        if not self.configured:
            raise BrowserAdapterError("OWNER_BROWSER_UNCONFIGURED")

    def _envelope(self, task: BrowserTask, **extra: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "task_id": task.task_id,
            "profile_alias": task.profile_alias,
            "target_domain": task.target_domain,
            **extra,
        }
        fence = current_harness_lease_fence()
        if fence is not None and fence.profile_alias == task.profile_alias:
            payload["lease_holder_id"] = fence.holder_id
            payload["lease_generation"] = int(fence.generation)
            if self.fence_key is not None:
                payload["lease_mac"] = harness_fence_mac(
                    self.fence_key,
                    fence.profile_alias,
                    int(fence.generation),
                    fence.holder_id,
                )
        return payload

    async def _call(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._assert_usable()
        fenced = "lease_generation" in payload
        if path in self.MUTATING_PATHS and not fenced:
            raise BrowserAdapterError("OWNER_BROWSER_LEASE_FENCE_REQUIRED", path)
        fence = current_harness_lease_fence()
        if fenced and fence is not None and fence.guard is not None:
            await fence.guard()
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout_seconds,
                transport=self.transport,
            ) as client:
                response = await client.post(path, json=payload)
        except httpx.HTTPError as exc:
            raise BrowserAdapterError("OWNER_BROWSER_UNAVAILABLE", str(exc)) from exc
        if response.status_code >= 400:
            try:
                err = response.json()
                code = str(err.get("error") or response.status_code)
            except ValueError:
                code = str(response.status_code)
            raise BrowserAdapterError(f"OWNER_BROWSER_REQUEST_FAILED:{code}", code)
        data = dict(response.json())
        if data.get("contains_secrets") is not False:
            raise BrowserAdapterError("OWNER_BROWSER_SECRET_BOUNDARY_VIOLATION")
        self.policy.assert_no_secrets(data, context="owner_persistent_browser")
        assessment = self.policy.assess_injection(data)
        data["injection_assessment"] = assessment.value
        if assessment is InjectionAssessment.CONFIRMED_INJECTION:
            data["injection_contained"] = True
        return data

    async def probe_health(self) -> dict[str, Any]:
        self._assert_usable()
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=min(self.timeout_seconds, 5.0),
                transport=self.transport,
            ) as client:
                response = await client.get("/health")
        except httpx.HTTPError as exc:
            raise BrowserAdapterError("OWNER_BROWSER_UNAVAILABLE", str(exc)) from exc
        if response.status_code >= 400:
            raise BrowserAdapterError("OWNER_BROWSER_HEALTH_FAILED", str(response.status_code))
        data = dict(response.json())
        if data.get("ok") is not True:
            raise BrowserAdapterError("OWNER_BROWSER_UNHEALTHY", str(data.get("error") or ""))
        return data

    async def tabs(self, profile_alias: str = "owner_persistent") -> dict[str, Any]:
        return await self._call("/tabs", {"profile_alias": profile_alias})

    async def navigate(self, task: BrowserTask, url: str) -> dict[str, Any]:
        return await self._call("/navigate", self._envelope(task, url=url))

    async def page_info(self, task: BrowserTask) -> dict[str, Any]:
        return await self._call("/page_info", self._envelope(task))

    async def click(self, task: BrowserTask, locator: str) -> dict[str, Any]:
        return await self._call("/click", self._envelope(task, locator=locator))

    async def fill_public(self, task: BrowserTask, locator: str, value: str) -> dict[str, Any]:
        return await self._call("/fill_public", self._envelope(task, locator=locator, value=value))

    async def press(self, task: BrowserTask, key: str) -> dict[str, Any]:
        return await self._call("/press", self._envelope(task, key=key))

    async def scroll(self, task: BrowserTask, delta_y: int = 500) -> dict[str, Any]:
        return await self._call("/scroll", self._envelope(task, delta_y=delta_y))

    async def wait(self, task: BrowserTask, selector: str = "", timeout_ms: int = 3000) -> dict[str, Any]:
        return await self._call("/wait", self._envelope(task, selector=selector, timeout_ms=timeout_ms))

    async def screenshot(self, task: BrowserTask, full_page: bool = False) -> dict[str, Any]:
        return await self._call("/screenshot", self._envelope(task, full_page=full_page))

    async def handover_status(self, task: BrowserTask) -> dict[str, Any]:
        return await self._call("/handover_status", self._envelope(task))

    async def close_task_tab(self, task: BrowserTask) -> dict[str, Any]:
        return await self._call("/close_task_tab", self._envelope(task))

    async def status(self) -> ExternalRuntimeStatus:
        if not self.enabled:
            return ExternalRuntimeStatus(
                capability=self.CAPABILITY,
                state=RuntimeState.POLICY_DISABLED,
                configured=self.configured,
                egress_enabled=False,
                credential_locus="owner_interactive_session",
                detail="owner persistent browser disabled",
            )
        try:
            health = await self.probe_health()
            return ExternalRuntimeStatus(
                capability=self.CAPABILITY,
                state=RuntimeState.READY,
                configured=True,
                egress_enabled=True,
                credential_locus="owner_interactive_session",
                runtime_version=str(health.get("runtime_version") or "1.63.0"),
                expected_version="1.63.0",
                live_probe_kind="OWNER_BROWSER_HEALTH",
                live_probe_success=True,
                detail=f"display {health.get('display', ':99')} connected",
            )
        except BrowserAdapterError as exc:
            return ExternalRuntimeStatus(
                capability=self.CAPABILITY,
                state=RuntimeState.DEGRADED,
                configured=self.configured,
                egress_enabled=True,
                credential_locus="owner_interactive_session",
                live_probe_kind="OWNER_BROWSER_HEALTH",
                live_probe_success=False,
                live_probe_error_code=exc.code,
                degraded_code=exc.code,
                detail=str(exc),
            )


__all__ = ["HttpOwnerPersistentBrowserAdapter"]
