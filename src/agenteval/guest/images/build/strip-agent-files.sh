#!/usr/bin/env bash
# Remove coding-agent files from a fetched repository (repo-base.Dockerfile, as the agent
# user) and print the inventory as JSON on stdout: [{"path", "kind", "action"}].
#
# - kind "settings": hooks, MCP servers, permission settings, agent plugins, and the
#   subagents, commands and skills whose frontmatter can grant permissions or tools
#   (permissionMode, allowed-tools, permission). Always removed: they would change what
#   the evaluated harness runs or may do.
# - kind "instructions": instruction files and folders (AGENTS.md, CLAUDE.md, .claude/,
#   ...). Kept with mode keep (they are part of the repository the agent works in),
#   removed with mode strip.
#
# Matches at any depth, ignoring case; .git is skipped.
# Usage: strip-agent-files.sh keep|strip <directory>
set -euo pipefail

mode=$1 dir=$2
case $mode in keep | strip) ;; *) echo "strip-agent-files: mode must be keep or strip" >&2; exit 1 ;; esac

settings=(
  .claude/settings.json .claude/settings.local.json .claude/hooks
  .claude/agents .claude/commands .claude/skills
  .mcp.json .cursor/mcp.json .cursor/hooks.json .vscode/mcp.json
  opencode.json opencode.jsonc
  .opencode/plugin .opencode/plugins .opencode/tool .opencode/tools
  .opencode/agent .opencode/agents .opencode/command .opencode/commands
  .gemini/settings.json .codex/config.toml
)
instructions=(
  AGENTS.md AGENT.md CLAUDE.md CLAUDE.local.md GEMINI.md
  .cursorrules .windsurfrules .clinerules
  .github/copilot-instructions.md .github/instructions
  .claude .cursor .opencode .gemini .codex .windsurf
)

# NUL-separated ./paths matching any pattern; matches are not
# descended into.
matches() {
  local expr=() p
  for p in "$@"; do expr+=(-o -ipath "*/$p"); done
  find . -path ./.git -prune -o \( "${expr[@]:1}" \) -prune -print0
}

cd "$dir"
records=()
while IFS= read -r -d '' path; do
  path=${path#./}
  rm -rf -- "$path"
  records+=("$path" settings stripped)
done < <(matches "${settings[@]}")
while IFS= read -r -d '' path; do
  path=${path#./}
  if [ "$mode" = strip ]; then
    rm -rf -- "$path"
    records+=("$path" instructions stripped)
  else
    records+=("$path" instructions kept)
  fi
done < <(matches "${instructions[@]}")

if [ ${#records[@]} -eq 0 ]; then
  echo "[]"
  exit 0
fi
printf '%s\0' "${records[@]}" | python3 -I -c '
import json, sys
f = sys.stdin.buffer.read().decode().split("\0")[:-1]
rows = [{"path": f[i], "kind": f[i + 1], "action": f[i + 2]} for i in range(0, len(f), 3)]
print(json.dumps(sorted(rows, key=lambda r: r["path"])))
'
