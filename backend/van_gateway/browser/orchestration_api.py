"""Unified versioned Browser Fabric orchestration & capability HTTP API (Section 17)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from van_gateway.auth.control_scopes import ControlScope, require_scoped_internal
from van_gateway.browser.capability_registry import BrowserCapabilityManifest
from van_gateway.browser.policy import BrowserPolicyError
from van_gateway.browser.workflow_engine import BrowserOrchestrationEngine
from van_gateway.config import Settings


class RegisterCapabilityBody(BaseModel):
    manifest: BrowserCapabilityManifest
    source: str = "custom"
    enabled: bool = True


class DiscoverCapabilitiesBody(BaseModel):
    refresh: bool = True
    requires_auth: bool | None = None
    mutating: bool | None = None
    target_domain: str | None = None


class InvokeCapabilityBody(BaseModel):
    operation: str = Field(min_length=1, max_length=128)
    inputs: dict[str, Any] = Field(default_factory=dict)
    workflow_id: str | None = None


class InterpretTaskBody(BaseModel):
    objective: str = Field(min_length=1, max_length=4000)
    urls: list[str] = Field(default_factory=list)
    hints: dict[str, Any] = Field(default_factory=dict)
    extraction_schema: dict[str, Any] = Field(default_factory=dict)


class CreateWorkflowBody(InterpretTaskBody):
    explicit_capability: str | None = None
    steps: list[dict[str, Any]] | None = None
    execute: bool = False


class ModifyWorkflowBody(BaseModel):
    steps: list[dict[str, Any]] | None = None
    add_steps: list[dict[str, Any]] | None = None
    reason: str = "agent_directed_modification"


class ResumeWorkflowBody(BaseModel):
    force_continue_readonly: bool = False


class CancelWorkflowBody(BaseModel):
    reason: str = "caller_cancelled"


def build_orchestration_router(
    engine: BrowserOrchestrationEngine,
    settings: Settings,
) -> APIRouter:
    router = APIRouter(prefix="/v1/browser", tags=["browser-orchestration"])

    def _auth(token: str | None) -> None:
        require_scoped_internal(settings, token, ControlScope.BROWSER)

    def _enabled() -> None:
        if not settings.browser_enabled:
            raise HTTPException(status_code=503, detail="BROWSER_FABRIC_DISABLED")

    # ------------------------------------------------- Capability Discovery & Registry

    @router.get("/capabilities")
    async def list_capabilities(
        refresh: bool = True,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        caps = await engine.registry.discover(refresh=refresh)
        return {
            "api_version": "1.0",
            "count": len(caps),
            "capabilities": [c.model_dump(mode="json") for c in caps],
        }

    @router.post("/capabilities/discover")
    async def discover_capabilities(
        body: DiscoverCapabilitiesBody,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        caps = await engine.registry.discover(
            refresh=body.refresh,
            requires_auth=body.requires_auth,
            mutating=body.mutating,
            target_domain=body.target_domain,
        )
        return {
            "api_version": "1.0",
            "count": len(caps),
            "capabilities": [c.model_dump(mode="json") for c in caps],
        }

    @router.get("/capabilities/health")
    async def capabilities_health(x_van_internal_token: str | None = Header(default=None)):
        _auth(x_van_internal_token)
        return {"api_version": "1.0", **(await engine.registry.health_summary())}

    @router.post("/capabilities/register")
    async def register_capability(
        body: RegisterCapabilityBody,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        stored = await engine.registry.register_capability(
            body.manifest, source=body.source, enabled=body.enabled
        )
        return {"api_version": "1.0", "capability": stored.model_dump(mode="json")}

    @router.post("/capabilities/{capability_id}/invoke")
    async def invoke_capability(
        capability_id: str,
        body: InvokeCapabilityBody,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        _enabled()
        try:
            result = await engine.invoke_capability(
                capability_id,
                operation=body.operation,
                inputs=body.inputs,
                workflow_id=body.workflow_id,
            )
            return {"api_version": "1.0", "capability_id": capability_id, "result": result}
        except BrowserPolicyError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # ------------------------------------------------- Orchestration & Workflows

    @router.post("/orchestration/interpret")
    async def interpret_objective(
        body: InterpretTaskBody,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        try:
            interpreted = engine.interpret(
                body.objective,
                urls=body.urls,
                hints=body.hints,
                extraction_schema=body.extraction_schema,
            )
            caps = await engine.registry.discover(
                refresh=True,
                requires_auth=interpreted.authentication_required,
                mutating=interpreted.mutating,
                target_domain=interpreted.target_domains[0] if interpreted.target_domains else None,
                action_class=interpreted.action_class,
            )
            selection = engine.selector.select(interpreted, caps)
            return {
                "api_version": "1.0",
                "interpreted": interpreted.model_dump(mode="json"),
                "selection": selection.model_dump(mode="json"),
            }
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/orchestration/workflows")
    async def create_or_orchestrate_workflow(
        body: CreateWorkflowBody,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        _enabled()
        try:
            if body.execute and not body.steps:
                wf = await engine.orchestrate(
                    body.objective,
                    urls=body.urls,
                    hints=body.hints,
                    extraction_schema=body.extraction_schema,
                    explicit_capability=body.explicit_capability,
                )
            else:
                wf = await engine.plan_workflow(
                    body.objective,
                    urls=body.urls,
                    hints=body.hints,
                    extraction_schema=body.extraction_schema,
                    explicit_capability=body.explicit_capability,
                    explicit_steps=body.steps,
                )
                if body.execute:
                    wf = await engine.execute_workflow(wf.workflow_id)
            return {"api_version": "1.0", "workflow": wf.model_dump(mode="json")}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/orchestration/workflows")
    async def list_workflows(
        limit: int = 50,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        return {"api_version": "1.0", "workflows": await engine.list_workflows(limit=limit)}

    @router.get("/orchestration/workflows/{workflow_id}")
    async def get_workflow(
        workflow_id: str,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        wf = await engine.get_workflow(workflow_id)
        if wf is None:
            raise HTTPException(status_code=404, detail="UNKNOWN_BROWSER_WORKFLOW")
        return {"api_version": "1.0", "workflow": wf.model_dump(mode="json")}

    @router.patch("/orchestration/workflows/{workflow_id}")
    async def modify_workflow(
        workflow_id: str,
        body: ModifyWorkflowBody,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        _enabled()
        try:
            wf = await engine.modify_workflow(
                workflow_id,
                steps=body.steps,
                add_steps=body.add_steps,
                reason=body.reason,
            )
            return {"api_version": "1.0", "workflow": wf.model_dump(mode="json")}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/orchestration/workflows/{workflow_id}/execute")
    async def execute_workflow(
        workflow_id: str,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        _enabled()
        try:
            wf = await engine.execute_workflow(workflow_id)
            return {"api_version": "1.0", "workflow": wf.model_dump(mode="json")}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/orchestration/workflows/{workflow_id}/resume")
    async def resume_workflow(
        workflow_id: str,
        body: ResumeWorkflowBody | None = None,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        _enabled()
        try:
            wf = await engine.execute_workflow(
                workflow_id,
                resume=True,
                force_continue_readonly=bool(body and body.force_continue_readonly),
            )
            return {"api_version": "1.0", "workflow": wf.model_dump(mode="json")}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/orchestration/workflows/{workflow_id}/cancel")
    async def cancel_workflow(
        workflow_id: str,
        body: CancelWorkflowBody | None = None,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        try:
            wf = await engine.cancel_workflow(
                workflow_id, reason=(body.reason if body else "caller_cancelled")
            )
            return {"api_version": "1.0", "workflow": wf.model_dump(mode="json")}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/orchestration/workflows/{workflow_id}/handover")
    async def get_handover_status(
        workflow_id: str,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        wf = await engine.get_workflow(workflow_id)
        if wf is None:
            raise HTTPException(status_code=404, detail="UNKNOWN_BROWSER_WORKFLOW")
        return {
            "api_version": "1.0",
            "workflow_id": workflow_id,
            "status": wf.status.value,
            "checkpoint": wf.checkpoint,
        }

    @router.get("/orchestration/workflows/{workflow_id}/record")
    async def get_execution_record(
        workflow_id: str,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        wf = await engine.get_workflow(workflow_id)
        if wf is None:
            raise HTTPException(status_code=404, detail="UNKNOWN_BROWSER_WORKFLOW")
        return {
            "api_version": "1.0",
            "workflow_id": workflow_id,
            "execution_record": wf.execution_record.model_dump(mode="json") if wf.execution_record else None,
        }

    @router.get("/orchestration/workflows/{workflow_id}/evidence")
    async def get_workflow_evidence(
        workflow_id: str,
        x_van_internal_token: str | None = Header(default=None),
    ):
        _auth(x_van_internal_token)
        wf = await engine.get_workflow(workflow_id)
        if wf is None:
            raise HTTPException(status_code=404, detail="UNKNOWN_BROWSER_WORKFLOW")
        receipts = await engine.store.fetchall(
            "SELECT receipt_id, step_id, capability_id, operation, mutating, status, "
            "failure_class, evidence_ref, latency_ms, created_at_ms "
            "FROM browser_workflow_receipts WHERE workflow_id = ? ORDER BY created_at_ms",
            (workflow_id,),
        )
        return {
            "api_version": "1.0",
            "workflow_id": workflow_id,
            "status": wf.status.value,
            "verification": wf.verification,
            "receipts": [dict(r) for r in receipts],
            "execution_record": wf.execution_record.model_dump(mode="json") if wf.execution_record else None,
        }

    @router.get("/orchestration/templates")
    async def list_templates(x_van_internal_token: str | None = Header(default=None)):
        _auth(x_van_internal_token)
        return {"api_version": "1.0", "patterns": await engine.intelligence.list_patterns()}

    return router


__all__ = ["build_orchestration_router"]
