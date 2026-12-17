# VAN Browser Fabric — Unified Intelligent Orchestration & Native Antigravity Integration

## 1. Architecture Overview

VAN Browser Fabric is a unified, production-hardened browser orchestration package located in `backend/van_gateway/browser/` inside the canonical repository (`/home/ubuntu/work/van-browser-release-20261211`). It consolidates public acquisition, crawling, endpoint discovery, deterministic browser actuation, semantic observation, persistent owner-session management (`:99`), and native Antigravity integration under one authoritative gateway control plane (`van-gateway.service` on `127.0.0.1:8787`).

Core components:
- **Dynamic Capability Registry** (`capability_registry.py`): Auto-discovers built-in and custom registered browser capabilities, distinguishes *installed* / *configured* / *running* / *healthy* / *functionally qualified* / *degraded* / *unavailable* / *incompatible* / *not authorised* states, and projects runtime changes immediately to Antigravity.
- **Intelligent Task Interpreter** (`interpreter.py`): Parses natural-language objectives into typed `InterpretedBrowserTask` contracts (`task_class`, domains, auth/session requirements, JS rendering mode, mutating vs read-only `ActionClass`, evidence & verification criteria).
- **Capability Ranking & Session Intelligence** (`selector.py`): Ranks capabilities by suitability, live operational state, session compatibility, resource footprint (preferring lightweight HTTP before Chromium), historical telemetry, and security boundaries.
- **Dynamic Workflow Engine & Failure Recovery** (`workflow_engine.py`): Generates multi-tool DAG workflows, executes sequential & bounded-parallel steps (`Semaphore(2)`), checkpoints every step in SQLite (`browser_workflows`, `browser_workflow_receipts`), prevents duplicate mutating actions via `idempotency_key`, classifies failures across all 15 categories, adapts mid-run (e.g., HTTP -> dynamic Chromium on JS-shell detection, Stagehand fallback to deterministic harness, `WAITING_FOR_HUMAN` handover on CAPTCHA/auth walls), independently verifies outcomes, and persists sanitized `WorkflowIntelligenceStore` patterns (`browser_workflow_patterns`).
- **Unified Invocation API** (`orchestration_api.py`): Typed, versioned (`1.0`) endpoints under `/v1/browser/capabilities/*` and `/v1/browser/orchestration/*`.

## 2. Installed & Registered Browser Capabilities

| Capability ID | Tool & Version | Endpoint / Interface | Session Contexts | Operational Isolation |
|---|---|---|---|---|
| `httpx_http` | HTTPX `0.28.1` | `ScopedHttpxAdapter.fetch` | `UNAUTHENTICATED_HTTP` | Public DNS/IP only, 512 KiB cap, no cookies |
| `scrapling_http` | Scrapling `0.4.15` | `127.0.0.1:9143/fetch/http` | `UNAUTHENTICATED_HTTP` | `van-acquisition` UID, `IPAddressDeny`, no profile |
| `scrapling_dynamic` | Scrapling `0.4.15` + Chromium `1243` | `127.0.0.1:9143/fetch/browser` | `PUBLIC_DYNAMIC_BROWSER` | Sandboxed userns Chromium (`van-acquisition`), ephemeral public context |
| `crawlee_crawl` | Crawlee `1.10.2` | `127.0.0.1:9143/crawl/crawlee` | `UNAUTHENTICATED_HTTP` | Bounded crawl (`max_pages`, `max_depth`, single slot) |
| `katana_recon` | Katana `1.4.0` | `127.0.0.1:9143/recon/katana` | `UNAUTHENTICATED_HTTP` | Scoped public recon (`-fs rdn`, `-e private-ips`) |
| `playwright_deterministic` | Playwright `1.63.0` + Chromium `1243` | `127.0.0.1:9141` | `PUBLIC_DYNAMIC_BROWSER`, `ISOLATED_TEMP_BROWSER`, `TASK_PERSISTENT_PROFILE` | `van-browser` UID, HMAC lease fence |
| `browser_harness` | Browser Harness `0.1.13` | `https://10.77.0.2:9443/harness` (mTLS) / `127.0.0.1:9141` | `PUBLIC_DYNAMIC_BROWSER`, `ISOLATED_TEMP_BROWSER`, `TASK_PERSISTENT_PROFILE` | Production actuator mode, HMAC fence + effect MAC, network write guard |
| `stagehand_semantic` | Stagehand `4.1.0` | `https://10.77.0.2:9443/stagehand` (mTLS) / `127.0.0.1:9140` | `PUBLIC_DYNAMIC_BROWSER`, `TASK_PERSISTENT_PROFILE` | Gated by `evaluate_production_gates()` + gateway model key (`NOT_AUTHORISED` while gates/key absent) |
| `session_broker` | `BrowserSessionBroker` | Native SQLite broker | All session contexts | Exclusive profile leases, generation fencing, `secretref://` indirection |
| `owner_persistent_browser` | Persistent Owner Chromium `:99` | `127.0.0.1:9144` -> CDP `9225` (Gluetun VPN NS) | `AUTHORISED_OWNER_PERSISTENT`, `HUMAN_ASSISTED_SESSION` | Dedicated task tabs only; existing `muse.ai` owner tabs preserved untouched; private noVNC `:99` handover |

## 3. Native Antigravity Integration (Three Execution Modes)

Antigravity (`agy`) connects directly to VAN Browser Fabric via the `van-fabric` Stdio MCP server (`/usr/bin/python3 -I /opt/van-browser-agent/fabric_public.py`), CLI (`/usr/local/bin/van-browser-fabric`), SDK (`/opt/van-browser-agent/van_browser_sdk.py`), and workspace skills/rules (`/home/ubuntu/.agents/skills/van-browser-fabric/SKILL.md`, `/home/ubuntu/.agents/rules/van-browser-fabric.md`).

1. **Mode 1 — Automatic Orchestration**: Call `van_browser_orchestrate(objective=..., urls=[...])` (or `van-browser-fabric orchestrate "..." --url ...`). Browser Fabric automatically interprets the objective, ranks healthy tools, plans and executes the workflow, adapts on JS/failures/auth, verifies outcomes, and returns structured evidence.
2. **Mode 2 — Agent-Directed Orchestration**: Use `van_browser_interpret`, `van_browser_plan_workflow`, `van_browser_modify_workflow`, `van_browser_execute_workflow`, `van_browser_inspect_workflow`, `van_browser_resume_workflow`, `van_browser_cancel_workflow`, `van_browser_handover`, and `van_browser_get_evidence`.
3. **Mode 3 — Individual Capability Invocation**: Call `van_browser_invoke_capability(capability_id=..., operation=..., inputs={...})`.

## 4. Capability Discovery, Registration & Adding Future Tools

- Discover live states: `GET /v1/browser/capabilities` or `POST /v1/browser/capabilities/discover` (or MCP `van_browser_discover_capabilities`).
- Register a new tool without changing core orchestration code: `POST /v1/browser/capabilities/register` with a `BrowserCapabilityManifest` (and loopback `custom_endpoint` if external). On the next `tools/list` or discovery call, Antigravity inherits the new capability automatically.
- Runtime health vs functional qualification: Only capabilities with BOTH live `/health` passing AND recorded functional canary evidence in `ExternalRuntimeRegistry` (`runtime_meta`) reach `FUNCTIONALLY_QUALIFIED`.

## 5. Session Management & Persistent Owner Browser (`:99`)

- Public acquisition workers (`van-acquisition`) are strictly isolated from `/var/lib/van-trading/browser/profiles` and `/var/lib/meta-muse-owner/profile`.
- Display `:99` (`meta-muse-owner-browser.service`, CDP `127.0.0.1:9225` inside `dial-browser-gluetun`) is bridged onto loopback `127.0.0.1:9144` via socket-activated `vati-owner-browser.socket` + `vati-owner-browser.service`.
- The separate Muse worker browser on `:91` (CDP `17922`) is explicitly refused.
- Pre-existing owner tabs (e.g., `https://muse.ai/`) are never altered or closed.
- When CAPTCHA or login walls are encountered, the workflow enters `WAITING_FOR_HUMAN`, retains its dedicated `:99` tab and SQLite checkpoint, provides private noVNC endpoints (`https://100.73.186.99:17983`, `http://10.66.66.1:6085`), and resumes via `van_browser_resume_workflow` once the owner completes verification.

## 6. Security Boundaries & Resource Management

- **SSRF & Scope**: Public DNS validation rejects loopback, RFC1918, link-local, CGNAT, ULA, and literal IPs before HTTP/browser egress and across redirects.
- **Prompt Injection & Secret Redaction**: Webpage text is untrusted external data (`BrowserPolicyEngine.assess_injection` + `assert_no_secrets`). `owner_browser_service.mjs` refuses password/OTP field fills and never exposes cookies or storage tokens.
- **No CAPTCHA Bypass & No Autonomous Payments**: `ActionClass.A4`/`A5` and payment keywords are hard-blocked (`BLOCKED_POLICY`); CAPTCHAs trigger `WAITING_FOR_HUMAN` handover.
- **Resource Efficiency**: Reuses existing Chromium 1243 across `vati-browser-harness` and `vati-web-acquisition` via narrow read-only ACLs (`u:van-acquisition:rX /opt/van-browser-runtime/browsers`), bounds workflow concurrency (`Semaphore(2)`), and enforces systemd `MemoryMax` / `TasksMax` limits.

## 7. Deployment, Verification, Rollback & Backup

- **Deploy Gateway**:
  ```bash
  cd /home/ubuntu/work/van-browser-release-20261211
  VAN_EXPECTED_REPOSITORY_SHA="$(git rev-parse HEAD)" bash tools/runtime/install_van_gateway_service.sh
  VAN_EXPECTED_REPOSITORY_SHA="$(git rev-parse HEAD)" bash tools/runtime/qualify_gateway_host.sh
  ```
- **Deploy Antigravity Integration**:
  ```bash
  sudo -n bash deploy/van-trading-core/antigravity/install-antigravity-browser-fabric.sh
  ```
- **Rollback**: `install_van_gateway_service.sh` preserves the prior runtime at `/home/ubuntu/.local/share/van/runtime.previous`. Restoring it and running `systemctl --user restart van-gateway.service` reverts gateway code immediately without losing SQLite state (`/home/ubuntu/.local/share/van/van_gateway.sqlite3`).
- **Backup & Recovery**: Back up `/home/ubuntu/.local/share/van/van_gateway.sqlite3` (using `sqlite3 .backup`) and `/home/ubuntu/.config/van/` + `/opt/van-trading/config/` prior to host migrations.
- **Troubleshooting**: Inspect `journalctl --user -u van-gateway.service -n 50`, `sudo -n journalctl -u vati-web-acquisition.service -u vati-owner-browser.service -u vati-browser-harness.service -n 50`, and `curl -sS http://127.0.0.1:9143/health http://127.0.0.1:9144/health http://127.0.0.1:9141/health`.
