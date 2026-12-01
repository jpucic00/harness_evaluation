#!/usr/bin/env bash
# Delete build caches, test outputs and compiled artifacts before a task image
# recompiles (repo-task.Dockerfile, as the agent user, in the workspace, network off).
# They were built from the shared commit, which still has the fix the task's base.patch
# reverts, so leaving them would hand the agent the compiled reference.
# Usage: clean-outputs.sh go_json|junit
set -euo pipefail

case $1 in
  go_json)
    go clean -cache -testcache -fuzzcache
    ;;
  junit)
    find . -path ./.git -prune -o -type d -name target -prune -exec rm -rf {} +
    ;;
  *)
    echo "clean-outputs: unknown runner $1" >&2
    exit 1
    ;;
esac
