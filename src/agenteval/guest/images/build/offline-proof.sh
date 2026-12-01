#!/usr/bin/env bash
# Prove that a task image grades offline (repo-task.Dockerfile stage offline-proof, as
# root, network off). It lays out the grading area as scorers/repo_grade.py does: a copy
# of pristine-ws owned by the grader user with the reference solution applied, the
# hidden tests root-owned in root-owned 1777 directories (the grader user can write next
# to them, as package tests do, but cannot rename or remove them), then runs every grade
# command (prepare, fail-to-pass, pass-to-pass) as the grader user with the grader
# environment. Each must exit 0 within LIMIT seconds, so a test that hangs offline fails
# the build instead of blocking it (a fixed limit: grade.timeout stays out of the build
# context, and the admission run checks it). The stage is discarded; only its marker
# file reaches the task image.
#
# Context directory: solution.patch, hidden/<repo path>, grade/commands (one
# shell-quoted command per line), grade/env (KEY=VALUE per line), grade/hidden (one
# repository path per line).
# Usage: offline-proof.sh <context directory> <marker file>
set -euo pipefail

ctx=$1 marker=$2
LIMIT=3600
grade=/var/tmp/agenteval-grade
ws=$grade/ws
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null

[ "$(stat -c '%U %a' "$grade")" = "root 755" ] || { echo "offline-proof: $grade is not root 0755" >&2; exit 1; }
rm -rf "${grade:?}"/*
cp -a --no-preserve=ownership /opt/agenteval/pristine-ws "$ws"
(cd "$ws" && git apply --whitespace=nowarn "$ctx/solution.patch")
mkdir -p "$grade/home" "$grade/gocache" "$grade/m2"
chown -R grader:grader "$ws" "$grade/home" "$grade/gocache" "$grade/m2"

while IFS= read -r rel; do
  [ -n "$rel" ] || continue
  rm -f -- "${ws:?}/$rel"
  install -D -o root -g root -m 0644 "$ctx/hidden/$rel" "$ws/$rel"
  dir=$(dirname "$rel")
  while [ "$dir" != . ]; do
    chown root:root "$ws/$dir" && chmod 1777 "$ws/$dir"
    dir=$(dirname "$dir")
  done
done < "$ctx/grade/hidden"
chown root:root "$ws" && chmod 1777 "$ws"

mapfile -t grader_env < "$ctx/grade/env"
path=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
status=0
while IFS= read -r line; do
  [ -n "$line" ] || continue
  eval "set -- $line"
  echo "offline-proof: $*"
  if ! (cd "$ws" && timeout --kill-after=10 "$LIMIT" \
        setpriv --reuid=grader --regid=grader --init-groups \
        env -i "PATH=$path" "${grader_env[@]}" "$@" > "$grade/output" 2>&1); then
    tail -c 4000 "$grade/output" >&2
    echo "offline-proof: failed: $*" >&2
    status=1
  fi
  pkill -KILL -u grader || true
done < "$ctx/grade/commands"
[ "$status" -eq 0 ] || exit 1

rm -rf "${grade:?}"/*
echo "offline proof passed" > "$marker"
