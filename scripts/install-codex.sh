#!/usr/bin/env bash
# Install tutor for Codex: the skill plus the tutor-store MCP server.
# Idempotent: re-running updates the skill and leaves an existing server entry alone.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
codex_home="${CODEX_HOME:-$HOME/.codex}"
config="$codex_home/config.toml"

mkdir -p "$codex_home/skills/tutor"
cp "$root/skills/tutor/SKILL.md" "$codex_home/skills/tutor/SKILL.md"
echo "skill installed: $codex_home/skills/tutor/SKILL.md"

touch "$config"
if grep -q '^\[mcp_servers\.tutor-store\]' "$config"; then
  echo "tutor-store already in $config; left unchanged"
else
  cp "$config" "$config.bak-tutor"
  printf '\n[mcp_servers.tutor-store]\ncommand = "python3"\nargs = ["%s/server/tutor_store.py"]\n' "$root" >> "$config"
  echo "tutor-store added to $config (backup: $config.bak-tutor)"
fi
