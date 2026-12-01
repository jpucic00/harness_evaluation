# Go toolchain image for repo task images. Built by `agenteval repo build` from a context
# that environments/repo_images.py assembles from an allowlist (never the repository
# root). FROM the local base image (`agenteval env build docker-ubuntu`), never pulled.
# Network: Ubuntu mirrors (build-essential, for `go test -race`) and dl.google.com (the
# Go tarball, sha256-checked against go.sha256).
ARG PARENT_IMAGE=agenteval/ubuntu-24.04:latest
FROM ${PARENT_IMAGE}
ARG PROVISION_SHA256
ARG GO_VERSION
ARG TARGETARCH

USER root
RUN --network=none grep -qF "\"provision_sha256\": \"${PROVISION_SHA256}\"" /etc/agenteval/image.json \
 || { echo "the base image comes from another provision.sh: rebuild it with" \
      "agenteval env build docker-ubuntu" >&2; exit 1; }
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/*
RUN --mount=type=bind,source=go.sha256,target=/run/agenteval/go.sha256 \
    set -eu; \
    file="go${GO_VERSION}.linux-${TARGETARCH}.tar.gz"; \
    awk -v f="$file" '$2 == f' /run/agenteval/go.sha256 > /tmp/go.sha256; \
    [ -s /tmp/go.sha256 ] || { echo "no pinned sha256 for $file in go.sha256" >&2; exit 1; }; \
    curl -fsSL --proto '=https' --tlsv1.2 -o "/tmp/$file" "https://dl.google.com/go/$file"; \
    (cd /tmp && sha256sum -c go.sha256); \
    tar -C /usr/local -xzf "/tmp/$file"; \
    rm -f "/tmp/$file" /tmp/go.sha256; \
    ln -s /usr/local/go/bin/go /usr/local/bin/go; \
    ln -s /usr/local/go/bin/gofmt /usr/local/bin/gofmt
# Offline defaults for every later step and every sample; only the prefetch step of the
# repo base image overrides them (PREFETCH_ENV).
RUN --network=none --mount=type=bind,source=go.env,target=/run/agenteval/go.env \
    install -m 0644 /run/agenteval/go.env /usr/local/go/go.env \
 && go version
