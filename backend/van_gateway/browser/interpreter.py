"""Natural-language task interpretation for VAN Browser Fabric (Section 8)."""

from __future__ import annotations

import ipaddress
import re
from enum import Enum
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from van_gateway.browser.policy import BrowserPolicyEngine
from van_gateway.models import ActionClass

_URL_RE = re.compile(r"https?://[^\s<>'\"`)\]]+", re.IGNORECASE)
_DOMAIN_RE = re.compile(r"\b([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9-]{2,})+)\b", re.IGNORECASE)


class BrowserTaskClass(str, Enum):
    PUBLIC_ACQUISITION = "PUBLIC_ACQUISITION"
    MULTI_PAGE_RESEARCH = "MULTI_PAGE_RESEARCH"
    ENDPOINT_DISCOVERY = "ENDPOINT_DISCOVERY"
    DYNAMIC_RENDERING = "DYNAMIC_RENDERING"
    SEMANTIC_NAVIGATION = "SEMANTIC_NAVIGATION"
    DETERMINISTIC_INTERACTION = "DETERMINISTIC_INTERACTION"
    AUTHENTICATED_WORKFLOW = "AUTHENTICATED_WORKFLOW"
    MULTI_STAGE_COMPOSITE = "MULTI_STAGE_COMPOSITE"


class SessionContextType(str, Enum):
    UNAUTHENTICATED_HTTP = "UNAUTHENTICATED_HTTP"
    PUBLIC_DYNAMIC_BROWSER = "PUBLIC_DYNAMIC_BROWSER"
    ISOLATED_TEMP_BROWSER = "ISOLATED_TEMP_BROWSER"
    TASK_PERSISTENT_PROFILE = "TASK_PERSISTENT_PROFILE"
    AUTHORISED_OWNER_PERSISTENT = "AUTHORISED_OWNER_PERSISTENT"
    HUMAN_ASSISTED_SESSION = "HUMAN_ASSISTED_SESSION"


class InterpretedBrowserTask(BaseModel):
    """Structured execution requirements derived from a natural-language objective."""

    original_objective: str
    requested_outcome: str
    task_class: BrowserTaskClass
    target_urls: list[str] = Field(default_factory=list)
    target_domains: list[str] = Field(default_factory=list)
    required_information: list[str] = Field(default_factory=list)
    desired_application_state: str | None = None
    authentication_required: bool = False
    persistent_session_required: bool = False
    session_context_type: SessionContextType = SessionContextType.UNAUTHENTICATED_HTTP
    mutating: bool = False
    action_class: ActionClass = ActionClass.A1
    js_rendering_required: str = "AUTO_DETECT"  # "REQUIRED" | "NOT_REQUIRED" | "AUTO_DETECT"
    structured_extraction_required: bool = False
    structured_extraction_schema: dict[str, Any] = Field(default_factory=dict)
    crawling_required: bool = False
    endpoint_discovery_required: bool = False
    semantic_navigation_required: bool = False
    deterministic_interaction_required: bool = False
    file_upload_required: bool = False
    file_download_required: bool = False
    human_intervention_expected: bool = False
    authorisation_boundaries: dict[str, Any] = Field(default_factory=dict)
    evidence_requirements: list[str] = Field(default_factory=list)
    verification_criteria: dict[str, Any] = Field(default_factory=dict)
    interpretation_mode: str = "DETERMINISTIC_SEMANTIC_HYBRID"
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)
    policy_warnings: list[str] = Field(default_factory=list)
    blocked_reason: str | None = None


def _clean_url(raw: str) -> str:
    return raw.rstrip(".,;:!?")


class BrowserTaskInterpreter:
    """Converts natural-language browser objectives into validated execution contracts."""

    def __init__(self, policy: BrowserPolicyEngine | None = None) -> None:
        self.policy = policy or BrowserPolicyEngine()

    def interpret(
        self,
        objective: str,
        *,
        urls: list[str] | None = None,
        hints: dict[str, Any] | None = None,
        extraction_schema: dict[str, Any] | None = None,
    ) -> InterpretedBrowserTask:
        text = " ".join((objective or "").strip().split())
        if not text:
            raise ValueError("objective_required")
        lowered = text.lower()
        hints = dict(hints or {})

        # 1. Extract target URLs & domains
        found_urls: list[str] = []
        for candidate in (urls or []):
            u = _clean_url(str(candidate).strip())
            if u and u not in found_urls:
                found_urls.append(u)
        for match in _URL_RE.findall(text):
            u = _clean_url(match)
            if u not in found_urls:
                found_urls.append(u)

        domains: list[str] = []
        policy_warnings: list[str] = []
        blocked_reason: str | None = None
        for u in found_urls:
            parsed = urlparse(u)
            if parsed.scheme not in {"http", "https"}:
                blocked_reason = f"unsupported_url_scheme:{parsed.scheme or 'none'}"
                continue
            host = (parsed.hostname or "").lower().rstrip(".")
            if host in {"localhost"} or host.endswith((".localhost", ".local", ".internal")):
                blocked_reason = f"non_public_destination_forbidden:{host}"
                continue
            try:
                ip = ipaddress.ip_address(host)
                if not ip.is_global:
                    blocked_reason = f"non_public_destination_forbidden:{host}"
                    continue
            except ValueError:
                pass
            if host and host not in domains:
                domains.append(host)

        if not domains and not found_urls:
            for d in _DOMAIN_RE.findall(text):
                dl = d.lower().rstrip(".")
                if dl.endswith((".py", ".js", ".json", ".yaml", ".md", ".txt", ".sh")):
                    continue
                if dl not in domains:
                    domains.append(dl)
                    found_urls.append(f"https://{dl}/")

        # 2. Detect capability signals cleanly across task classes
        crawl_sig = bool(re.search(r"\b(crawl|multi-page|multipage|sitemap|all pages|across pages|spider)\b", lowered))
        recon_sig = bool(re.search(r"\b(endpoint|endpoints|discover paths|recon|surface|routes|api routes|katana)\b", lowered))
        js_sig = bool(re.search(r"\b(javascript|spa|react|angular|vue|render|dynamic|hydration|client-side)\b", lowered))
        semantic_sig = bool(re.search(r"\b(unfamiliar|semantic|stagehand|interpret interface|figure out|explore navigation|inspect (?:its |the )?controls|identify (?:its |the )?controls|list (?:its |the )?controls)\b", lowered))
        interact_sig = bool(re.search(r"\b(click|fill|submit|type|press|scroll|form|button|wizard|select)\b", lowered))
        upload_sig = bool(re.search(r"\b(upload|attach file|file chooser)\b", lowered))
        download_sig = bool(re.search(r"\b(download|export pdf|export csv|save file)\b", lowered))
        auth_sig = bool(re.search(
            r"\b(login|log in|sign in|authenticated|existing account|my account|owner browser|persistent session|portal|register .* company|company registration|cipz)\b",
            lowered,
        ))
        owner_session_sig = bool(re.search(
            r"\b(owner browser|owner session|persistent browser|existing account|already created|display :99|handover|captcha|2fa|otp|manual verification)\b",
            lowered,
        ))
        captcha_expected = bool(re.search(r"\b(captcha|human verification|manual auth|2fa|mfa)\b", lowered)) or "cipz" in lowered

        # Explicit hints override heuristics cleanly when validated
        if hints.get("requires_auth") is True:
            auth_sig = True
        if hints.get("persistent_session") is True:
            owner_session_sig = True
        if hints.get("crawling") is True:
            crawl_sig = True
        if hints.get("endpoint_discovery") is True:
            recon_sig = True

        # 3. Determine mutating vs read-only and ActionClass
        explicit_read_only = bool(re.search(
            r"\b(read-only|read only|inspect|discover|check|collect requirements|without submitting|do not submit|prepare)\b",
            lowered,
        ))
        mutate_sig = bool(re.search(
            r"\b(submit|create account|place order|pay|payment|checkout|delete|modify|update profile|send message|publish|register)\b",
            lowered,
        ))
        payment_sig = bool(re.search(r"\b(pay|payment|checkout|transfer funds|wire transfer|buy now)\b", lowered))

        mutating = bool(hints.get("mutating", mutate_sig and not explicit_read_only))
        if payment_sig and not explicit_read_only:
            action_class = ActionClass.A4
            blocked_reason = blocked_reason or "automated_payment_prohibited"
            policy_warnings.append("Payment or binding financial actions cannot be executed autonomously.")
        elif mutating:
            action_class = ActionClass.A3
        elif interact_sig or auth_sig or js_sig or semantic_sig:
            action_class = ActionClass.A2
        else:
            action_class = ActionClass.A1

        # Policy validation on target domains
        if mutating:
            for dom in domains:
                if dom not in self.policy.policy.admitted_domains:
                    policy_warnings.append(
                        f"Domain '{dom}' is not admitted for autonomous mutation; confining to read-only inspection or requiring owner authorization."
                    )
                    if not hints.get("require_mutation_strict"):
                        mutating = False
                        action_class = ActionClass.A2
                    else:
                        blocked_reason = blocked_reason or f"browser_mutation_domain_not_admitted:{dom}"

        # 4. Classify task_class & session context
        composite = sum(1 for flag in (recon_sig or crawl_sig, js_sig or interact_sig, auth_sig or owner_session_sig) if flag) >= 2
        if composite:
            task_class = BrowserTaskClass.MULTI_STAGE_COMPOSITE
        elif auth_sig or owner_session_sig:
            task_class = BrowserTaskClass.AUTHENTICATED_WORKFLOW
        elif recon_sig:
            task_class = BrowserTaskClass.ENDPOINT_DISCOVERY
        elif crawl_sig:
            task_class = BrowserTaskClass.MULTI_PAGE_RESEARCH
        elif semantic_sig:
            task_class = BrowserTaskClass.SEMANTIC_NAVIGATION
        elif interact_sig:
            task_class = BrowserTaskClass.DETERMINISTIC_INTERACTION
        elif js_sig:
            task_class = BrowserTaskClass.DYNAMIC_RENDERING
        else:
            task_class = BrowserTaskClass.PUBLIC_ACQUISITION

        if captcha_expected or hints.get("human_handover") is True:
            session_ctx = SessionContextType.AUTHORISED_OWNER_PERSISTENT
            persistent_session = True
            auth_sig = True
        elif owner_session_sig or auth_sig:
            session_ctx = SessionContextType.AUTHORISED_OWNER_PERSISTENT
            persistent_session = True
        elif interact_sig or semantic_sig:
            session_ctx = SessionContextType.ISOLATED_TEMP_BROWSER
            persistent_session = False
        elif js_sig:
            session_ctx = SessionContextType.PUBLIC_DYNAMIC_BROWSER
            persistent_session = False
        else:
            session_ctx = SessionContextType.UNAUTHENTICATED_HTTP
            persistent_session = False

        required_info: list[str] = []
        if re.search(r"\b(form|forms|login|registration|fields)\b", lowered):
            required_info.append("forms_and_input_schema")
        if re.search(r"\b(link|links|endpoint|endpoints|routes|navigation)\b", lowered):
            required_info.append("discovered_endpoints_and_links")
        if re.search(r"\b(requirement|requirements|checklist|steps|eligibility|status)\b", lowered):
            required_info.append("application_requirements_and_state")
        if re.search(r"\b(title|summary|extract|content|text)\b", lowered) or not required_info:
            required_info.append("page_title_and_structured_content")

        js_mode = "REQUIRED" if js_sig else ("NOT_REQUIRED" if (task_class == BrowserTaskClass.PUBLIC_ACQUISITION and not interact_sig) else "AUTO_DETECT")
        if hints.get("js_rendering") in {"REQUIRED", "NOT_REQUIRED", "AUTO_DETECT"}:
            js_mode = str(hints["js_rendering"])

        structured_req = bool(extraction_schema) or bool(re.search(r"\b(extract|schema|structured|json|table|list|requirements|forms)\b", lowered))

        return InterpretedBrowserTask(
            original_objective=objective,
            requested_outcome=text,
            task_class=task_class,
            target_urls=found_urls,
            target_domains=domains,
            required_information=required_info,
            desired_application_state=hints.get("desired_state"),
            authentication_required=auth_sig,
            persistent_session_required=persistent_session,
            session_context_type=session_ctx,
            mutating=mutating,
            action_class=action_class,
            js_rendering_required=js_mode,
            structured_extraction_required=structured_req,
            structured_extraction_schema=dict(extraction_schema or {}),
            crawling_required=crawl_sig,
            endpoint_discovery_required=recon_sig or composite,
            semantic_navigation_required=semantic_sig,
            deterministic_interaction_required=interact_sig or auth_sig,
            file_upload_required=upload_sig,
            file_download_required=download_sig,
            human_intervention_expected=captcha_expected or auth_sig,
            authorisation_boundaries={
                "max_action_class": action_class.value,
                "mutating_permitted": mutating,
                "public_and_authenticated_isolated": True,
                "captcha_bypass_forbidden": True,
                "payment_prohibited": True,
                "no_account_creation": bool("do not create" in lowered or "existing" in lowered or "cipz" in lowered),
                "no_binding_submission": bool("without" in lowered or explicit_read_only or "cipz" in lowered),
            },
            evidence_requirements=[
                "content_sha256_digest",
                "structured_execution_record",
                "independent_postcondition_verification",
                *(["owner_browser_screenshot_digest"] if persistent_session or interact_sig else []),
            ],
            verification_criteria={
                "require_http_200_or_dom": True,
                "require_non_empty_content": True,
                "require_domain_scope_match": True,
                "require_no_secret_leaks": True,
                "expected_url_substrings": domains,
            },
            policy_warnings=policy_warnings,
            blocked_reason=blocked_reason,
        )


__all__ = [
    "BrowserTaskClass",
    "BrowserTaskInterpreter",
    "InterpretedBrowserTask",
    "SessionContextType",
]
