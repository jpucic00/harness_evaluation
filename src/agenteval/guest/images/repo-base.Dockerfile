# Repo base image: one repository at its shared commit, dependencies prefetched, sealed.
# Built by `agenteval repo build <repo>` FROM the toolchain image, from a context that
# environments/repo_images.py assembles from an allowlist (never the repository root):
# build/ (the scripts next to this file) and repo/ (cases/repos/<repo>/ prefetch script).
# Only the fetch and prefetch steps have network (github.com and the package registry).
ARG PARENT_IMAGE=agenteval/ubuntu-24.04:latest
FROM ${PARENT_IMAGE}
ARG UPSTREAM
ARG COMMIT
ARG AGENT_FILES=keep
ARG TOOLCHAINS={}
ARG PREFETCH_ENV=

USER root
RUN --network=none useradd --system --home-dir /var/tmp/agenteval-grade --no-create-home \
      --shell /usr/sbin/nologin grader \
 && install -d -m 0755 -o root -g root /var/tmp/agenteval-grade

USER agent
WORKDIR /workspace
RUN --mount=type=bind,source=build,target=/run/agenteval/build \
    bash /run/agenteval/build/fetch-source.sh "$UPSTREAM" "$COMMIT" /workspace \
      /tmp/agenteval-tracked \
 && bash /run/agenteval/build/strip-agent-files.sh "$AGENT_FILES" /workspace \
      > /tmp/agenteval-agent-files.json
# The repository's own build code runs here, with network (see docs/setup.md).
RUN --mount=type=bind,source=repo,target=/run/agenteval/repo \
    env $PREFETCH_ENV bash /run/agenteval/repo/prefetch.sh
RUN --network=none --mount=type=bind,source=build,target=/run/agenteval/build \
    bash /run/agenteval/build/seal-workspace.sh /workspace /tmp/agenteval-tracked \
      > /tmp/agenteval-tree

# Root-owned copies for grading: the sealed commit, the prebuilt workspace and the
# module/dependency caches. Copied as root, so no chown is needed.
USER root
RUN --network=none --mount=type=bind,source=build,target=/run/agenteval/build \
    set -eu; \
    opt=/opt/agenteval; \
    install -d -m 0755 "$opt"; \
    git -c safe.directory='*' clone -q --bare --no-local --template= \
      --upload-pack="git -c safe.directory='*' upload-pack" /workspace "$opt/pristine.git"; \
    cp -a --no-preserve=ownership /workspace "$opt/pristine-ws"; \
    rm -rf "$opt/pristine-ws/.git"; \
    if [ -d /home/agent/go/pkg/mod ]; then \
      cp -a --no-preserve=ownership /home/agent/go/pkg/mod "$opt/gomodcache"; fi; \
    if [ -d /home/agent/.m2/repository ]; then \
      cp -a --no-preserve=ownership /home/agent/.m2/repository "$opt/m2-seed"; fi; \
    chmod -R go-w "$opt"; \
    python3 -I /run/agenteval/build/repo_json.py /etc/agenteval/repo.json \
      "$(cat /tmp/agenteval-tree)" "$TOOLCHAINS" /tmp/agenteval-agent-files.json; \
    rm -f /tmp/agenteval-tree /tmp/agenteval-agent-files.json /tmp/agenteval-tracked
