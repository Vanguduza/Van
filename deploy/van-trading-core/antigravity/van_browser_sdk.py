"""Zero-dependency Python 3.12 SDK client for VAN Browser Fabric (/v1/browser/*)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _extract_scoped_token(raw_scoped: str, scope: str = "browser") -> str:
    for entry in (raw_scoped or "").replace("\n", ";").split(";"):
        entry = entry.strip()
        if not entry or ":" not in entry:
            continue
        scopes_part, _, token = entry.partition(":")
        scopes = {s.strip() for s in scopes_part.split(",") if s.strip()}
        if scope in scopes and token.strip():
            return token.strip()
    return ""


class VanBrowserSdkError(RuntimeError):
    def __init__(self, status: int, code: str, detail: str = "") -> None:
        super().__init__(f"HTTP {status} {code}: {detail}" if detail else f"HTTP {status} {code}")
        self.status = status
        self.code = code
        self.detail = detail


class VanBrowserFabricClient:
    """Native client connecting directly to VAN Gateway's Browser Fabric API."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        gateway_env_path: str | Path | None = None,
        ingress_token: str | None = None,
        browser_token: str | None = None,
        runtime_token: str | None = None,
        timeout_seconds: float = 90.0,
    ) -> None:
        env_path = Path(
            gateway_env_path
            or os.environ.get("VAN_GATEWAY_ENV")
            or (Path.home() / ".config" / "van" / "gateway.env")
        )
        env_data = _parse_env_file(env_path)
        self.base_url = (
            base_url
            or os.environ.get("VAN_GATEWAY_URL")
            or f"http://127.0.0.1:{env_data.get('VAN_LOOPBACK_PORT', '8787')}"
        ).rstrip("/")
        self._ingress_token = (
            ingress_token
            or os.environ.get("VAN_INGRESS_TOKEN")
            or env_data.get("VAN_INGRESS_TOKEN", "")
        )
        scoped_raw = (
            os.environ.get("VAN_INTERNAL_CONTROL_SCOPED_TOKENS")
            or env_data.get("VAN_INTERNAL_CONTROL_SCOPED_TOKENS", "")
        )
        legacy = (
            os.environ.get("VAN_INTERNAL_CONTROL_TOKEN")
            or env_data.get("VAN_INTERNAL_CONTROL_TOKEN", "")
        )
        self._browser_token = (
            browser_token
            or _extract_scoped_token(scoped_raw, "browser")
            or legacy
        )
        self._runtime_token = (
            runtime_token
            or _extract_scoped_token(scoped_raw, "runtime")
            or self._browser_token
        )
        self.timeout_seconds = timeout_seconds

    def _headers(self, *, scope: str = "browser") -> dict[str, str]:
        token = self._runtime_token if scope == "runtime" else self._browser_token
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._ingress_token:
            headers["X-Van-Ingress-Token"] = self._ingress_token
        if token:
            headers["X-Van-Internal-Token"] = token
        return headers

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        scope: str = "browser",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = self.base_url + path
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, method=method.upper(), headers=self._headers(scope=scope)
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout_seconds) as resp:
                raw = resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw_err = exc.read(64 * 1024).decode("utf-8", errors="replace")
            try:
                err_obj = json.loads(raw_err)
                detail = str(err_obj.get("detail") or err_obj.get("error") or raw_err)
            except Exception:
                detail = raw_err[:300]
            raise VanBrowserSdkError(exc.code, "GATEWAY_HTTP_ERROR", detail) from exc
        except urllib.error.URLError as exc:
            raise VanBrowserSdkError(503, "GATEWAY_UNAVAILABLE", str(exc.reason)) from exc

    # -------------------- Capability Discovery & Health --------------------

    def discover_capabilities(
        self,
        *,
        refresh: bool = True,
        requires_auth: bool | None = None,
        mutating: bool | None = None,
        target_domain: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/browser/capabilities/discover",
            {
                "refresh": refresh,
                "requires_auth": requires_auth,
                "mutating": mutating,
                "target_domain": target_domain,
            },
        )

    def list_capabilities(self, *, refresh: bool = False) -> dict[str, Any]:
        return self._request("GET", f"/v1/browser/capabilities?refresh={'true' if refresh else 'false'}")

    def register_capability(
        self, manifest: dict[str, Any], *, source: str = "custom", enabled: bool = True
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/browser/capabilities/register",
            {"manifest": manifest, "source": source, "enabled": enabled},
        )

    def health(self) -> dict[str, Any]:
        cap_health = self._request("GET", "/v1/browser/capabilities/health")
        try:
            fabric_health = self._request("GET", "/v1/browser/health", scope="runtime")
        except VanBrowserSdkError as exc:
            fabric_health = {"error": exc.detail}
        return {"capabilities_health": cap_health, "fabric_health": fabric_health}

    # -------------------- Mode 3: Individual Capability Invocation --------------------

    def invoke_capability(
        self,
        capability_id: str,
        *,
        operation: str,
        inputs: dict[str, Any],
        workflow_id: str | None = None,
    ) -> dict[str, Any]:
        cid = urllib.parse.quote(capability_id, safe="")
        return self._request(
            "POST",
            f"/v1/browser/capabilities/{cid}/invoke",
            {"operation": operation, "inputs": inputs, "workflow_id": workflow_id},
        )

    # -------------------- Mode 1 & 2: Orchestration --------------------

    def interpret(
        self,
        objective: str,
        *,
        urls: list[str] | None = None,
        hints: dict[str, Any] | None = None,
        extraction_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/browser/orchestration/interpret",
            {
                "objective": objective,
                "urls": urls or [],
                "hints": hints or {},
                "extraction_schema": extraction_schema or {},
            },
        )

    def orchestrate(
        self,
        objective: str,
        *,
        urls: list[str] | None = None,
        hints: dict[str, Any] | None = None,
        extraction_schema: dict[str, Any] | None = None,
        explicit_capability: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/browser/orchestration/workflows",
            {
                "objective": objective,
                "urls": urls or [],
                "hints": hints or {},
                "extraction_schema": extraction_schema or {},
                "explicit_capability": explicit_capability,
                "execute": True,
            },
        )

    def plan_workflow(
        self,
        objective: str,
        *,
        urls: list[str] | None = None,
        hints: dict[str, Any] | None = None,
        extraction_schema: dict[str, Any] | None = None,
        explicit_capability: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        execute: bool = False,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/browser/orchestration/workflows",
            {
                "objective": objective,
                "urls": urls or [],
                "hints": hints or {},
                "extraction_schema": extraction_schema or {},
                "explicit_capability": explicit_capability,
                "steps": steps,
                "execute": execute,
            },
        )

    def list_workflows(self, *, limit: int = 50) -> dict[str, Any]:
        return self._request("GET", f"/v1/browser/orchestration/workflows?limit={int(limit)}")

    def inspect_workflow(self, workflow_id: str) -> dict[str, Any]:
        wid = urllib.parse.quote(workflow_id, safe="")
        return self._request("GET", f"/v1/browser/orchestration/workflows/{wid}")

    def modify_workflow(
        self,
        workflow_id: str,
        *,
        steps: list[dict[str, Any]] | None = None,
        add_steps: list[dict[str, Any]] | None = None,
        reason: str = "agent_directed_modification",
    ) -> dict[str, Any]:
        wid = urllib.parse.quote(workflow_id, safe="")
        return self._request(
            "PATCH",
            f"/v1/browser/orchestration/workflows/{wid}",
            {"steps": steps, "add_steps": add_steps, "reason": reason},
        )

    def execute_workflow(self, workflow_id: str) -> dict[str, Any]:
        wid = urllib.parse.quote(workflow_id, safe="")
        return self._request("POST", f"/v1/browser/orchestration/workflows/{wid}/execute", {})

    def resume_workflow(
        self, workflow_id: str, *, force_continue_readonly: bool = False
    ) -> dict[str, Any]:
        wid = urllib.parse.quote(workflow_id, safe="")
        return self._request(
            "POST",
            f"/v1/browser/orchestration/workflows/{wid}/resume",
            {"force_continue_readonly": force_continue_readonly},
        )

    def cancel_workflow(self, workflow_id: str, *, reason: str = "caller_cancelled") -> dict[str, Any]:
        wid = urllib.parse.quote(workflow_id, safe="")
        return self._request(
            "POST",
            f"/v1/browser/orchestration/workflows/{wid}/cancel",
            {"reason": reason},
        )

    def handover_status(self, workflow_id: str) -> dict[str, Any]:
        wid = urllib.parse.quote(workflow_id, safe="")
        return self._request("GET", f"/v1/browser/orchestration/workflows/{wid}/handover")

    def get_evidence(self, workflow_id: str) -> dict[str, Any]:
        wid = urllib.parse.quote(workflow_id, safe="")
        return self._request("GET", f"/v1/browser/orchestration/workflows/{wid}/evidence")

    def get_record(self, workflow_id: str) -> dict[str, Any]:
        wid = urllib.parse.quote(workflow_id, safe="")
        return self._request("GET", f"/v1/browser/orchestration/workflows/{wid}/record")

    def list_templates(self) -> dict[str, Any]:
        return self._request("GET", "/v1/browser/orchestration/templates")


__all__ = ["VanBrowserFabricClient", "VanBrowserSdkError"]
