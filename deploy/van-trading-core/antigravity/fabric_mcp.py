#!/usr/bin/env python3
"""Native Antigravity MCP server for VAN Browser Fabric (JSON-RPC 2.0 over stdio).

Supports all three execution modes (Automatic Orchestration, Agent-Directed Workflow
Orchestration, and Individual Capability Invocation) plus dynamic capability inheritance
directly from VAN Gateway's Browser Fabric registry.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from van_browser_sdk import VanBrowserFabricClient, VanBrowserSdkError  # noqa: E402

PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
FALLBACK_CAPABILITIES = [
    "httpx_http",
    "scrapling_http",
    "scrapling_dynamic",
    "crawlee_crawl",
    "katana_recon",
    "playwright_deterministic",
    "browser_harness",
    "stagehand_semantic",
    "session_broker",
    "owner_persistent_browser",
]


def _live_capability_ids(client: VanBrowserFabricClient) -> tuple[list[str], str]:
    try:
        resp = client.list_capabilities(refresh=False)
        caps = resp.get("capabilities") or []
        ids = [str(c["capability_id"]) for c in caps if c.get("capability_id")]
        summary = ", ".join(
            f"{c['capability_id']}[{c.get('operational_state', 'UNKNOWN')}]"
            for c in caps
        )
        return (ids or list(FALLBACK_CAPABILITIES)), summary
    except Exception:
        return list(FALLBACK_CAPABILITIES), ", ".join(FALLBACK_CAPABILITIES)


def build_tools(client: VanBrowserFabricClient) -> list[dict[str, Any]]:
    cap_ids, summary = _live_capability_ids(client)
    return [
        {
            "name": "van_browser_orchestrate",
            "description": (
                "Mode 1 (Automatic Orchestration): Submit a natural-language browser objective and optional URLs/hints. "
                "VAN Browser Fabric automatically interprets requirements, checks live tool health, selects the optimal capabilities, "
                "generates and executes an adaptive workflow, preserves persistent owner sessions (:99) when authenticated/CAPTCHA handover is needed, "
                "verifies outcomes, and produces structured execution evidence."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["objective"],
                "additionalProperties": False,
                "properties": {
                    "objective": {"type": "string", "maxLength": 4000},
                    "urls": {"type": "array", "items": {"type": "string"}},
                    "hints": {"type": "object"},
                    "extraction_schema": {"type": "object"},
                    "explicit_capability": {"type": "string"},
                },
            },
        },
        {
            "name": "van_browser_interpret",
            "description": "Interpret a natural-language browser objective into structured execution requirements and ranked capability recommendations without executing yet.",
            "inputSchema": {
                "type": "object",
                "required": ["objective"],
                "additionalProperties": False,
                "properties": {
                    "objective": {"type": "string", "maxLength": 4000},
                    "urls": {"type": "array", "items": {"type": "string"}},
                    "hints": {"type": "object"},
                    "extraction_schema": {"type": "object"},
                },
            },
        },
        {
            "name": "van_browser_plan_workflow",
            "description": "Mode 2 (Agent-Directed): Plan (and optionally execute) an explicit or auto-generated Browser Fabric workflow.",
            "inputSchema": {
                "type": "object",
                "required": ["objective"],
                "additionalProperties": False,
                "properties": {
                    "objective": {"type": "string", "maxLength": 4000},
                    "urls": {"type": "array", "items": {"type": "string"}},
                    "hints": {"type": "object"},
                    "explicit_capability": {"type": "string"},
                    "steps": {"type": "array", "items": {"type": "object"}},
                    "execute": {"type": "boolean"},
                },
            },
        },
        {
            "name": "van_browser_modify_workflow",
            "description": "Mode 2 (Agent-Directed): Modify steps of an existing Browser Fabric workflow while preserving verified completed steps.",
            "inputSchema": {
                "type": "object",
                "required": ["workflow_id"],
                "additionalProperties": False,
                "properties": {
                    "workflow_id": {"type": "string"},
                    "steps": {"type": "array", "items": {"type": "object"}},
                    "add_steps": {"type": "array", "items": {"type": "object"}},
                    "reason": {"type": "string"},
                },
            },
        },
        {
            "name": "van_browser_execute_workflow",
            "description": "Mode 2: Execute a previously planned Browser Fabric workflow by workflow_id.",
            "inputSchema": {
                "type": "object",
                "required": ["workflow_id"],
                "additionalProperties": False,
                "properties": {"workflow_id": {"type": "string"}},
            },
        },
        {
            "name": "van_browser_inspect_workflow",
            "description": "Inspect the current state, steps, checkpoint, verification, and execution record of a Browser Fabric workflow.",
            "inputSchema": {
                "type": "object",
                "required": ["workflow_id"],
                "additionalProperties": False,
                "properties": {"workflow_id": {"type": "string"}},
            },
        },
        {
            "name": "van_browser_resume_workflow",
            "description": "Resume an interrupted or WAITING_FOR_HUMAN Browser Fabric workflow from its preserved checkpoint.",
            "inputSchema": {
                "type": "object",
                "required": ["workflow_id"],
                "additionalProperties": False,
                "properties": {
                    "workflow_id": {"type": "string"},
                    "force_continue_readonly": {"type": "boolean"},
                },
            },
        },
        {
            "name": "van_browser_cancel_workflow",
            "description": "Cancel a running or paused Browser Fabric workflow.",
            "inputSchema": {
                "type": "object",
                "required": ["workflow_id"],
                "additionalProperties": False,
                "properties": {
                    "workflow_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
        {
            "name": "van_browser_handover",
            "description": "Inspect human-assisted authentication/CAPTCHA handover status and :99 noVNC coordinates for a workflow.",
            "inputSchema": {
                "type": "object",
                "required": ["workflow_id"],
                "additionalProperties": False,
                "properties": {"workflow_id": {"type": "string"}},
            },
        },
        {
            "name": "van_browser_discover_capabilities",
            "description": (
                "Discover all registered Browser Fabric capabilities, their schemas, security boundaries, and live operational states. "
                f"Currently registered: {summary}"
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "refresh": {"type": "boolean"},
                    "requires_auth": {"type": "boolean"},
                    "mutating": {"type": "boolean"},
                    "target_domain": {"type": "string"},
                },
            },
        },
        {
            "name": "van_browser_health",
            "description": "Inspect live runtime health and functional qualification status of all Browser Fabric components.",
            "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        },
        {
            "name": "van_browser_invoke_capability",
            "description": (
                "Mode 3 (Individual Capability): Directly invoke any registered Browser Fabric capability by capability_id. "
                f"Live capabilities: {', '.join(cap_ids)}"
            ),
            "inputSchema": {
                "type": "object",
                "required": ["capability_id", "operation"],
                "additionalProperties": False,
                "properties": {
                    "capability_id": {"type": "string"},
                    "operation": {"type": "string"},
                    "inputs": {"type": "object"},
                    "workflow_id": {"type": "string"},
                },
            },
        },
        {
            "name": "van_browser_get_evidence",
            "description": "Retrieve verification verdict, step receipts, and full 15-field execution record for a workflow.",
            "inputSchema": {
                "type": "object",
                "required": ["workflow_id"],
                "additionalProperties": False,
                "properties": {"workflow_id": {"type": "string"}},
            },
        },
        {
            "name": "van_browser_templates",
            "description": "List verified reusable workflow intelligence patterns.",
            "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        },
        {
            "name": "van_browser",
            "description": (
                "Unified Browser Fabric entrypoint (backward-compatible action dispatcher): "
                "supports action=discover|plan|execute|inspect|resume|cancel|orchestrate|invoke|health|evidence."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "additionalProperties": False,
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "discover", "plan", "execute", "inspect", "resume", "cancel",
                            "orchestrate", "invoke", "health", "evidence",
                        ],
                    },
                    "objective": {"type": "string", "maxLength": 4000},
                    "url": {"type": "string"},
                    "urls": {"type": "array", "items": {"type": "string"}},
                    "capability": {"type": "string"},
                    "operation": {"type": "string"},
                    "inputs": {"type": "object"},
                    "task": {"type": "string"},
                    "workflow_id": {"type": "string"},
                },
            },
        },
    ]


def dispatch_tool(
    client: VanBrowserFabricClient, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    if name == "van_browser_orchestrate":
        return client.orchestrate(
            args["objective"],
            urls=args.get("urls"),
            hints=args.get("hints"),
            extraction_schema=args.get("extraction_schema"),
            explicit_capability=args.get("explicit_capability"),
        )
    if name == "van_browser_interpret":
        return client.interpret(
            args["objective"],
            urls=args.get("urls"),
            hints=args.get("hints"),
            extraction_schema=args.get("extraction_schema"),
        )
    if name == "van_browser_plan_workflow":
        return client.plan_workflow(
            args["objective"],
            urls=args.get("urls"),
            hints=args.get("hints"),
            explicit_capability=args.get("explicit_capability"),
            steps=args.get("steps"),
            execute=bool(args.get("execute", False)),
        )
    if name == "van_browser_modify_workflow":
        return client.modify_workflow(
            args["workflow_id"],
            steps=args.get("steps"),
            add_steps=args.get("add_steps"),
            reason=str(args.get("reason") or "agent_directed_modification"),
        )
    if name == "van_browser_execute_workflow":
        return client.execute_workflow(args["workflow_id"])
    if name == "van_browser_inspect_workflow":
        return client.inspect_workflow(args["workflow_id"])
    if name == "van_browser_resume_workflow":
        return client.resume_workflow(
            args["workflow_id"],
            force_continue_readonly=bool(args.get("force_continue_readonly", False)),
        )
    if name == "van_browser_cancel_workflow":
        return client.cancel_workflow(
            args["workflow_id"], reason=str(args.get("reason") or "caller_cancelled")
        )
    if name == "van_browser_handover":
        return client.handover_status(args["workflow_id"])
    if name == "van_browser_discover_capabilities":
        return client.discover_capabilities(
            refresh=bool(args.get("refresh", True)),
            requires_auth=args.get("requires_auth"),
            mutating=args.get("mutating"),
            target_domain=args.get("target_domain"),
        )
    if name == "van_browser_health":
        return client.health()
    if name == "van_browser_invoke_capability":
        return client.invoke_capability(
            args["capability_id"],
            operation=args["operation"],
            inputs=dict(args.get("inputs") or {}),
            workflow_id=args.get("workflow_id"),
        )
    if name == "van_browser_get_evidence":
        return client.get_evidence(args["workflow_id"])
    if name == "van_browser_templates":
        return client.list_templates()
    if name == "van_browser":
        action = args["action"]
        wid = args.get("workflow_id") or args.get("task") or ""
        urls = list(args.get("urls") or ([] if not args.get("url") else [args["url"]]))
        cap = args.get("capability")
        if cap == "auto":
            cap = None
        if action == "discover":
            return client.discover_capabilities(refresh=True)
        if action == "health":
            return client.health()
        if action == "plan":
            return client.plan_workflow(
                args.get("objective") or f"Inspect {urls[0] if urls else 'target'}",
                urls=urls,
                explicit_capability=cap,
                execute=False,
            )
        if action in {"execute", "orchestrate"}:
            if wid and not args.get("objective"):
                return client.execute_workflow(wid)
            return client.orchestrate(
                args.get("objective") or f"Execute browser assignment for {urls[0] if urls else 'target'}",
                urls=urls,
                explicit_capability=cap,
            )
        if action == "inspect":
            return client.inspect_workflow(wid)
        if action == "resume":
            return client.resume_workflow(wid)
        if action == "cancel":
            return client.cancel_workflow(wid)
        if action == "evidence":
            return client.get_evidence(wid)
        if action == "invoke":
            return client.invoke_capability(
                cap or "httpx_http",
                operation=str(args.get("operation") or "execute"),
                inputs=dict(args.get("inputs") or ({"url": urls[0]} if urls else {})),
            )
        raise ValueError(f"unsupported_action:{action}")
    raise ValueError(f"unknown_tool:{name}")


def handle_rpc(client: VanBrowserFabricClient, msg: dict[str, Any]) -> dict[str, Any]:
    method = msg["method"]
    params = msg.get("params") or {}
    if method == "initialize":
        v = params.get("protocolVersion")
        return {
            "protocolVersion": v if v in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": "van-browser-fabric", "version": "1.0.0"},
        }
    if method == "ping":
        return {}
    if method == "notifications/initialized":
        return {}
    if method == "tools/list":
        return {"tools": build_tools(client)}
    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ValueError("arguments must be an object")
        result = dispatch_tool(client, tool_name, arguments)
        return {"content": [{"type": "text", "text": json.dumps(result)}]}
    raise ValueError(f"unsupported_method:{method}")


def main() -> None:
    os.umask(0o077)
    client = VanBrowserFabricClient()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": None}
        try:
            msg = json.loads(line)
            if "id" not in msg:
                continue
            reply["id"] = msg["id"]
            reply["result"] = handle_rpc(client, msg)
        except VanBrowserSdkError as exc:
            reply["error"] = {"code": -32000, "message": f"{exc.code}: {exc.detail}"[:400]}
        except Exception as exc:
            reply["error"] = {"code": -32602, "message": str(exc)[:400]}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
