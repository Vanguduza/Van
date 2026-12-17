"""Intelligent capability ranking, selection and session context intelligence (Sections 9 & 13)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from van_gateway.browser.capability_registry import (
    BrowserCapabilityManifest,
    CapabilityOperationalState,
)
from van_gateway.browser.interpreter import (
    BrowserTaskClass,
    InterpretedBrowserTask,
    SessionContextType,
)


class CapabilityCandidateScore(BaseModel):
    capability_id: str
    operational_state: str
    total_score: float
    breakdown: dict[str, float] = Field(default_factory=dict)
    selected: bool = False
    exclusion_reason: str | None = None


class ToolSelectionPlan(BaseModel):
    primary_capability: str
    stage_capabilities: dict[str, str] = Field(default_factory=dict)
    fallback_chain: list[str] = Field(default_factory=list)
    session_context: SessionContextType
    profile_alias: str
    selection_reasons: list[str] = Field(default_factory=list)
    ranked_candidates: list[CapabilityCandidateScore] = Field(default_factory=list)


_HEALTH_WEIGHT = {
    CapabilityOperationalState.FUNCTIONALLY_QUALIFIED: 40.0,
    CapabilityOperationalState.HEALTHY: 30.0,
    CapabilityOperationalState.RUNNING: 15.0,
    CapabilityOperationalState.CONFIGURED: 5.0,
    CapabilityOperationalState.INSTALLED: 0.0,
    CapabilityOperationalState.DEGRADED: -60.0,
    CapabilityOperationalState.UNAVAILABLE: -100.0,
    CapabilityOperationalState.INCOMPATIBLE: -120.0,
    CapabilityOperationalState.NOT_AUTHORISED: -150.0,
}


class BrowserCapabilitySelector:
    """Ranks capabilities using health, suitability, session isolation, resource cost & telemetry."""

    def select(
        self,
        interpreted: InterpretedBrowserTask,
        capabilities: list[BrowserCapabilityManifest],
        *,
        telemetry_stats: dict[str, dict[str, float]] | None = None,
        explicit_capability: str | None = None,
    ) -> ToolSelectionPlan:
        telemetry = telemetry_stats or {}
        by_id = {c.capability_id: c for c in capabilities}
        ranked: list[CapabilityCandidateScore] = []

        for cap in capabilities:
            if cap.capability_id == "session_broker":
                continue  # Supporting infrastructure rather than primary page actor
            health_score = _HEALTH_WEIGHT.get(cap.operational_state, 0.0)
            suitability = self._suitability_score(interpreted, cap)
            session_score = 15.0 if interpreted.session_context_type.value in cap.session_compatibility else -25.0
            if interpreted.authentication_required and not cap.supports_auth:
                session_score = -40.0 if interpreted.task_class == BrowserTaskClass.AUTHENTICATED_WORKFLOW else -5.0
            resource_score = (6 - cap.resource_cost_tier) * 4.0  # Simplicity / low-footprint preference
            hist = telemetry.get(cap.capability_id, {})
            success_rate = float(hist.get("success_rate", 0.85))
            hist_score = (success_rate - 0.5) * 20.0
            evidence_score = min(10.0, len(cap.evidence_capabilities) * 2.5)
            total = round(health_score + suitability + session_score + resource_score + hist_score + evidence_score, 2)

            exclusion = None
            if cap.operational_state in {
                CapabilityOperationalState.UNAVAILABLE,
                CapabilityOperationalState.DEGRADED,
                CapabilityOperationalState.INCOMPATIBLE,
                CapabilityOperationalState.NOT_AUTHORISED,
            }:
                exclusion = f"{cap.operational_state.value}: {cap.health_detail}"

            ranked.append(
                CapabilityCandidateScore(
                    capability_id=cap.capability_id,
                    operational_state=cap.operational_state.value,
                    total_score=total,
                    breakdown={
                        "health": health_score,
                        "suitability": suitability,
                        "session": session_score,
                        "resource_efficiency": resource_score,
                        "historical_reliability": round(hist_score, 2),
                        "evidence": evidence_score,
                    },
                    exclusion_reason=exclusion,
                )
            )

        ranked.sort(key=lambda item: item.total_score, reverse=True)
        usable = [c for c in ranked if c.exclusion_reason is None]

        if explicit_capability:
            cap_obj = by_id.get(explicit_capability)
            if cap_obj is None:
                raise ValueError(f"unknown_capability:{explicit_capability}")
            chosen = next((c for c in ranked if c.capability_id == explicit_capability), None)
            if chosen and chosen.exclusion_reason is not None:
                raise ValueError(f"capability_not_usable:{explicit_capability}:{chosen.exclusion_reason}")
            primary = explicit_capability
        elif usable:
            primary = usable[0].capability_id
        else:
            primary = ranked[0].capability_id if ranked else "httpx_http"

        for item in ranked:
            if item.capability_id == primary:
                item.selected = True

        # Stage-specific capabilities for multi-tool / composite tasks
        stages: dict[str, str] = {}
        reasons: list[str] = []

        public_http = self._best_usable(usable, ["scrapling_http", "httpx_http"])
        public_dyn = self._best_usable(usable, ["scrapling_dynamic", "playwright_deterministic", "browser_harness"])
        recon_cap = self._best_usable(usable, ["katana_recon", "crawlee_crawl", "httpx_http"])
        crawl_cap = self._best_usable(usable, ["crawlee_crawl", "katana_recon", "scrapling_http"])
        auth_cap = self._best_usable(usable, ["owner_persistent_browser", "browser_harness", "playwright_deterministic"])
        semantic_cap = self._best_usable(usable, ["stagehand_semantic", "browser_harness", "playwright_deterministic"])

        if interpreted.task_class is BrowserTaskClass.MULTI_STAGE_COMPOSITE:
            stages["public_discovery"] = explicit_capability or public_http or primary
            if interpreted.endpoint_discovery_required and recon_cap:
                stages["endpoint_discovery"] = recon_cap
            if interpreted.crawling_required and crawl_cap:
                stages["multi_page_crawl"] = crawl_cap
            if interpreted.js_rendering_required == "REQUIRED" and public_dyn:
                stages["dynamic_render"] = public_dyn
            if interpreted.authentication_required or interpreted.persistent_session_required:
                stages["authenticated_session"] = auth_cap or primary
            primary = explicit_capability or stages["public_discovery"]
            reasons.append("Composite assignment: start with lightweight public acquisition before escalating to dynamic or persistent owner browser.")
        elif interpreted.task_class is BrowserTaskClass.AUTHENTICATED_WORKFLOW:
            stages["authenticated_session"] = explicit_capability or auth_cap or primary
            primary = explicit_capability or stages["authenticated_session"]
            reasons.append("Authenticated/persistent objective: selected isolated authorised owner-session browser context.")
        elif interpreted.task_class is BrowserTaskClass.ENDPOINT_DISCOVERY:
            stages["endpoint_discovery"] = explicit_capability or recon_cap or primary
            primary = explicit_capability or stages["endpoint_discovery"]
            reasons.append("Scoped endpoint discovery objective: selected Katana/Crawlee public recon.")
        elif interpreted.task_class is BrowserTaskClass.MULTI_PAGE_RESEARCH:
            stages["multi_page_crawl"] = explicit_capability or crawl_cap or primary
            primary = explicit_capability or stages["multi_page_crawl"]
            reasons.append("Multi-page research objective: selected bounded Crawlee crawler.")
        elif interpreted.task_class is BrowserTaskClass.DYNAMIC_RENDERING:
            stages["dynamic_render"] = explicit_capability or public_dyn or primary
            primary = explicit_capability or stages["dynamic_render"]
            reasons.append("JavaScript rendering required: selected headless Chromium dynamic browser.")
        elif interpreted.task_class is BrowserTaskClass.SEMANTIC_NAVIGATION:
            stages["semantic_navigation"] = explicit_capability or semantic_cap or primary
            primary = explicit_capability or stages["semantic_navigation"]
            if primary != "stagehand_semantic":
                reasons.append("Stagehand semantic runtime unavailable/unauthorised; automatically degraded to deterministic browser inspection.")
            else:
                reasons.append("Semantic navigation objective: selected Stagehand semantic observation.")
        else:
            stages["public_acquisition"] = explicit_capability or public_http or primary
            primary = explicit_capability or stages["public_acquisition"]
            reasons.append("Public read-only objective: selected simplest reliable lightweight HTTP acquisition.")

        fallback_chain = [
            c.capability_id for c in usable if c.capability_id != primary
        ][:4]
        if primary in by_id:
            for fb in by_id[primary].fallback_capabilities:
                if fb in by_id and fb != primary and fb not in fallback_chain:
                    fb_score = next((r for r in ranked if r.capability_id == fb), None)
                    if fb_score and fb_score.exclusion_reason is None:
                        fallback_chain.append(fb)

        profile_alias = self._profile_for_session(interpreted.session_context_type, primary)
        return ToolSelectionPlan(
            primary_capability=primary,
            stage_capabilities=stages,
            fallback_chain=fallback_chain,
            session_context=interpreted.session_context_type,
            profile_alias=profile_alias,
            selection_reasons=reasons,
            ranked_candidates=ranked,
        )

    @staticmethod
    def _best_usable(usable: list[CapabilityCandidateScore], preferred: list[str]) -> str | None:
        usable_ids = {u.capability_id for u in usable}
        for cid in preferred:
            if cid in usable_ids:
                return cid
        return None

    @staticmethod
    def _profile_for_session(ctx: SessionContextType, primary: str) -> str:
        if primary == "owner_persistent_browser" or ctx in {
            SessionContextType.AUTHORISED_OWNER_PERSISTENT,
            SessionContextType.HUMAN_ASSISTED_SESSION,
        }:
            return "owner_persistent"
        if ctx is SessionContextType.TASK_PERSISTENT_PROFILE:
            return "authenticated_owner"
        return "public_research"

    @staticmethod
    def _suitability_score(interpreted: InterpretedBrowserTask, cap: BrowserCapabilityManifest) -> float:
        cid = cap.capability_id
        tc = interpreted.task_class
        if tc is BrowserTaskClass.PUBLIC_ACQUISITION:
            return {"scrapling_http": 42.0, "httpx_http": 40.0, "scrapling_dynamic": 22.0}.get(cid, 10.0)
        if tc is BrowserTaskClass.MULTI_PAGE_RESEARCH:
            return {"crawlee_crawl": 48.0, "katana_recon": 30.0, "scrapling_http": 18.0}.get(cid, 5.0)
        if tc is BrowserTaskClass.ENDPOINT_DISCOVERY:
            return {"katana_recon": 50.0, "crawlee_crawl": 32.0, "httpx_http": 20.0}.get(cid, 5.0)
        if tc is BrowserTaskClass.DYNAMIC_RENDERING:
            return {"scrapling_dynamic": 46.0, "playwright_deterministic": 40.0, "browser_harness": 38.0}.get(cid, 8.0)
        if tc is BrowserTaskClass.SEMANTIC_NAVIGATION:
            return {"stagehand_semantic": 48.0, "browser_harness": 35.0, "playwright_deterministic": 34.0}.get(cid, 10.0)
        if tc is BrowserTaskClass.DETERMINISTIC_INTERACTION:
            return {"browser_harness": 48.0, "playwright_deterministic": 45.0, "owner_persistent_browser": 35.0}.get(cid, 8.0)
        if tc is BrowserTaskClass.AUTHENTICATED_WORKFLOW:
            return {"owner_persistent_browser": 52.0, "browser_harness": 36.0, "playwright_deterministic": 34.0}.get(cid, 0.0)
        if tc is BrowserTaskClass.MULTI_STAGE_COMPOSITE:
            return {
                "scrapling_http": 40.0,
                "httpx_http": 38.0,
                "katana_recon": 36.0,
                "crawlee_crawl": 34.0,
                "scrapling_dynamic": 34.0,
                "owner_persistent_browser": 38.0,
                "browser_harness": 32.0,
            }.get(cid, 10.0)
        return 10.0


__all__ = [
    "BrowserCapabilitySelector",
    "CapabilityCandidateScore",
    "ToolSelectionPlan",
]
