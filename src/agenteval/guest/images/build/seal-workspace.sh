#!/usr/bin/env bash
# Seal a workspace as one history-less commit (repo-base.Dockerfile and
# repo-task.Dockerfile, as the agent user): any existing .git is replaced by a new
# repository with no remotes, hooks or templates and a single commit with a fixed
# identity and fixed dates, so the same files always give the same commit. Prints the
# commit's tree hash.
#
# Ignored files (.gitignore) stay in the directory, untracked, except the paths upstream
# tracks: those in <tracked-list> (NUL-separated, from fetch-source.sh) or, without one,
# those the existing .git tracks. They stay tracked even when .gitignore matches them;
# listed paths that no longer exist (strip-agent-files.sh, base.patch) are skipped.
# Usage: seal-workspace.sh <directory> [tracked-list]
set -euo pipefail

dir=$1 list=${2:-}
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export GIT_AUTHOR_NAME=agenteval GIT_AUTHOR_EMAIL=agenteval@localhost
export GIT_COMMITTER_NAME=agenteval GIT_COMMITTER_EMAIL=agenteval@localhost
export GIT_AUTHOR_DATE=2026-01-01T00:00:00Z GIT_COMMITTER_DATE=2026-01-01T00:00:00Z

tracked=$(mktemp) existing=$(mktemp)
trap 'rm -f "$tracked" "$existing"' EXIT
if [ -n "$list" ]; then
  cat -- "$list" > "$tracked"
fi
cd "$dir"
if [ -z "$list" ] && [ -d .git ]; then
  git ls-files -z > "$tracked"
fi
while IFS= read -r -d '' path; do
  if [ -e "$path" ] || [ -L "$path" ]; then printf '%s\0' "$path"; fi
done < "$tracked" > "$existing"

rm -rf .git
git init -q --template= -b main
if [ -s "$existing" ]; then
  git --literal-pathspecs -c core.autocrlf=false add -f \
    --pathspec-from-file="$existing" --pathspec-file-nul
fi
git -c core.autocrlf=false add -A
git -c commit.gpgsign=false -c core.hooksPath=/dev/null commit -q --no-verify -m "Task snapshot"
git rev-parse 'HEAD^{tree}'
