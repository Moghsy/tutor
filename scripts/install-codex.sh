#!/usr/bin/env bash
# Install tutor for Codex: the skill plus the tutor-store MCP server.
# Idempotent: re-running updates the skill and leaves an existing server entry alone.
# --code-tour also installs the optional tutor-code-tour add-on; --no-code-tour removes it.
set -euo pipefail

addon=""
for arg in "$@"; do
  case "$arg" in
    --code-tour) addon=install ;;
    --no-code-tour) addon=remove ;;
    *) echo "usage: $0 [--code-tour | --no-code-tour]" >&2; exit 2 ;;
  esac
done

root="$(cd "$(dirname "$0")/.." && pwd)"
codex_home="${CODEX_HOME:-$HOME/.codex}"
config="$codex_home/config.toml"

mkdir -p "$codex_home/skills/tutor"
cp "$root/skills/tutor/SKILL.md" "$codex_home/skills/tutor/SKILL.md"
echo "skill installed: $codex_home/skills/tutor/SKILL.md"

if [ "$addon" = install ]; then
  mkdir -p "$codex_home/skills/tutor-code-tour"
  cp "$root/plugins/tutor-code-tour/skills/tutor-code-tour/SKILL.md" "$codex_home/skills/tutor-code-tour/SKILL.md"
  echo "add-on installed: $codex_home/skills/tutor-code-tour/SKILL.md"
elif [ "$addon" = remove ]; then
  rm -rf "$codex_home/skills/tutor-code-tour"
  echo "add-on removed: $codex_home/skills/tutor-code-tour"
elif [ -f "$codex_home/skills/tutor-code-tour/SKILL.md" ]; then
  cp "$root/plugins/tutor-code-tour/skills/tutor-code-tour/SKILL.md" "$codex_home/skills/tutor-code-tour/SKILL.md"
  echo "add-on updated: $codex_home/skills/tutor-code-tour/SKILL.md"
fi

touch "$config"
if grep -q '^\[mcp_servers\.tutor-store\]' "$config"; then
  echo "tutor-store already in $config; left unchanged"
else
  cp "$config" "$config.bak-tutor"
  printf '\n[mcp_servers.tutor-store]\ncommand = "python3"\nargs = ["%s/server/tutor_store.py"]\n' "$root" >> "$config"
  echo "tutor-store added to $config (backup: $config.bak-tutor)"
fi
