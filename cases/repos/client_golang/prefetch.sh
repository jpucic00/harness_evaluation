#!/usr/bin/env bash
# client_golang base image: runs in the workspace as the agent user with network on
# (proxy.golang.org). Download every module and warm the build and test caches, so tasks
# build and test offline.
set -euo pipefail
go mod download
go build ./...
go test -run '^$' ./...
