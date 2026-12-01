# Repo task image: the repo base image with one task's base.patch applied, recompiled and
# sealed. Built by `agenteval repo build <repo> --task <id>` FROM the repo base image,
# from a context that environments/repo_images.py assembles from an allowlist:
# base.patch, solution.patch, hidden/, grade/ (commands, grader env, hidden paths),
# leak-ids.json, repo/recompile.sh and build/. Every step runs without network. Patches,
# hidden tests and leak identifiers are only bind-mounted into the steps that need them,
# never copied into a layer.
ARG PARENT_IMAGE=agenteval/ubuntu-24.04:latest
FROM ${PARENT_IMAGE} AS task
ARG RUNNER

USER agent
WORKDIR /workspace
RUN --network=none \
    --mount=type=bind,source=base.patch,target=/run/agenteval/base.patch \
    --mount=type=bind,source=build,target=/run/agenteval/build \
    --mount=type=bind,source=repo,target=/run/agenteval/repo \
    set -eu; \
    GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git apply --whitespace=nowarn \
      /run/agenteval/base.patch; \
    bash /run/agenteval/build/clean-outputs.sh "$RUNNER"; \
    bash /run/agenteval/repo/recompile.sh; \
    bash /run/agenteval/build/seal-workspace.sh /workspace > /tmp/agenteval-tree

USER root
RUN --network=none --mount=type=bind,source=build,target=/run/agenteval/build \
    set -eu; \
    opt=/opt/agenteval; \
    python3 -I /run/agenteval/build/sync_pristine.py /workspace "$opt/pristine-ws"; \
    rm -rf "$opt/pristine.git"; \
    git -c safe.directory='*' clone -q --bare --no-local --template= \
      --upload-pack="git -c safe.directory='*' upload-pack" /workspace "$opt/pristine.git"; \
    chmod -R go-w "$opt/pristine.git"; \
    python3 -I /run/agenteval/build/repo_json.py /etc/agenteval/repo.json \
      "$(cat /tmp/agenteval-tree)"; \
    rm -f /tmp/agenteval-tree; \
    echo "sealed tree: $(python3 -I -c 'import json; print(json.load(open("/etc/agenteval/repo.json"))["tree"])')"

# The reference solution and the hidden tests pass every grade command offline, as the
# grader user.
FROM task AS offline-proof
USER root
RUN --network=none --mount=type=bind,target=/run/agenteval/ctx \
    bash /run/agenteval/ctx/build/offline-proof.sh /run/agenteval/ctx /offline-proof.ok

# No leak identifier anywhere the agent user can read (hits that grade.leak_allow accepts
# inside a dependency cache are printed, not failures).
FROM task AS leak-check
USER agent
RUN --network=none \
    --mount=type=bind,source=leak-ids.json,target=/run/agenteval/leak-ids.json \
    --mount=type=bind,source=build/leak_scan.py,target=/run/agenteval/leak_scan.py \
    set -eu; \
    python3 -I /run/agenteval/leak_scan.py /run/agenteval/leak-ids.json > /tmp/leak-scan.json; \
    python3 -I -c 'import json, sys; r = json.load(open("/tmp/leak-scan.json")); \
a = r.get("allowed", []); \
print(json.dumps({**{k: r[k] for k in ("hits", "errors", "files")}, \
"allowed": r.get("allowed_counts", {}), "allowed_first": a[:5]})); \
sys.exit(1 if r["hits"] or r["errors"] else 0)'; \
    echo "leak check passed" > /tmp/leak-check.ok

FROM task
COPY --from=offline-proof --chown=0:0 --chmod=0644 /offline-proof.ok /etc/agenteval/offline-proof.ok
COPY --from=leak-check --chown=0:0 --chmod=0644 /tmp/leak-check.ok /etc/agenteval/leak-check.ok
USER root
