#!/usr/bin/env bash
# Fetch one commit of a public repository into an empty directory, as the agent user,
# with network on (repo-base.Dockerfile). Only the files stay: the history is removed,
# and seal-workspace.sh later records them as the single sealed commit. The paths the
# commit tracks go to <tracked-list> (NUL-separated, outside the directory), so the seal
# keeps tracking those that .gitignore matches.
# Usage: fetch-source.sh <https upstream> <40-hex commit> <directory> <tracked-list>
set -euo pipefail

upstream=$1 commit=$2 dir=$3 list=$4
fail() { echo "fetch-source: $*" >&2; exit 1; }

[[ $upstream == https://* ]] || fail "upstream must be an https URL: $upstream"
[[ $commit =~ ^[0-9a-f]{40}$ ]] || fail "commit must be 40 hex characters: $commit"
[ -d "$dir" ] || fail "$dir is not a directory"
[ -z "$(ls -A "$dir")" ] || fail "$dir is not empty"

export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0
cd "$dir"
git init -q --template= .
git fetch -q --depth 1 --no-tags "$upstream" "$commit"
git -c advice.detachedHead=false checkout -q FETCH_HEAD
head=$(git rev-parse HEAD)
[ "$head" = "$commit" ] || fail "HEAD is $head, expected $commit"
[ ! -e .gitmodules ] || fail "submodules are not supported"
git ls-files -z > "$list"
rm -rf .git
echo "fetched $upstream at $commit"
