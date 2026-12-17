"""Unified Browser Fabric planner, execution engine, failure recovery & workflow intelligence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from enum import Enum
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

from van_gateway.automation.canonical import digest
from van_gateway.browser.acquisition import AcquisitionEvidenceLedger, AcquisitionFrontier
from van_gateway.browser.adapters import (
    BrowserAdapterError,
    broker_lease_fence,
    harness_lease_fence,
)
from van_gateway.browser.capability_registry import (
    BrowserCapabilityManifest,
    CapabilityOperationalState,
    DynamicCapabilityRegistry,
)
from van_gateway.browser.httpx_adapter import HttpxAdapterError, ScopedHttpxAdapter, validate_public_url
from van_gateway.browser.interpreter import (
    BrowserTaskClass,
    BrowserTaskInterpreter,
    InterpretedBrowserTask,
    SessionContextType,
)
from van_gateway.browser.models import AutonomyTier, BrowserStrategy, BrowserTask, InjectionAssessment
from van_gateway.browser.policy import BrowserPolicyEngine, BrowserPolicyError
from van_gateway.browser.selector import BrowserCapabilitySelector, ToolSelectionPlan
from van_gateway.browser.service import BrowserSessionBroker
from van_gateway.browser.task_scope import TaskScopeError, scope_for_new_task, url_scope_violation
from van_gateway.models import ActionClass
from van_gateway.storage.db import Store


class WorkflowStatus(str, Enum):
    PLANNED = "PLANNED"
    RUNNING = "RUNNING"
    WAITING_FOR_HUMAN = "WAITING_FOR_HUMAN"
    COMPLETED = "COMPLETED"
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    BLOCKED_POLICY = "BLOCKED_POLICY"
    CANCELLED = "CANCELLED"


class StepStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    SKIPPED = "SKIPPED"


class FailureClassification(str, Enum):
    TOOL_UNAVAILABLE = "TOOL_UNAVAILABLE"
    TOOL_MISCONFIGURED = "TOOL_MISCONFIGURED"
    DEPENDENCY_FAILURE = "DEPENDENCY_FAILURE"
    NETWORK_FAILURE = "NETWORK_FAILURE"
    BROWSER_PROCESS_FAILURE = "BROWSER_PROCESS_FAILURE"
    BROWSER_CONTEXT_FAILURE = "BROWSER_CONTEXT_FAILURE"
    SESSION_EXPIRATION = "SESSION_EXPIRATION"
    AUTHENTICATION_REQUIREMENT = "AUTHENTICATION_REQUIREMENT"
    CAPTCHA_OR_HUMAN_VERIFICATION = "CAPTCHA_OR_HUMAN_VERIFICATION"
    WEBSITE_STRUCTURE_CHANGE = "WEBSITE_STRUCTURE_CHANGE"
    UNSUPPORTED_OPERATION = "UNSUPPORTED_OPERATION"
    RESOURCE_EXHAUSTION = "RESOURCE_EXHAUSTION"
    INVALID_EXECUTION_METHOD = "INVALID_EXECUTION_METHOD"
    UNCERTAIN_ACTION_OUTCOME = "UNCERTAIN_ACTION_OUTCOME"
    POLICY_OR_AUTHORISATION_RESTRICTION = "POLICY_OR_AUTHORISATION_RESTRICTION"


class WorkflowStep(BaseModel):
    step_id: str
    name: str
    capability_id: str
    operation: str
    inputs: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    condition: str = "always"  # always | if_dynamic_needed | if_auth_or_persistent
    execution_group: int = 0
    mutating: bool = False
    idempotency_key: str = ""
    fallback_capabilities: list[str] = Field(default_factory=list)
    timeout_seconds: int = Field(default=35, ge=2, le=600)
    status: StepStatus = StepStatus.PENDING
    output: dict[str, Any] = Field(default_factory=dict)
    evidence_ref: str | None = None
    error_code: str | None = None
    failure_class: FailureClassification | None = None
    latency_ms: int = 0
    attempts: int = 0


class BrowserExecutionRecord(BaseModel):
    """Complete structured execution record (Section 19)."""

    workflow_id: str
    original_objective: str
    interpreted_requirements: dict[str, Any]
    selected_capabilities: list[str]
    selection_reasons: list[str]
    generated_workflow: list[dict[str, Any]]
    workflow_modifications: list[dict[str, Any]] = Field(default_factory=list)
    actual_execution_outcomes: list[dict[str, Any]] = Field(default_factory=list)
    runtime_versions: dict[str, str] = Field(default_factory=dict)
    observations: dict[str, Any] = Field(default_factory=dict)
    verification_results: dict[str, Any] = Field(default_factory=dict)
    failure_classifications: list[str] = Field(default_factory=list)
    recovery_actions: list[dict[str, Any]] = Field(default_factory=list)
    resource_consumption: dict[str, Any] = Field(default_factory=dict)
    final_completion_status: str
    outstanding_dependencies: list[str] = Field(default_factory=list)


class BrowserWorkflow(BaseModel):
    workflow_id: str
    version: str = "1.0"
    objective: str
    interpreted: InterpretedBrowserTask
    authorised_scope: dict[str, Any]
    selected_capabilities: list[str]
    selection_reasons: list[str]
    selection_plan: ToolSelectionPlan
    steps: list[WorkflowStep]
    dependencies: dict[str, list[str]] = Field(default_factory=dict)
    input_contracts: dict[str, Any] = Field(default_factory=dict)
    output_contracts: dict[str, Any] = Field(default_factory=dict)
    session_requirements: dict[str, Any] = Field(default_factory=dict)
    execution_conditions: dict[str, Any] = Field(default_factory=dict)
    verification_criteria: dict[str, Any] = Field(default_factory=dict)
    recovery_alternatives: dict[str, list[str]] = Field(default_factory=dict)
    resource_limits: dict[str, Any] = Field(default_factory=dict)
    completion_conditions: list[str] = Field(default_factory=list)
    status: WorkflowStatus = WorkflowStatus.PLANNED
    modifications: list[dict[str, Any]] = Field(default_factory=list)
    checkpoint: dict[str, Any] = Field(default_factory=dict)
    verification: dict[str, Any] = Field(default_factory=dict)
    execution_record: BrowserExecutionRecord | None = None
    error_code: str | None = None
    created_at_ms: int
    updated_at_ms: int
    completed_at_ms: int | None = None


def classify_failure(error_code: str | None, detail: str = "") -> FailureClassification:
    """Map runtime/adapter error codes to the 15-value structured failure taxonomy."""
    raw = f"{error_code or ''} {detail}".upper()
    if any(k in raw for k in ("CAPTCHA", "HUMAN_VERIFICATION", "DNTCAPTCHA", "TURNSTILE")):
        return FailureClassification.CAPTCHA_OR_HUMAN_VERIFICATION
    if any(k in raw for k in ("FORBIDDEN", "POLICY", "NOT_ADMITTED", "PROHIBITED", "UNAUTHORIZED", "SCOPE", "PAYMENT", "NON_PUBLIC", "SSRF", "SECRET_BOUNDARY")):
        return FailureClassification.POLICY_OR_AUTHORISATION_RESTRICTION
    if any(k in raw for k in ("AUTH_REQUIRED", "AUTHENTICATION", "LOGIN_REQUIRED", "HTTP 401", "HTTP 403")):
        return FailureClassification.AUTHENTICATION_REQUIREMENT
    if any(k in raw for k in ("SESSION_EXPIRED", "LEASE_EXPIRED", "LEASE_GENERATION_STALE")):
        return FailureClassification.SESSION_EXPIRATION
    if any(k in raw for k in ("UNCONFIGURED", "MODEL_KEY", "FENCE_KEY", "MISCONFIG")):
        return FailureClassification.TOOL_MISCONFIGURED
    if any(k in raw for k in ("UNCERTAIN", "IN_FLIGHT")):
        return FailureClassification.UNCERTAIN_ACTION_OUTCOME
    if any(k in raw for k in ("DNS", "NETWORK", "TIMEOUT", "RESET", "TIMED_OUT", "ERR_")):
        return FailureClassification.NETWORK_FAILURE
    if any(k in raw for k in ("UNAVAILABLE", "CONNECTION_REFUSED", "REFUSED", "UNREACHABLE")):
        return FailureClassification.TOOL_UNAVAILABLE
    if any(k in raw for k in ("CHROMIUM", "BROWSER_PROCESS", "CRASH")):
        return FailureClassification.BROWSER_PROCESS_FAILURE
    if any(k in raw for k in ("CONTEXT", "TAB_NOT_FOUND")):
        return FailureClassification.BROWSER_CONTEXT_FAILURE
    if any(k in raw for k in ("SELECTOR", "LOCATOR", "ELEMENT_NOT_FOUND", "STRUCTURE")):
        return FailureClassification.WEBSITE_STRUCTURE_CHANGE
    if any(k in raw for k in ("BUSY", "MEMORY", "EXHAUST", "429", "RATE_LIMIT")):
        return FailureClassification.RESOURCE_EXHAUSTION
    if any(k in raw for k in ("UNSUPPORTED", "NOT_ALLOWED", "OPERATION")):
        return FailureClassification.UNSUPPORTED_OPERATION
    if any(k in raw for k in ("INVALID", "SCHEMA", "MISMATCH")):
        return FailureClassification.INVALID_EXECUTION_METHOD
    return FailureClassification.DEPENDENCY_FAILURE


class WorkflowIntelligenceStore:
    """Retains sanitized reusable workflow patterns without turning into brittle site scripts."""

    def __init__(self, store: Store, policy: BrowserPolicyEngine | None = None) -> None:
        self.store = store
        self.policy = policy or BrowserPolicyEngine()

    async def lookup(self, task_class: BrowserTaskClass, domain: str | None) -> dict[str, Any] | None:
        if not domain:
            return None
        row = await self.store.fetchone(
            """
            SELECT * FROM browser_workflow_patterns
            WHERE task_class = ? AND domain_pattern = ?
            ORDER BY success_count DESC, updated_at_ms DESC LIMIT 1
            """,
            (task_class.value, domain.lower()),
        )
        if row is None:
            return None
        return {
            "pattern_id": str(row["pattern_id"]),
            "task_class": str(row["task_class"]),
            "domain_pattern": str(row["domain_pattern"]),
            "capabilities": json.loads(str(row["capabilities_json"])),
            "template": json.loads(str(row["template_json"])),
            "recovery_rules": json.loads(str(row["recovery_rules_json"] or "{}")),
            "success_count": int(row["success_count"]),
            "failure_count": int(row["failure_count"]),
            "avg_latency_ms": int(row["avg_latency_ms"]),
            "last_verified_at_ms": int(row["last_verified_at_ms"]),
            "site_fingerprint": row["site_fingerprint"],
        }

    async def record_outcome(
        self,
        *,
        workflow: BrowserWorkflow,
        success: bool,
        avg_latency_ms: int,
        site_fingerprint: str | None = None,
    ) -> None:
        domain = workflow.interpreted.target_domains[0] if workflow.interpreted.target_domains else "generic"
        pattern_key = f"{workflow.interpreted.task_class.value}:{domain}"
        sanitized_steps = [
            {"name": s.name, "capability_id": s.capability_id, "operation": s.operation}
            for s in workflow.steps
        ]
        # Ensure zero credentials or PII leak into pattern memory
        self.policy.assert_no_secrets(
            {"domain": domain, "steps": sanitized_steps}, context="workflow_pattern"
        )
        now = int(time.time() * 1000)
        existing = await self.store.fetchone(
            "SELECT pattern_id, success_count, failure_count, avg_latency_ms FROM browser_workflow_patterns "
            "WHERE pattern_key = ?",
            (pattern_key,),
        )
        if existing is None:
            await self.store.execute(
                """
                INSERT INTO browser_workflow_patterns(
                  pattern_id, pattern_key, task_class, domain_pattern, template_json,
                  capabilities_json, extraction_schema_json, recovery_rules_json,
                  success_count, failure_count, avg_latency_ms, last_verified_at_ms,
                  site_fingerprint, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"bwpat_{uuid.uuid4().hex}",
                    pattern_key,
                    workflow.interpreted.task_class.value,
                    domain,
                    Store.dumps({"steps": sanitized_steps}),
                    Store.dumps(workflow.selected_capabilities),
                    Store.dumps(workflow.interpreted.structured_extraction_schema),
                    Store.dumps(workflow.recovery_alternatives),
                    1 if success else 0,
                    0 if success else 1,
                    avg_latency_ms,
                    now,
                    site_fingerprint,
                    now,
                    now,
                ),
            )
        else:
            sc = int(existing["success_count"]) + (1 if success else 0)
            fc = int(existing["failure_count"]) + (0 if success else 1)
            prev_lat = int(existing["avg_latency_ms"])
            new_lat = int((prev_lat + avg_latency_ms) / 2) if prev_lat else avg_latency_ms
            await self.store.execute(
                """
                UPDATE browser_workflow_patterns SET
                  template_json = ?, capabilities_json = ?, success_count = ?, failure_count = ?,
                  avg_latency_ms = ?, last_verified_at_ms = ?, site_fingerprint = ?, updated_at_ms = ?
                WHERE pattern_id = ?
                """,
                (
                    Store.dumps({"steps": sanitized_steps}),
                    Store.dumps(workflow.selected_capabilities),
                    sc,
                    fc,
                    new_lat,
                    now if success else int(time.time() * 1000),
                    site_fingerprint,
                    now,
                    str(existing["pattern_id"]),
                ),
            )

    async def list_patterns(self) -> list[dict[str, Any]]:
        rows = await self.store.fetchall(
            "SELECT * FROM browser_workflow_patterns ORDER BY success_count DESC, updated_at_ms DESC LIMIT 50"
        )
        return [
            {
                "pattern_id": str(r["pattern_id"]),
                "pattern_key": str(r["pattern_key"]),
                "task_class": str(r["task_class"]),
                "domain_pattern": str(r["domain_pattern"]),
                "capabilities": json.loads(str(r["capabilities_json"])),
                "template": json.loads(str(r["template_json"])),
                "success_count": int(r["success_count"]),
                "failure_count": int(r["failure_count"]),
                "avg_latency_ms": int(r["avg_latency_ms"]),
                "last_verified_at_ms": int(r["last_verified_at_ms"]),
                "site_fingerprint": r["site_fingerprint"],
            }
            for r in rows
        ]


class BrowserOrchestrationEngine:
    """End-to-end Browser Fabric orchestrator unifying all tools, sessions & evidence."""

    def __init__(
        self,
        store: Store,
        *,
        registry: DynamicCapabilityRegistry,
        broker: BrowserSessionBroker,
        policy: BrowserPolicyEngine | None = None,
        httpx_adapter: ScopedHttpxAdapter | None = None,
        acquisition_runtime: Any | None = None,
        harness_adapter: Any | None = None,
        stagehand_adapter: Any | None = None,
        owner_browser_adapter: Any | None = None,
        local_harness_url: str = "http://127.0.0.1:9141",
    ) -> None:
        self.store = store
        self.registry = registry
        self.broker = broker
        self.policy = policy or BrowserPolicyEngine()
        self.httpx = httpx_adapter or ScopedHttpxAdapter(policy=self.policy)
        self.acquisition_runtime = acquisition_runtime
        self.harness = harness_adapter
        self.stagehand = stagehand_adapter
        self.owner_browser = owner_browser_adapter
        self.local_harness_url = (local_harness_url or "").rstrip("/")
        self.interpreter = BrowserTaskInterpreter(self.policy)
        self.selector = BrowserCapabilitySelector()
        self.intelligence = WorkflowIntelligenceStore(store, self.policy)
        self.frontier = AcquisitionFrontier(store)
        self.acq_evidence = AcquisitionEvidenceLedger(store)
        self._concurrency_sem = asyncio.Semaphore(2)  # Host efficiency limit

    async def _telemetry_stats(self) -> dict[str, dict[str, float]]:
        rows = await self.store.fetchall(
            """
            SELECT capability_id,
                   SUM(CASE WHEN status IN ('COMPLETED','VERIFIED') THEN 1 ELSE 0 END) AS ok_cnt,
                   COUNT(*) AS total_cnt
            FROM browser_workflow_receipts
            GROUP BY capability_id
            """
        )
        out: dict[str, dict[str, float]] = {}
        for r in rows:
            tot = max(1, int(r["total_cnt"]))
            out[str(r["capability_id"])] = {"success_rate": int(r["ok_cnt"]) / tot}
        return out

    def interpret(
        self,
        objective: str,
        *,
        urls: list[str] | None = None,
        hints: dict[str, Any] | None = None,
        extraction_schema: dict[str, Any] | None = None,
    ) -> InterpretedBrowserTask:
        return self.interpreter.interpret(
            objective, urls=urls, hints=hints, extraction_schema=extraction_schema
        )

    async def plan_workflow(
        self,
        objective: str,
        *,
        urls: list[str] | None = None,
        hints: dict[str, Any] | None = None,
        extraction_schema: dict[str, Any] | None = None,
        explicit_capability: str | None = None,
        explicit_steps: list[dict[str, Any]] | None = None,
    ) -> BrowserWorkflow:
        interpreted = self.interpret(
            objective, urls=urls, hints=hints, extraction_schema=extraction_schema
        )
        primary_domain = interpreted.target_domains[0] if interpreted.target_domains else None
        caps = await self.registry.discover(
            refresh=True,
            requires_auth=interpreted.authentication_required,
            mutating=interpreted.mutating,
            target_domain=primary_domain,
            action_class=interpreted.action_class,
        )
        telemetry = await self._telemetry_stats()
        selection = self.selector.select(
            interpreted,
            caps,
            telemetry_stats=telemetry,
            explicit_capability=explicit_capability,
        )

        # Revalidate historical workflow intelligence if available (never blindly replay)
        prior = await self.intelligence.lookup(interpreted.task_class, primary_domain)
        if prior and prior.get("success_count", 0) > 0:
            cap_map = {c.capability_id: c for c in caps}
            revalidated = all(
                cid in cap_map and cap_map[cid].operational_state in {
                    CapabilityOperationalState.FUNCTIONALLY_QUALIFIED,
                    CapabilityOperationalState.HEALTHY,
                }
                for cid in prior.get("capabilities", [])
            )
            if revalidated:
                selection.selection_reasons.append(
                    f"Revalidated workflow intelligence pattern {prior['pattern_id']} ({prior['success_count']} prior verified runs)."
                )

        workflow_id = f"bwf_{uuid.uuid4().hex[:24]}"
        target_url = interpreted.target_urls[0] if interpreted.target_urls else ""
        steps: list[WorkflowStep] = []

        if explicit_steps:
            for idx, raw in enumerate(explicit_steps):
                step_id = str(raw.get("step_id") or f"step_{idx + 1}")
                cid = str(raw.get("capability_id") or selection.primary_capability)
                op = str(raw.get("operation") or "execute")
                inputs = dict(raw.get("inputs") or {})
                if target_url and "url" not in inputs:
                    inputs["url"] = target_url
                if primary_domain and "target_domain" not in inputs:
                    inputs["target_domain"] = primary_domain
                steps.append(
                    WorkflowStep(
                        step_id=step_id,
                        name=str(raw.get("name") or f"{cid}:{op}"),
                        capability_id=cid,
                        operation=op,
                        inputs=inputs,
                        depends_on=list(raw.get("depends_on") or ([] if idx == 0 else [steps[-1].step_id])),
                        condition=str(raw.get("condition") or "always"),
                        execution_group=int(raw.get("execution_group", idx)),
                        mutating=bool(raw.get("mutating", False)),
                        idempotency_key=f"{workflow_id}:{step_id}:{idx}",
                        fallback_capabilities=list(raw.get("fallback_capabilities") or selection.fallback_chain[:2]),
                    )
                )
        else:
            steps = self._generate_steps(workflow_id, interpreted, selection, target_url, primary_domain)

        selected_caps = list(dict.fromkeys(s.capability_id for s in steps))
        deps = {s.step_id: list(s.depends_on) for s in steps}
        recovery_alts = {s.step_id: list(s.fallback_capabilities) for s in steps}
        now = int(time.time() * 1000)

        status = WorkflowStatus.BLOCKED_POLICY if interpreted.blocked_reason else WorkflowStatus.PLANNED
        workflow = BrowserWorkflow(
            workflow_id=workflow_id,
            objective=objective,
            interpreted=interpreted,
            authorised_scope={
                "target_domains": interpreted.target_domains,
                "target_urls": interpreted.target_urls,
                "max_action_class": interpreted.action_class.value,
                "mutating": interpreted.mutating,
                "no_captcha_bypass": True,
                "no_payment": True,
            },
            selected_capabilities=selected_caps,
            selection_reasons=selection.selection_reasons,
            selection_plan=selection,
            steps=steps,
            dependencies=deps,
            input_contracts={s.step_id: {"inputs": sorted(s.inputs.keys()), "mutating": s.mutating} for s in steps},
            output_contracts={s.step_id: {"requires_non_secret": True, "requires_digest": True} for s in steps},
            session_requirements={
                "context_type": interpreted.session_context_type.value,
                "profile_alias": selection.profile_alias,
                "lease_required": selection.profile_alias in {"owner_persistent", "authenticated_owner"} or any(
                    s.capability_id in {"owner_persistent_browser", "browser_harness", "playwright_deterministic"}
                    for s in steps
                ),
            },
            execution_conditions={
                "bounded_concurrency": 2,
                "policy_enforced": True,
                "checkpoint_per_step": True,
            },
            verification_criteria=interpreted.verification_criteria,
            recovery_alternatives=recovery_alts,
            resource_limits={"max_parallel_steps": 2, "max_workflow_seconds": 180, "max_step_retries": 1},
            completion_conditions=[
                "All applicable workflow steps completed or properly handed over to human",
                "Independent verification passed with zero secret leaks",
            ],
            status=status,
            error_code=interpreted.blocked_reason,
            created_at_ms=now,
            updated_at_ms=now,
        )
        await self._save_workflow(workflow)
        return workflow

    def _generate_steps(
        self,
        workflow_id: str,
        interpreted: InterpretedBrowserTask,
        selection: ToolSelectionPlan,
        target_url: str,
        primary_domain: str | None,
    ) -> list[WorkflowStep]:
        steps: list[WorkflowStep] = []
        base_inputs = {"url": target_url, "target_domain": primary_domain or ""}
        tc = interpreted.task_class

        if tc is BrowserTaskClass.MULTI_STAGE_COMPOSITE:
            pub = selection.stage_capabilities.get("public_discovery", "scrapling_http")
            steps.append(WorkflowStep(
                step_id="step_public_discover",
                name="Lightweight public page acquisition",
                capability_id=pub,
                operation="http_fetch" if pub == "scrapling_http" else "http_get",
                inputs=dict(base_inputs),
                execution_group=0,
                idempotency_key=f"{workflow_id}:step_public_discover",
                fallback_capabilities=["httpx_http", "scrapling_http", "scrapling_dynamic"],
            ))
            parallel_deps = ["step_public_discover"]
            if "endpoint_discovery" in selection.stage_capabilities:
                rc = selection.stage_capabilities["endpoint_discovery"]
                steps.append(WorkflowStep(
                    step_id="step_endpoint_recon",
                    name="Scoped public endpoint discovery",
                    capability_id=rc,
                    operation="endpoint_discovery" if rc == "katana_recon" else "multi_page_crawl",
                    inputs={**base_inputs, "depth": 1, "duration_seconds": 10},
                    depends_on=parallel_deps,
                    execution_group=1,
                    idempotency_key=f"{workflow_id}:step_endpoint_recon",
                    fallback_capabilities=["crawlee_crawl", "httpx_http"],
                ))
            if "multi_page_crawl" in selection.stage_capabilities and "endpoint_discovery" not in selection.stage_capabilities:
                cc = selection.stage_capabilities["multi_page_crawl"]
                steps.append(WorkflowStep(
                    step_id="step_crawl",
                    name="Bounded multi-page research crawl",
                    capability_id=cc,
                    operation="multi_page_crawl",
                    inputs={**base_inputs, "max_pages": 10, "max_depth": 2},
                    depends_on=parallel_deps,
                    execution_group=1,
                    idempotency_key=f"{workflow_id}:step_crawl",
                    fallback_capabilities=["katana_recon", "scrapling_http"],
                ))
            # Dynamic JS rendering step (conditional or required)
            dyn_cap = selection.stage_capabilities.get("dynamic_render", "scrapling_dynamic")
            steps.append(WorkflowStep(
                step_id="step_dynamic_render",
                name="Dynamic JavaScript DOM rendering",
                capability_id=dyn_cap,
                operation="dynamic_render",
                inputs=dict(base_inputs),
                depends_on=["step_public_discover"],
                condition="always" if interpreted.js_rendering_required == "REQUIRED" else "if_dynamic_needed",
                execution_group=2,
                idempotency_key=f"{workflow_id}:step_dynamic_render",
                fallback_capabilities=["playwright_deterministic", "browser_harness"],
            ))
            if interpreted.authentication_required or interpreted.persistent_session_required:
                auth_cap = selection.stage_capabilities.get("authenticated_session", "owner_persistent_browser")
                steps.append(WorkflowStep(
                    step_id="step_owner_session_inspect",
                    name="Open & inspect in persistent owner browser (:99)",
                    capability_id=auth_cap,
                    operation="navigate",
                    inputs={**base_inputs, "profile_alias": "owner_persistent"},
                    depends_on=[steps[-1].step_id],
                    condition="always",
                    execution_group=3,
                    mutating=True,  # Navigating a browser tab modifies tab state under lease fence
                    idempotency_key=f"{workflow_id}:step_owner_session_inspect",
                    fallback_capabilities=["browser_harness"],
                ))
        elif tc is BrowserTaskClass.AUTHENTICATED_WORKFLOW:
            cap = selection.primary_capability
            steps.append(WorkflowStep(
                step_id="step_auth_navigate",
                name="Navigate & inspect authenticated browser session",
                capability_id=cap,
                operation="navigate",
                inputs={**base_inputs, "profile_alias": selection.profile_alias},
                execution_group=0,
                mutating=True,
                idempotency_key=f"{workflow_id}:step_auth_navigate",
                fallback_capabilities=selection.fallback_chain[:2],
            ))
        elif tc is BrowserTaskClass.ENDPOINT_DISCOVERY:
            steps.append(WorkflowStep(
                step_id="step_recon",
                name="Scoped public endpoint discovery",
                capability_id=selection.primary_capability,
                operation="endpoint_discovery",
                inputs={**base_inputs, "depth": 1, "duration_seconds": 10},
                execution_group=0,
                idempotency_key=f"{workflow_id}:step_recon",
                fallback_capabilities=["crawlee_crawl", "httpx_http"],
            ))
        elif tc is BrowserTaskClass.MULTI_PAGE_RESEARCH:
            steps.append(WorkflowStep(
                step_id="step_crawl",
                name="Bounded multi-page research crawl",
                capability_id=selection.primary_capability,
                operation="multi_page_crawl",
                inputs={**base_inputs, "max_pages": 10, "max_depth": 2},
                execution_group=0,
                idempotency_key=f"{workflow_id}:step_crawl",
                fallback_capabilities=["katana_recon", "scrapling_http"],
            ))
        elif tc is BrowserTaskClass.DYNAMIC_RENDERING:
            steps.append(WorkflowStep(
                step_id="step_dynamic_render",
                name="Dynamic JavaScript page rendering",
                capability_id=selection.primary_capability,
                operation="dynamic_render",
                inputs=dict(base_inputs),
                execution_group=0,
                idempotency_key=f"{workflow_id}:step_dynamic_render",
                fallback_capabilities=["playwright_deterministic", "browser_harness", "scrapling_http"],
            ))
        elif tc in {BrowserTaskClass.SEMANTIC_NAVIGATION, BrowserTaskClass.DETERMINISTIC_INTERACTION}:
            cap = selection.primary_capability
            steps.append(WorkflowStep(
                step_id="step_navigate_and_inspect",
                name="Navigate & inspect target interface",
                capability_id=cap,
                operation="semantic_observe" if cap == "stagehand_semantic" else "navigate",
                inputs={**base_inputs, "profile_alias": selection.profile_alias, "instruction": interpreted.requested_outcome},
                execution_group=0,
                mutating=(cap != "stagehand_semantic"),
                idempotency_key=f"{workflow_id}:step_navigate_and_inspect",
                fallback_capabilities=["browser_harness", "playwright_deterministic", "scrapling_dynamic"],
            ))
        else:
            cap = selection.primary_capability
            steps.append(WorkflowStep(
                step_id="step_public_acquire",
                name="Lightweight public HTTP acquisition",
                capability_id=cap,
                operation="http_fetch" if cap == "scrapling_http" else "http_get",
                inputs=dict(base_inputs),
                execution_group=0,
                idempotency_key=f"{workflow_id}:step_public_acquire",
                fallback_capabilities=["httpx_http", "scrapling_http", "scrapling_dynamic"],
            ))
            # Recover missing structured evidence using a scoped HTML parser.
            steps.append(WorkflowStep(
                step_id="step_structured_evidence",
                name="Recover missing requested structured evidence",
                capability_id="httpx_http",
                operation="http_get",
                inputs=dict(base_inputs),
                depends_on=["step_public_acquire"],
                condition="if_requested_fields_missing",
                execution_group=1,
                idempotency_key=f"{workflow_id}:step_structured_evidence",
            ))
            # Adaptive JS fallback step ready if HTTP detects JS shell
            steps.append(WorkflowStep(
                step_id="step_adaptive_js_fallback",
                name="Adaptive dynamic rendering on JS-shell detection",
                capability_id="scrapling_dynamic",
                operation="dynamic_render",
                inputs=dict(base_inputs),
                depends_on=["step_public_acquire"],
                condition="if_dynamic_needed",
                execution_group=1,
                idempotency_key=f"{workflow_id}:step_adaptive_js_fallback",
                fallback_capabilities=["playwright_deterministic", "browser_harness"],
            ))
        return steps

    async def _save_workflow(self, wf: BrowserWorkflow) -> None:
        wf.updated_at_ms = int(time.time() * 1000)
        await self.store.execute(
            """
            INSERT INTO browser_workflows(
              workflow_id, objective_text, objective_digest, interpreted_json, workflow_json,
              status, selected_capabilities_json, session_context_json, checkpoint_json,
              verification_json, execution_record_json, error_code, created_at_ms, updated_at_ms, completed_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(workflow_id) DO UPDATE SET
              workflow_json = excluded.workflow_json,
              status = excluded.status,
              selected_capabilities_json = excluded.selected_capabilities_json,
              session_context_json = excluded.session_context_json,
              checkpoint_json = excluded.checkpoint_json,
              verification_json = excluded.verification_json,
              execution_record_json = excluded.execution_record_json,
              error_code = excluded.error_code,
              updated_at_ms = excluded.updated_at_ms,
              completed_at_ms = excluded.completed_at_ms
            """,
            (
                wf.workflow_id,
                wf.objective,
                digest({"objective": wf.objective}),
                wf.interpreted.model_dump_json(),
                wf.model_dump_json(),
                wf.status.value,
                Store.dumps(wf.selected_capabilities),
                Store.dumps(wf.session_requirements),
                Store.dumps(wf.checkpoint),
                Store.dumps(wf.verification),
                wf.execution_record.model_dump_json() if wf.execution_record else None,
                wf.error_code,
                wf.created_at_ms,
                wf.updated_at_ms,
                wf.completed_at_ms,
            ),
        )

    async def get_workflow(self, workflow_id: str) -> BrowserWorkflow | None:
        row = await self.store.fetchone(
            "SELECT workflow_json FROM browser_workflows WHERE workflow_id = ?",
            (workflow_id,),
        )
        if row is None:
            return None
        return BrowserWorkflow.model_validate_json(str(row["workflow_json"]))

    async def list_workflows(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self.store.fetchall(
            "SELECT workflow_id, objective_text, status, selected_capabilities_json, error_code, "
            "created_at_ms, updated_at_ms, completed_at_ms FROM browser_workflows "
            "ORDER BY updated_at_ms DESC LIMIT ?",
            (max(1, min(int(limit), 200)),),
        )
        return [
            {
                "workflow_id": str(r["workflow_id"]),
                "objective": str(r["objective_text"]),
                "status": str(r["status"]),
                "selected_capabilities": json.loads(str(r["selected_capabilities_json"])),
                "error_code": r["error_code"],
                "created_at_ms": int(r["created_at_ms"]),
                "updated_at_ms": int(r["updated_at_ms"]),
                "completed_at_ms": r["completed_at_ms"],
            }
            for r in rows
        ]

    async def modify_workflow(
        self,
        workflow_id: str,
        *,
        steps: list[dict[str, Any]] | None = None,
        add_steps: list[dict[str, Any]] | None = None,
        reason: str = "agent_directed_modification",
    ) -> BrowserWorkflow:
        wf = await self.get_workflow(workflow_id)
        if wf is None:
            raise KeyError("UNKNOWN_BROWSER_WORKFLOW")
        if wf.status in {WorkflowStatus.CANCELLED, WorkflowStatus.BLOCKED_POLICY}:
            raise ValueError(f"workflow_not_modifiable:{wf.status.value}")

        preserved = [s for s in wf.steps if s.status in {StepStatus.COMPLETED, StepStatus.VERIFIED}]
        if steps is not None:
            rebuilt = list(preserved)
            seen_ids = {s.step_id for s in rebuilt}
            for idx, raw in enumerate(steps):
                sid = str(raw.get("step_id") or f"step_mod_{idx + 1}")
                if sid in seen_ids:
                    continue
                rebuilt.append(WorkflowStep(
                    step_id=sid,
                    name=str(raw.get("name") or sid),
                    capability_id=str(raw.get("capability_id") or wf.selection_plan.primary_capability),
                    operation=str(raw.get("operation") or "execute"),
                    inputs=dict(raw.get("inputs") or {}),
                    depends_on=list(raw.get("depends_on") or []),
                    condition=str(raw.get("condition") or "always"),
                    execution_group=int(raw.get("execution_group", len(rebuilt))),
                    mutating=bool(raw.get("mutating", False)),
                    idempotency_key=f"{wf.workflow_id}:{sid}:{int(time.time())}",
                    fallback_capabilities=list(raw.get("fallback_capabilities") or []),
                ))
            wf.steps = rebuilt
        if add_steps:
            for idx, raw in enumerate(add_steps):
                sid = str(raw.get("step_id") or f"step_add_{len(wf.steps) + idx + 1}")
                wf.steps.append(WorkflowStep(
                    step_id=sid,
                    name=str(raw.get("name") or sid),
                    capability_id=str(raw.get("capability_id") or wf.selection_plan.primary_capability),
                    operation=str(raw.get("operation") or "execute"),
                    inputs=dict(raw.get("inputs") or {}),
                    depends_on=list(raw.get("depends_on") or []),
                    condition=str(raw.get("condition") or "always"),
                    execution_group=int(raw.get("execution_group", len(wf.steps))),
                    mutating=bool(raw.get("mutating", False)),
                    idempotency_key=f"{wf.workflow_id}:{sid}:{int(time.time())}",
                    fallback_capabilities=list(raw.get("fallback_capabilities") or []),
                ))

        wf.selected_capabilities = list(dict.fromkeys(s.capability_id for s in wf.steps))
        wf.modifications.append({"at_ms": int(time.time() * 1000), "reason": reason})
        if wf.status in {WorkflowStatus.FAILED, WorkflowStatus.WAITING_FOR_HUMAN}:
            wf.status = WorkflowStatus.PLANNED
        await self._save_workflow(wf)
        return wf

    async def cancel_workflow(self, workflow_id: str, *, reason: str = "caller_cancelled") -> BrowserWorkflow:
        wf = await self.get_workflow(workflow_id)
        if wf is None:
            raise KeyError("UNKNOWN_BROWSER_WORKFLOW")
        if wf.status in {WorkflowStatus.VERIFIED, WorkflowStatus.CANCELLED}:
            return wf
        for s in wf.steps:
            if s.status in {StepStatus.PENDING, StepStatus.RUNNING}:
                s.status = StepStatus.SKIPPED
        wf.status = WorkflowStatus.CANCELLED
        wf.error_code = reason
        wf.completed_at_ms = int(time.time() * 1000)
        wf.execution_record = self._build_execution_record(wf, runtime_versions={})
        await self._save_workflow(wf)
        return wf

    async def _ensure_profile_registered(self, profile_alias: str) -> None:
        if profile_alias == "public_research":
            await self.broker.ensure_registered_profile(profile_alias=profile_alias)
            return
        row = await self.store.fetchone(
            "SELECT profile_alias FROM browser_profiles WHERE profile_alias = ?",
            (profile_alias,),
        )
        if row is None:
            secret_ref = (
                "secretref://browser/owner-persistent"
                if profile_alias == "owner_persistent"
                else "secretref://browser/owner-primary"
            )
            await self.broker.register_profile(profile_alias=profile_alias, secret_ref=secret_ref)

    async def _record_step_receipt(
        self,
        *,
        workflow_id: str,
        step: WorkflowStep,
        evidence_ref: str | None,
    ) -> None:
        await self.store.execute(
            """
            INSERT INTO browser_workflow_receipts(
              receipt_id, workflow_id, step_id, capability_id, operation,
              idempotency_key, mutating, status, failure_class, evidence_ref,
              receipt_json, latency_ms, created_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"bwrcpt_{uuid.uuid4().hex}",
                workflow_id,
                step.step_id,
                step.capability_id,
                step.operation,
                step.idempotency_key or f"{workflow_id}:{step.step_id}",
                1 if step.mutating else 0,
                step.status.value,
                step.failure_class.value if step.failure_class else None,
                evidence_ref,
                Store.dumps({
                    "step_id": step.step_id,
                    "capability_id": step.capability_id,
                    "operation": step.operation,
                    "status": step.status.value,
                    "error_code": step.error_code,
                    "latency_ms": step.latency_ms,
                }),
                step.latency_ms,
                int(time.time() * 1000),
            ),
        )

    async def invoke_capability(
        self,
        capability_id: str,
        *,
        operation: str,
        inputs: dict[str, Any],
        workflow_id: str | None = None,
    ) -> dict[str, Any]:
        """Direct Individual Capability Mode (Mode 3) with full policy, session & evidence guarantees."""
        cap = await self.registry.get(capability_id, refresh=True)
        if cap is None:
            raise ValueError(f"unknown_capability:{capability_id}")
        if not cap.enabled:
            raise BrowserPolicyError(f"capability_disabled:{capability_id}")

        url = str(inputs.get("url") or "").strip()
        target_domain = str(inputs.get("target_domain") or "").strip().lower()
        if url and not target_domain:
            target_domain = (urlsplit(url).hostname or "").lower().rstrip(".")
        if url:
            validate_public_url(url, target_domain=target_domain or None, check_dns=False)

        self.policy.assert_no_secrets(inputs, context="capability_invoke_inputs")

        if capability_id == "httpx_http":
            return await self.httpx.fetch(
                url, method=str(inputs.get("method") or "GET"), target_domain=target_domain or None
            )

        if capability_id in {"scrapling_http", "scrapling_dynamic", "crawlee_crawl", "katana_recon"}:
            if self.acquisition_runtime is None:
                raise BrowserAdapterError("WEB_ACQUISITION_UNCONFIGURED")
            item = await self.frontier.enqueue(
                url,
                profile_alias="public_research",
                source="ORCHESTRATION_CAPABILITY",
                priority=80,
                max_attempts=1,
            )
            if capability_id == "scrapling_http":
                res = await self.acquisition_runtime.fetch_http(item)
            elif capability_id == "scrapling_dynamic":
                res = await self.acquisition_runtime.fetch_browser(item)
            elif capability_id == "katana_recon":
                res = await self.acquisition_runtime.recon(item, depth=int(inputs.get("depth", 1)))
            else:
                res = await self.acquisition_runtime.crawl(
                    item,
                    max_pages=int(inputs.get("max_pages", 10)),
                    max_depth=int(inputs.get("max_depth", 2)),
                    max_concurrency=int(inputs.get("max_concurrency", 2)),
                    timeout_seconds=int(inputs.get("timeout_seconds", 60)),
                )
            content_digest = str(res.get("content_digest") or digest(res))
            ev = await self.acq_evidence.record(
                item_id=item.item_id,
                kind="ORCHESTRATION_PUBLIC_ACQUISITION",
                content_digest=content_digest,
                source_url=item.canonical_url,
                byte_size=int(res.get("byte_size") or len(Store.dumps(res).encode("utf-8"))),
                detail={"capability_id": capability_id, "workflow_id": workflow_id},
            )
            res["evidence_ref"] = f"web-acquisition-evidence://{ev.evidence_id}"
            return res

        if capability_id == "owner_persistent_browser":
            if self.owner_browser is None:
                raise BrowserAdapterError("OWNER_BROWSER_UNCONFIGURED")
            profile_alias = str(inputs.get("profile_alias") or "owner_persistent")
            task_id = str(inputs.get("task_id") or workflow_id or f"btask_{uuid.uuid4().hex[:16]}")
            await self._ensure_profile_registered(profile_alias)
            task = BrowserTask(
                task_id=task_id,
                profile_alias=profile_alias,
                strategy=BrowserStrategy.HARNESS,
                autonomy_tier=AutonomyTier.L1_HARNESS_DETERMINISTIC,
                action_class=ActionClass.A2,
                target_domain=target_domain or "example.com",
                goal=str(inputs.get("goal") or f"owner persistent browser {operation}"),
                mutating=False,
                started_at_ms=int(time.time() * 1000),
            )
            if operation == "tabs":
                return await self.owner_browser.tabs(profile_alias=profile_alias)
            lease = await self.broker.acquire_lease(
                profile_alias=profile_alias, task_id=task_id, ttl_seconds=180
            )
            try:
                fence = broker_lease_fence(self.broker, lease)
                with harness_lease_fence(fence):
                    if operation == "navigate":
                        return await self.owner_browser.navigate(task, url)
                    if operation == "page_info":
                        return await self.owner_browser.page_info(task)
                    if operation == "handover_status":
                        return await self.owner_browser.handover_status(task)
                    if operation == "click":
                        return await self.owner_browser.click(task, str(inputs["locator"]))
                    if operation == "fill_public":
                        return await self.owner_browser.fill_public(
                            task, str(inputs["locator"]), str(inputs.get("value", ""))
                        )
                    if operation == "press":
                        return await self.owner_browser.press(task, str(inputs["key"]))
                    if operation == "scroll":
                        return await self.owner_browser.scroll(task, int(inputs.get("delta_y", 500)))
                    if operation == "wait":
                        return await self.owner_browser.wait(
                            task, str(inputs.get("selector", "")), int(inputs.get("timeout_ms", 3000))
                        )
                    if operation == "screenshot":
                        return await self.owner_browser.screenshot(task, bool(inputs.get("full_page", False)))
                    if operation == "close_task_tab":
                        return await self.owner_browser.close_task_tab(task)
                    raise ValueError(f"unsupported_owner_browser_operation:{operation}")
            finally:
                await self.broker.release_lease_if_held(lease)

        if capability_id in {"browser_harness", "playwright_deterministic"}:
            adapter = self.harness
            if adapter is None or (not adapter.enabled or not adapter.configured):
                raise BrowserAdapterError("BROWSER_HARNESS_UNAVAILABLE")
            profile_alias = str(inputs.get("profile_alias") or "public_research")
            if not target_domain:
                raise BrowserPolicyError("browser_target_domain_missing")
            self.policy.check_task(profile_alias=profile_alias, strategy=BrowserStrategy.HARNESS,
                                   tier=AutonomyTier.L1_HARNESS_DETERMINISTIC,
                                   action_class=ActionClass.A2, target_domain=target_domain,
                                   mutating=False)
            try:
                parts = urlsplit(url)
                declared = [f"{parts.scheme}://{parts.netloc}"] if url else None
                task_scope = scope_for_new_task(target_domain, declared)
            except TaskScopeError as exc:
                raise BrowserPolicyError(f"browser_task_scope_invalid:{exc.code}") from exc
            task_id = str(inputs.get("task_id") or workflow_id or f"btask_{uuid.uuid4().hex[:16]}")
            await self._ensure_profile_registered(profile_alias)
            task = BrowserTask(
                task_id=task_id,
                profile_alias=profile_alias,
                strategy=BrowserStrategy.HARNESS,
                autonomy_tier=AutonomyTier.L1_HARNESS_DETERMINISTIC,
                action_class=ActionClass.A2,
                target_domain=target_domain,
                scope=task_scope,
                goal=str(inputs.get("goal") or f"deterministic {operation}"),
                mutating=False,
                started_at_ms=int(time.time() * 1000),
            )
            lease = await self.broker.acquire_lease(
                profile_alias=profile_alias, task_id=task_id, ttl_seconds=180
            )
            try:
                fence = broker_lease_fence(self.broker, lease)
                with harness_lease_fence(fence):
                    if operation in {"navigate", "execute"}:
                        nav = await adapter.navigate(task, url)
                        info = await adapter.page_info(task)
                        # Independently read the guarded page after navigation. Project
                        # only observed fields; a transport success alone is not evidence.
                        actual_url = str(info.get("url") or "")
                        if not actual_url or url_scope_violation(task_scope, actual_url):
                            raise BrowserPolicyError("browser_harness_readback_outside_scope")
                        extraction = info.get("extraction") or {}
                        visible = extraction.get("visible_text") if isinstance(extraction, dict) else None
                        elements = info.get("elements")
                        result = {"ok": True, "navigate": nav, "page_info": info,
                                  "final_url": actual_url, "title": info.get("title"),
                                  "contains_secrets": False}
                        if isinstance(visible, str) and visible.strip():
                            result["content_digest"] = "sha256:" + hashlib.sha256(visible.encode()).hexdigest()
                        if isinstance(elements, list):
                            result["controls"] = elements
                        return result
                    if operation == "page_info":
                        return await adapter.page_info(task)
                    if operation == "screenshot":
                        return await adapter.screenshot(task)
                    if operation == "tabs":
                        return await adapter.tabs(task)
                    if operation == "describe":
                        return await adapter.describe(task, str(inputs["locator"]))
                    raise ValueError(f"unsupported_harness_operation:{operation}")
            finally:
                await self.broker.release_lease_if_held(lease)

        if capability_id == "stagehand_semantic":
            if self.stagehand is None:
                raise BrowserAdapterError("STAGEHAND_UNAVAILABLE")
            profile_alias = str(inputs.get("profile_alias") or "public_research")
            task_id = str(inputs.get("task_id") or workflow_id or f"btask_{uuid.uuid4().hex[:16]}")
            task = BrowserTask(
                task_id=task_id,
                profile_alias=profile_alias,
                strategy=BrowserStrategy.STAGEHAND,
                autonomy_tier=AutonomyTier.L3_STAGEHAND_OBSERVE,
                action_class=ActionClass.A2,
                target_domain=target_domain or "example.com",
                goal=str(inputs.get("instruction") or "semantic observation"),
                started_at_ms=int(time.time() * 1000),
            )
            if operation in {"semantic_observe", "observe"}:
                obs = await self.stagehand.observe(task, str(inputs.get("instruction") or "inspect controls"))
                return {"ok": True, "controls": obs.controls, "extraction": obs.extraction, "contains_secrets": False}
            if operation in {"semantic_extract", "extract"}:
                obs = await self.stagehand.extract(
                    task, str(inputs.get("instruction") or "extract"), dict(inputs.get("schema") or {})
                )
                return {"ok": True, "extraction": obs.extraction, "contains_secrets": False}
            raise ValueError(f"unsupported_stagehand_operation:{operation}")

        if capability_id == "session_broker":
            profile_alias = str(inputs.get("profile_alias") or "public_research")
            if operation == "register_profile":
                return await self.broker.register_profile(
                    profile_alias=profile_alias, secret_ref=inputs.get("secret_ref")
                )
            raise ValueError(f"unsupported_session_broker_operation:{operation}")

        # Custom registered capabilities via loopback HTTP endpoint
        if cap.custom_endpoint:
            parsed = urlsplit(cap.custom_endpoint)
            if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
                raise BrowserPolicyError("custom_capability_must_be_loopback")
            async with httpx.AsyncClient(timeout=20.0) as client:
                r = await client.post(cap.custom_endpoint, json={"operation": operation, "inputs": inputs})
            r.raise_for_status()
            return dict(r.json())

        raise ValueError(f"capability_not_directly_invocable:{capability_id}")

    async def execute_workflow(
        self,
        workflow_id: str,
        *,
        resume: bool = False,
        force_continue_readonly: bool = False,
    ) -> BrowserWorkflow:
        wf = await self.get_workflow(workflow_id)
        if wf is None:
            raise KeyError("UNKNOWN_BROWSER_WORKFLOW")
        if wf.status in {WorkflowStatus.CANCELLED, WorkflowStatus.BLOCKED_POLICY}:
            return wf
        if wf.status is WorkflowStatus.VERIFIED and not resume:
            return wf

        wf.status = WorkflowStatus.RUNNING
        await self._save_workflow(wf)

        dynamic_needed = wf.interpreted.js_rendering_required == "REQUIRED"
        runtime_versions: dict[str, str] = {}
        failures: list[str] = []
        recoveries: list[dict[str, Any]] = []

        # Group steps by execution_group so independent steps in a group run bounded in parallel
        groups = sorted({s.execution_group for s in wf.steps})
        for grp in groups:
            grp_steps = [s for s in wf.steps if s.execution_group == grp]
            coros = []
            for step in grp_steps:
                if step.status in {StepStatus.COMPLETED, StepStatus.VERIFIED, StepStatus.SKIPPED}:
                    continue
                if step.condition == "if_requested_fields_missing":
                    checks = self._verify_workflow_outcome(wf)["checks"]
                    missing = any(not v for k, v in checks.items() if k.startswith("requested_"))
                    if not missing or any(s.status is StepStatus.BLOCKED for s in wf.steps):
                        step.status = StepStatus.SKIPPED
                        continue
                    wf.modifications.append({"at_ms": int(time.time() * 1000), "reason": "recover_missing_requested_fields", "triggered_by": step.step_id})
                if step.condition == "if_dynamic_needed" and not dynamic_needed:
                    step.status = StepStatus.SKIPPED
                    continue
                coros.append(
                    self._execute_one_step(
                        wf, step, resume=resume, force_continue_readonly=force_continue_readonly
                    )
                )
            if coros:
                results = await asyncio.gather(*coros)
                for step_obj, step_rec in results:
                    if step_rec:
                        recoveries.extend(step_rec)
                    if step_obj.failure_class:
                        failures.append(step_obj.failure_class.value)
                    out = step_obj.output
                    content_lower = str(out.get("content") or out.get("text_excerpt") or "").lower()
                    if out.get("needs_dynamic_render") or out.get("js_required_signals") or (
                        "enable javascript" in content_lower and len(content_lower.strip()) < 500
                    ):
                        if not dynamic_needed:
                            dynamic_needed = True
                            wf.modifications.append({
                                "at_ms": int(time.time() * 1000),
                                "reason": "adaptive_upgrade_js_rendering_required",
                                "triggered_by": step_obj.step_id,
                            })
                    if out.get("runtime_version"):
                        runtime_versions[step_obj.capability_id] = str(out["runtime_version"])
                    if step_obj.capability_id == "owner_persistent_browser" and (
                        out.get("captcha_detected") or out.get("auth_wall_detected")
                    ):
                        if not force_continue_readonly:
                            wf.status = WorkflowStatus.WAITING_FOR_HUMAN
                            wf.checkpoint = {
                                "pending_step_id": step_obj.step_id,
                                "task_id": wf.workflow_id,
                                "display": out.get("display", ":99"),
                                "novnc_endpoints": (out.get("human_intervention") or {}).get(
                                    "novnc_endpoints",
                                    ["https://100.73.186.99:17983", "http://10.66.66.1:6085"],
                                ),
                                "captcha_detected": bool(out.get("captcha_detected")),
                                "captcha_signals": out.get("captcha_signals", []),
                                "auth_wall_detected": bool(out.get("auth_wall_detected")),
                                "auth_signals": out.get("auth_signals", []),
                                "target_url": out.get("url") or step_obj.inputs.get("url"),
                                "instructions": (
                                    "Manual owner authentication/CAPTCHA verification is required on display :99. "
                                    "Complete verification via private noVNC without altering automation scope, then call resume."
                                ),
                                "updated_at_ms": int(time.time() * 1000),
                            }
                            wf.verification = {
                                "status": "PENDING_HUMAN_INTERVENTION",
                                "verified": False,
                                "checks": {"no_secret_leaks": True, "session_preserved": True},
                            }
                            wf.execution_record = self._build_execution_record(
                                wf,
                                runtime_versions=runtime_versions,
                                failures=failures,
                                recoveries=recoveries,
                            )
                            await self._save_workflow(wf)
                            return wf

            # Checkpoint after each execution group
            wf.checkpoint = {
                "last_completed_group": grp,
                "completed_steps": [s.step_id for s in wf.steps if s.status in {StepStatus.COMPLETED, StepStatus.VERIFIED}],
                "updated_at_ms": int(time.time() * 1000),
            }
            await self._save_workflow(wf)

        # Final independent verification
        verification = self._verify_workflow_outcome(wf)
        wf.verification = verification
        if any(s.status is StepStatus.BLOCKED for s in wf.steps):
            wf.status = WorkflowStatus.BLOCKED_POLICY
        elif any(s.status is StepStatus.FAILED for s in wf.steps) or not verification.get("verified"):
            wf.status = WorkflowStatus.FAILED
        else:
            wf.status = WorkflowStatus.VERIFIED
            wf.completed_at_ms = int(time.time() * 1000)

        wf.execution_record = self._build_execution_record(
            wf,
            runtime_versions=runtime_versions,
            failures=failures,
            recoveries=recoveries,
        )
        await self._save_workflow(wf)

        total_latency = sum(s.latency_ms for s in wf.steps)
        await self.intelligence.record_outcome(
            workflow=wf,
            success=(wf.status is WorkflowStatus.VERIFIED),
            avg_latency_ms=total_latency,
            site_fingerprint=self._site_fingerprint(wf),
        )
        return wf

    async def _execute_one_step(
        self,
        wf: BrowserWorkflow,
        step: WorkflowStep,
        *,
        resume: bool = False,
        force_continue_readonly: bool = False,
    ) -> tuple[WorkflowStep, list[dict[str, Any]]]:
        recoveries: list[dict[str, Any]] = []
        async with self._concurrency_sem:
            # Duplicate-action prevention for mutating steps
            if step.mutating and step.idempotency_key:
                prior = await self.store.fetchone(
                    "SELECT status, receipt_json FROM browser_workflow_receipts "
                    "WHERE idempotency_key = ? AND status IN ('COMPLETED','VERIFIED') LIMIT 1",
                    (step.idempotency_key,),
                )
                if prior is not None and not (resume and step.capability_id == "owner_persistent_browser"):
                    step.status = StepStatus.VERIFIED
                    return step, recoveries

            step.status = StepStatus.RUNNING
            candidates = [step.capability_id] + [
                fb for fb in step.fallback_capabilities if fb != step.capability_id
            ]
            last_error: tuple[str, FailureClassification] | None = None

            for idx, cid in enumerate(candidates):
                step.attempts += 1
                started = time.monotonic()
                op = "handover_status" if (resume and cid == "owner_persistent_browser" and step.operation == "navigate") else step.operation
                inputs = {**step.inputs, "task_id": wf.workflow_id}
                if idx and not wf.interpreted.mutating and cid in {"browser_harness", "playwright_deterministic"} and op in {"semantic_observe", "dynamic_render"}:
                    op = "navigate"
                try:
                    output = await asyncio.wait_for(
                        self.invoke_capability(cid, operation=op, inputs=inputs, workflow_id=wf.workflow_id),
                        timeout=step.timeout_seconds,
                    )
                    step.latency_ms = max(1, int((time.monotonic() - started) * 1000))
                    self.policy.assert_no_secrets(output, context=f"step_{step.step_id}")
                    if idx > 0:
                        recoveries.append({
                            "step_id": step.step_id,
                            "from_capability": step.capability_id,
                            "recovered_with": cid,
                            "reason": last_error[0] if last_error else "fallback",
                        })
                        step.capability_id = cid
                        step.operation = op
                        wf.modifications.append({
                            "at_ms": int(time.time() * 1000),
                            "reason": f"fallback_recovery:{step.step_id}->{cid}",
                        })
                    step.output = output
                    step.evidence_ref = output.get("evidence_ref")
                    step.error_code = None
                    step.failure_class = None
                    if cid == "owner_persistent_browser" and (output.get("captcha_detected") or output.get("auth_wall_detected")) and not force_continue_readonly:
                        step.status = StepStatus.PENDING
                    else:
                        step.status = StepStatus.VERIFIED
                    await self._record_step_receipt(workflow_id=wf.workflow_id, step=step, evidence_ref=step.evidence_ref)
                    return step, recoveries
                except (BrowserPolicyError, HttpxAdapterError) as exc:
                    step.latency_ms = max(1, int((time.monotonic() - started) * 1000))
                    code = getattr(exc, "code", str(exc))
                    fclass = classify_failure(code, str(exc))
                    last_error = (str(exc), fclass)
                    # Policy restrictions must never be bypassed by switching tools
                    if fclass is FailureClassification.POLICY_OR_AUTHORISATION_RESTRICTION:
                        step.status = StepStatus.BLOCKED
                        step.error_code = str(exc)
                        step.failure_class = fclass
                        await self._record_step_receipt(workflow_id=wf.workflow_id, step=step, evidence_ref=None)
                        return step, recoveries
                except Exception as exc:
                    step.latency_ms = max(1, int((time.monotonic() - started) * 1000))
                    code = getattr(exc, "code", type(exc).__name__)
                    fclass = classify_failure(code, str(exc))
                    last_error = (str(exc), fclass)
                    if fclass is FailureClassification.POLICY_OR_AUTHORISATION_RESTRICTION:
                        step.status = StepStatus.BLOCKED
                        step.error_code = str(exc)
                        step.failure_class = fclass
                        await self._record_step_receipt(workflow_id=wf.workflow_id, step=step, evidence_ref=None)
                        return step, recoveries

            # Exhausted candidates
            step.status = StepStatus.FAILED
            if last_error:
                step.error_code = last_error[0][:240]
                step.failure_class = last_error[1]
            await self._record_step_receipt(workflow_id=wf.workflow_id, step=step, evidence_ref=None)
            return step, recoveries

    def _verify_workflow_outcome(self, wf: BrowserWorkflow) -> dict[str, Any]:
        ran_steps = [s for s in wf.steps if s.status in {StepStatus.COMPLETED, StepStatus.VERIFIED}]
        checks: dict[str, bool] = {
            "has_executed_steps": len(ran_steps) > 0,
            "all_required_steps_succeeded": all(
                s.status in {StepStatus.COMPLETED, StepStatus.VERIFIED, StepStatus.SKIPPED}
                for s in wf.steps
            ),
            "no_secret_leaks": all(
                s.output.get("contains_secrets", False) is False for s in ran_steps
            ),
            "domain_scope_matched": True,
            "non_empty_evidence": False,
        }
        expected_domains = [d.lower() for d in wf.interpreted.target_domains]
        for s in ran_steps:
            out = s.output
            if out.get("content_digest") or out.get("screenshot_digest") or out.get("endpoints") is not None or out.get("tabs") is not None:
                checks["non_empty_evidence"] = True
            url_out = str(out.get("final_url") or out.get("url") or "")
            if url_out and expected_domains:
                host = (urlsplit(url_out).hostname or "").lower().rstrip(".")
                if host and not any(host == d or host.endswith("." + d) for d in expected_domains):
                    checks["domain_scope_matched"] = False
        # Acquisition evidence alone does not prove explicitly requested fields.
        import re
        objective = wf.objective.lower()
        def has_field(keys):
            return any(isinstance(s.output.get(k), str) and s.output[k].strip()
                       or isinstance(s.output.get(k), list) and any(isinstance(v, str) and v.strip() for v in s.output[k])
                       for s in ran_steps for k in keys)
        if re.search(r"\b(?:page title|title)\b", objective):
            checks["requested_title_present"] = has_field(("title", "page_title"))
        if re.search(r"\b(?:heading|headings|h1)\b", objective):
            checks["requested_heading_present"] = has_field(("heading", "headings", "h1"))
        if re.search(r"\b(?:inspect|identify|list|find)\s+(?:its\s+|the\s+)?controls\b", objective):
            checks["requested_controls_observed"] = any(
                isinstance(s.output.get("controls"), list) and bool(s.output["controls"])
                for s in ran_steps
            )
        verified = all(checks.values())
        return {
            "verified": verified,
            "status": "VERIFIED" if verified else "UNVERIFIED",
            "checks": checks,
            "verified_at_ms": int(time.time() * 1000),
        }

    @staticmethod
    def _site_fingerprint(wf: BrowserWorkflow) -> str | None:
        titles = [str(s.output.get("title") or "") for s in wf.steps if s.output.get("title")]
        if not titles:
            return None
        return hashlib.sha256("|".join(titles).encode("utf-8")).hexdigest()[:24]

    def _build_execution_record(
        self,
        wf: BrowserWorkflow,
        *,
        runtime_versions: dict[str, str],
        failures: list[str] | None = None,
        recoveries: list[dict[str, Any]] | None = None,
    ) -> BrowserExecutionRecord:
        observations: dict[str, Any] = {}
        for s in wf.steps:
            if s.output:
                observations[s.step_id] = {
                    k: v
                    for k, v in s.output.items()
                    if k in {
                        "status", "final_url", "url", "title", "content_digest", "byte_size",
                        "endpoint_count", "endpoints", "visited_count", "discovered_count",
                        "captcha_detected", "captcha_signals", "auth_wall_detected",
                        "auth_signals", "forms", "human_intervention", "injection_assessment",
                        "needs_dynamic_render", "evidence_ref", "headings",
                    }
                }
        outstanding: list[str] = []
        if wf.status is WorkflowStatus.WAITING_FOR_HUMAN:
            outstanding.append("owner_manual_auth_or_captcha_on_display_:99")
        return BrowserExecutionRecord(
            workflow_id=wf.workflow_id,
            original_objective=wf.objective,
            interpreted_requirements=wf.interpreted.model_dump(mode="json"),
            selected_capabilities=wf.selected_capabilities,
            selection_reasons=wf.selection_reasons,
            generated_workflow=[
                {"step_id": s.step_id, "name": s.name, "capability_id": s.capability_id, "operation": s.operation}
                for s in wf.steps
            ],
            workflow_modifications=wf.modifications,
            actual_execution_outcomes=[
                {
                    "step_id": s.step_id,
                    "capability_id": s.capability_id,
                    "status": s.status.value,
                    "latency_ms": s.latency_ms,
                    "error_code": s.error_code,
                    "evidence_ref": s.evidence_ref,
                }
                for s in wf.steps
            ],
            runtime_versions=runtime_versions,
            observations=observations,
            verification_results=wf.verification,
            failure_classifications=failures or [],
            recovery_actions=recoveries or [],
            resource_consumption={
                "total_step_latency_ms": sum(s.latency_ms for s in wf.steps),
                "steps_executed": sum(1 for s in wf.steps if s.attempts > 0),
                "concurrency_cap": 2,
            },
            final_completion_status=wf.status.value,
            outstanding_dependencies=outstanding,
        )

    async def orchestrate(
        self,
        objective: str,
        *,
        urls: list[str] | None = None,
        hints: dict[str, Any] | None = None,
        extraction_schema: dict[str, Any] | None = None,
        explicit_capability: str | None = None,
    ) -> BrowserWorkflow:
        wf = await self.plan_workflow(
            objective,
            urls=urls,
            hints=hints,
            extraction_schema=extraction_schema,
            explicit_capability=explicit_capability,
        )
        if wf.status is WorkflowStatus.BLOCKED_POLICY:
            wf.execution_record = self._build_execution_record(wf, runtime_versions={})
            await self._save_workflow(wf)
            return wf
        return await self.execute_workflow(wf.workflow_id)


__all__ = [
    "BrowserExecutionRecord",
    "BrowserOrchestrationEngine",
    "BrowserWorkflow",
    "FailureClassification",
    "StepStatus",
    "WorkflowIntelligenceStore",
    "WorkflowStatus",
    "WorkflowStep",
    "classify_failure",
]
