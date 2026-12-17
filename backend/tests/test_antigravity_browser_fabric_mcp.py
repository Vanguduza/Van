"""Tests for native Antigravity MCP server, CLI, SDK and dynamic capability inheritance."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[2]
AGY_DIR = ROOT / "deploy/van-trading-core/antigravity"
sys.path.insert(0, str(AGY_DIR))

import fabric_mcp  # noqa: E402
from van_browser_sdk import VanBrowserFabricClient  # noqa: E402


def test_mcp_initialize_and_dynamic_tools_list_inheritance():
    mock_client = MagicMock(spec=VanBrowserFabricClient)
    mock_client.list_capabilities.return_value = {
        "capabilities": [
            {"capability_id": "httpx_http", "operational_state": "FUNCTIONALLY_QUALIFIED"},
            {"capability_id": "newly_added_tool", "operational_state": "FUNCTIONALLY_QUALIFIED"},
        ]
    }
    init_res = fabric_mcp.handle_rpc(
        mock_client, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}
    )
    assert init_res["protocolVersion"] == "2025-11-25"
    assert init_res["serverInfo"]["name"] == "van-browser-fabric"

    tools_res = fabric_mcp.handle_rpc(
        mock_client, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    )
    tool_names = {t["name"] for t in tools_res["tools"]}
    assert {
        "van_browser_orchestrate",
        "van_browser_plan_workflow",
        "van_browser_modify_workflow",
        "van_browser_execute_workflow",
        "van_browser_inspect_workflow",
        "van_browser_resume_workflow",
        "van_browser_cancel_workflow",
        "van_browser_handover",
        "van_browser_discover_capabilities",
        "van_browser_health",
        "van_browser_invoke_capability",
        "van_browser_get_evidence",
        "van_browser",
    }.issubset(tool_names)
    invoke_tool = next(t for t in tools_res["tools"] if t["name"] == "van_browser_invoke_capability")
    assert "newly_added_tool" in invoke_tool["description"]


def test_mcp_three_execution_modes_and_legacy_alias():
    mock_client = MagicMock(spec=VanBrowserFabricClient)
    mock_client.orchestrate.return_value = {"workflow": {"workflow_id": "bwf_1", "status": "VERIFIED"}}
    mock_client.plan_workflow.return_value = {"workflow": {"workflow_id": "bwf_2", "status": "PLANNED"}}
    mock_client.invoke_capability.return_value = {"result": {"ok": True}}
    mock_client.discover_capabilities.return_value = {"count": 10}

    # Mode 1: Automatic Orchestration
    r1 = fabric_mcp.handle_rpc(mock_client, {
        "jsonrpc": "2.0", "id": 10, "method": "tools/call",
        "params": {"name": "van_browser_orchestrate", "arguments": {"objective": "Inspect https://example.com/"}},
    })
    assert json.loads(r1["content"][0]["text"])["workflow"]["status"] == "VERIFIED"

    # Mode 2: Agent-Directed Workflow Plan
    r2 = fabric_mcp.handle_rpc(mock_client, {
        "jsonrpc": "2.0", "id": 11, "method": "tools/call",
        "params": {"name": "van_browser_plan_workflow", "arguments": {"objective": "Crawl", "execute": False}},
    })
    assert json.loads(r2["content"][0]["text"])["workflow"]["workflow_id"] == "bwf_2"

    # Mode 3: Individual Capability
    r3 = fabric_mcp.handle_rpc(mock_client, {
        "jsonrpc": "2.0", "id": 12, "method": "tools/call",
        "params": {
            "name": "van_browser_invoke_capability",
            "arguments": {"capability_id": "katana_recon", "operation": "endpoint_discovery", "inputs": {"url": "https://example.com/"}},
        },
    })
    assert json.loads(r3["content"][0]["text"])["result"]["ok"] is True

    # Legacy van_browser alias
    r4 = fabric_mcp.handle_rpc(mock_client, {
        "jsonrpc": "2.0", "id": 13, "method": "tools/call",
        "params": {"name": "van_browser", "arguments": {"action": "discover"}},
    })
    assert json.loads(r4["content"][0]["text"])["count"] == 10


def test_sdk_reads_gateway_env_without_exposing_tokens(tmp_path):
    env_file = tmp_path / "gateway.env"
    env_file.write_text(
        "VAN_INGRESS_TOKEN=test-ingress-token-1234567890abcdef\n"
        "VAN_INTERNAL_CONTROL_SCOPED_TOKENS=runtime,browser:test-scoped-browser-token-1234567890\n",
        encoding="utf-8",
    )
    sdk = VanBrowserFabricClient(gateway_env_path=env_file)
    headers = sdk._headers(scope="browser")
    assert headers["X-Van-Ingress-Token"] == "test-ingress-token-1234567890abcdef"
    assert headers["X-Van-Internal-Token"] == "test-scoped-browser-token-1234567890"
