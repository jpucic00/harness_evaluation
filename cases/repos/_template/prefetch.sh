#!/usr/bin/env bash
# Runs in the workspace as the agent user while the base image is built, with network
# on. Download every dependency and warm the build, so tasks build and test offline.
set -euo pipefail
go mod download
go build ./...
go test -run '^$' ./...
