#!/usr/bin/env python3
"""Command-line interface for VAN Browser Fabric (/usr/local/bin/van-browser-fabric)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from van_browser_sdk import VanBrowserFabricClient  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="van-browser-fabric", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_orch = sub.add_parser("orchestrate", help="Auto-interpret, plan, execute & verify an objective")
    p_orch.add_argument("objective")
    p_orch.add_argument("--url", action="append", default=[])
    p_orch.add_argument("--capability", default=None)
    p_orch.add_argument("--hints", default="{}")

    p_int = sub.add_parser("interpret", help="Interpret an objective without executing")
    p_int.add_argument("objective")
    p_int.add_argument("--url", action="append", default=[])

    p_plan = sub.add_parser("plan", help="Plan a workflow")
    p_plan.add_argument("objective")
    p_plan.add_argument("--url", action="append", default=[])
    p_plan.add_argument("--execute", action="store_true")

    p_exec = sub.add_parser("execute", help="Execute a planned workflow")
    p_exec.add_argument("workflow_id")

    p_insp = sub.add_parser("inspect", help="Inspect a workflow")
    p_insp.add_argument("workflow_id")

    p_res = sub.add_parser("resume", help="Resume a workflow")
    p_res.add_argument("workflow_id")
    p_res.add_argument("--force-continue-readonly", action="store_true")

    p_can = sub.add_parser("cancel", help="Cancel a workflow")
    p_can.add_argument("workflow_id")

    p_hand = sub.add_parser("handover", help="Inspect human handover status")
    p_hand.add_argument("workflow_id")

    p_ev = sub.add_parser("evidence", help="Fetch workflow verification & execution record")
    p_ev.add_argument("workflow_id")

    p_disc = sub.add_parser("discover", help="Discover all registered capabilities & live states")
    p_disc.add_argument("--no-refresh", action="store_true")

    sub.add_parser("health", help="Inspect runtime health summary")
    sub.add_parser("templates", help="List reusable workflow intelligence patterns")

    p_inv = sub.add_parser("invoke", help="Invoke an individual capability directly")
    p_inv.add_argument("capability_id")
    p_inv.add_argument("operation")
    p_inv.add_argument("--inputs", default="{}")

    args = parser.parse_args(argv)
    client = VanBrowserFabricClient()
    out: dict[str, Any]
    if args.cmd == "orchestrate":
        out = client.orchestrate(
            args.objective,
            urls=args.url,
            hints=json.loads(args.hints),
            explicit_capability=args.capability,
        )
    elif args.cmd == "interpret":
        out = client.interpret(args.objective, urls=args.url)
    elif args.cmd == "plan":
        out = client.plan_workflow(args.objective, urls=args.url, execute=args.execute)
    elif args.cmd == "execute":
        out = client.execute_workflow(args.workflow_id)
    elif args.cmd == "inspect":
        out = client.inspect_workflow(args.workflow_id)
    elif args.cmd == "resume":
        out = client.resume_workflow(
            args.workflow_id, force_continue_readonly=args.force_continue_readonly
        )
    elif args.cmd == "cancel":
        out = client.cancel_workflow(args.workflow_id)
    elif args.cmd == "handover":
        out = client.handover_status(args.workflow_id)
    elif args.cmd == "evidence":
        out = client.get_evidence(args.workflow_id)
    elif args.cmd == "discover":
        out = client.discover_capabilities(refresh=not args.no_refresh)
    elif args.cmd == "health":
        out = client.health()
    elif args.cmd == "templates":
        out = client.list_templates()
    elif args.cmd == "invoke":
        out = client.invoke_capability(
            args.capability_id, operation=args.operation, inputs=json.loads(args.inputs)
        )
    else:
        raise SystemExit(2)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
