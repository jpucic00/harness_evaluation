#!/usr/bin/env bash
# client_golang task image: runs in the workspace as the agent user after the task's
# base.patch, network off, with empty Go caches. Rebuild everything, so the agent's
# first build and test run start warm.
set -euo pipefail
go build ./...
go test -run '^$' ./...
