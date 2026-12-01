# Fixture task image for the repo suite (cases/capability/toy-01). Offline: built FROM
# the local agenteval/ubuntu-24.04 image (never pulled), with no network:
#   docker build --network none -t agenteval/repo-toy-task:test tests/data/repo-image
# It has what a real repo task image has: the sealed workspace (agent-owned, one commit),
# root-owned pristine.git and pristine-ws, /etc/agenteval/repo.json and the grader user.
FROM agenteval/ubuntu-24.04:latest

RUN useradd --system --home-dir /var/tmp/agenteval-grade --shell /usr/sbin/nologin grader \
 && install -d -m 0755 -o root -g root /var/tmp/agenteval-grade

COPY --chown=agent:agent toy/ /workspace/

USER agent
WORKDIR /workspace
RUN export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
      GIT_AUTHOR_DATE=2026-01-01T00:00:00Z GIT_COMMITTER_DATE=2026-01-01T00:00:00Z \
 && git init -q --template= -b main \
 && git add -A \
 && git -c user.name=agenteval -c user.email=agenteval@localhost -c commit.gpgsign=false \
      commit -q -m "Task snapshot"

USER root
RUN export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
 && git clone -q --bare --no-local --template= \
      --upload-pack="git -c safe.directory='*' upload-pack" /workspace /opt/agenteval/pristine.git \
 && cp -a /workspace /opt/agenteval/pristine-ws \
 && rm -rf /opt/agenteval/pristine-ws/.git \
 && chown -R root:root /opt/agenteval/pristine.git /opt/agenteval/pristine-ws \
 && tree=$(git -c safe.directory='*' -C /workspace rev-parse 'HEAD^{tree}') \
 && printf '{"tree": "%s", "toolchains": {"python": "3.12"}, "agent_files": []}\n' "$tree" \
      > /etc/agenteval/repo.json \
 && chmod 0644 /etc/agenteval/repo.json \
 && echo "sealed tree: $tree"
