#!/usr/bin/env bash
set -euo pipefail

[[ "$(id -u)" == "0" ]] || { echo "run as root (e.g. sudo -n bash ...)" >&2; exit 40; }

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$HERE/../../.." && pwd)"
AGENT_DIR=/opt/van-browser-agent
OWNER_USER="${VAN_ANTIGRAVITY_USER:-ubuntu}"
OWNER_HOME="$(eval echo "~${OWNER_USER}")"

install -d -o root -g root -m 0755 "$AGENT_DIR"
install -o root -g root -m 0644 "$HERE/van_browser_sdk.py" "$AGENT_DIR/van_browser_sdk.py"
install -o root -g root -m 0755 "$HERE/fabric_mcp.py" "$AGENT_DIR/fabric_mcp.py"
# Keep canonical MCP entrypoint /opt/van-browser-agent/fabric_public.py bound to the full unified MCP server.
install -o root -g root -m 0755 "$HERE/fabric_mcp.py" "$AGENT_DIR/fabric_public.py"
install -o root -g root -m 0755 "$HERE/van_browser_cli.py" "$AGENT_DIR/van_browser_cli.py"

cat > /usr/local/bin/van-browser-fabric <<'WRAPPER'
#!/usr/bin/env bash
exec /usr/bin/python3 -I /opt/van-browser-agent/van_browser_cli.py "$@"
WRAPPER
chmod 0755 /usr/local/bin/van-browser-fabric

# Install Antigravity workspace skill and rule under the owner home workspace (/home/ubuntu/.agents)
install -d -o "$OWNER_USER" -g "$OWNER_USER" -m 0755 \
  "$OWNER_HOME/.agents/skills/van-browser-fabric" \
  "$OWNER_HOME/.agents/rules"

install -o "$OWNER_USER" -g "$OWNER_USER" -m 0644 \
  "$REPO_ROOT/.agents/skills/van-browser-fabric/SKILL.md" \
  "$OWNER_HOME/.agents/skills/van-browser-fabric/SKILL.md"

install -o "$OWNER_USER" -g "$OWNER_USER" -m 0644 \
  "$REPO_ROOT/.agents/rules/van-browser-fabric.md" \
  "$OWNER_HOME/.agents/rules/van-browser-fabric.md"

# Ensure MCP tool schema cache stays consistent if van-fabric MCP entry is already active in ~/.gemini/config/mcp_config.json
echo "ANTIGRAVITY_BROWSER_FABRIC_INSTALLED"
