#!/usr/bin/env bash
# Keycloak task image: runs in the workspace as the agent user after the task's
# base.patch, network off, with every target/ deleted. Rebuilds the base image's modules
# (with the task's code) and installs them into ~/.m2, so the agent's first build and
# `-pl <module> test` run start warm. Same module list as prefetch.sh.
set -euo pipefail

modules=common,core,server-spi,saml-core,crypto/default,crypto/elytron,model/storage-private,model/infinispan,services
./mvnw -o -B -pl "$modules" -am install -DskipTests
