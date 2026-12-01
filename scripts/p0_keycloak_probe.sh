#!/usr/bin/env bash
# M6 step 0 (P0): can the Keycloak `services` reactor build inside a repo sample's memory
# limit? Not shipped as a test; results go to docs/plans/wave1-progress/M6-P0.md.
#
# 1. Builds agenteval/p0-keycloak:<commit12> FROM the JVM toolchain image (network on:
#    github.com and Maven Central): the commit fetched and sealed with the image build
#    scripts, then `./mvnw -B -pl services -am install -DskipTests` with the toolchain's
#    offline default skipped (MAVEN_SKIP_RC=1), so ~/.m2 holds every dependency.
# 2. Per run, a container with the docker-ubuntu-repo limits (memory = memory-swap,
#    3 CPUs, 4096 pids, network none) deletes every target/ and the reactor's own
#    org/keycloak artifacts and runs the same build offline. Prints the exit code, the
#    wall time, cgroup memory.peak (includes page cache), the sampled peak of anon memory
#    (memory.stat), memory.events oom/oom_kill, pids.peak and the reactor size.
# 3. Static checks on the image: wrapper Maven version, reactor members (js/, themes,
#    frontend-maven-plugin), remote repositories used, build-cache extension state,
#    maven.repo.local.tail (fresh local repo over the prefetched one, offline), the reactor
#    of each K-task module, monitor snapshot/check time and `git add -A` time.
#
# Usage: scripts/p0_keycloak_probe.sh build <toolchain-tag> <commit>
#        scripts/p0_keycloak_probe.sh run <memory> [label]      (e.g. run 6g run1)
#        scripts/p0_keycloak_probe.sh grader <memory>           (system Maven + tail)
#        scripts/p0_keycloak_probe.sh static
#        scripts/p0_keycloak_probe.sh timing
#        scripts/p0_keycloak_probe.sh services <task-image> <memory>
#          (in a Keycloak task image, as `grader` in the grading shape: prepare
#          `-pl services -am install -DskipTests`, then the whole `-pl services test`;
#          wall time, memory.peak, sampled anon peak and surefire totals per step)
# Every container is removed afterwards (--rm); only the agenteval/p0-keycloak tag stays.
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
build_dir=$here/src/agenteval/guest/images/build
monitor=$here/src/agenteval/guest/scripts/monitor.py
image_file=${P0_IMAGE_FILE:-$here/.agenteval/p0-keycloak-image}
CPUS=${P0_CPUS:-3}
PIDS=${P0_PIDS:-4096}
MODULES=${P0_MODULES:-services}

image() {
  [ -s "$image_file" ] || { echo "p0: no probe image; run: $0 build <toolchain> <commit>" >&2; exit 1; }
  cat "$image_file"
}

limited() { # <memory> <user> <script>
  docker run --rm --pull never --network none --memory "$1" --memory-swap "$1" \
    --cpus "$CPUS" --pids-limit "$PIDS" --user "$2" "$(image)" bash -c "$3"
}

cmd=${1:-}
case $cmd in
build)
  toolchain=$2 commit=$3
  tag="agenteval/p0-keycloak:${commit:0:12}"
  ctx=$(mktemp -d)
  trap 'rm -rf "$ctx"' EXIT
  cp -R "$build_dir" "$ctx/build"
  cat > "$ctx/Dockerfile" <<EOF
FROM $toolchain
USER agent
WORKDIR /workspace
RUN --mount=type=bind,source=build,target=/run/agenteval/build \\
    bash /run/agenteval/build/fetch-source.sh https://github.com/keycloak/keycloak.git $commit \\
      /workspace /tmp/tracked \\
 && bash /run/agenteval/build/seal-workspace.sh /workspace /tmp/tracked
RUN MAVEN_SKIP_RC=1 ./mvnw -v > /home/agent/p0-wrapper-version.txt 2>&1 \\
 && cat /home/agent/p0-wrapper-version.txt
RUN start=\$(date +%s); \\
    MAVEN_SKIP_RC=1 ./mvnw -B -pl $MODULES -am install -DskipTests > /home/agent/p0-prefetch.log 2>&1; \\
    rc=\$?; grep -E 'Reactor Build Order|BUILD|ERROR' /home/agent/p0-prefetch.log | head -20; \\
    echo "prefetch wall \$((\$(date +%s) - start)) s" | tee -a /home/agent/p0-prefetch.log; exit \$rc
EOF
  docker build --tag "$tag" "$ctx"
  mkdir -p "$(dirname "$image_file")"
  echo "$tag" > "$image_file"
  ;;
run)
  mem=$2 label=${3:-run}
  limited "$mem" agent '
set -u
cd /workspace
find . -path ./.git -prune -o -type d -name target -prune -exec rm -rf {} +
rm -rf ~/.m2/repository/org/keycloak
cg=/sys/fs/cgroup
anon_max=0
( while sleep 1; do
    a=$(awk "\$1==\"anon\"{print \$2}" $cg/memory.stat)
    [ "$a" -gt "$anon_max" ] && anon_max=$a && echo "$anon_max" > /tmp/anon.max
  done ) &
sampler=$!
start=$(date +%s.%N)
./mvnw -o -B -pl '"$MODULES"' -am install -DskipTests > /tmp/build.log 2>&1
rc=$?
end=$(date +%s.%N)
kill $sampler 2>/dev/null
grep -E "BUILD|Reactor Summary" /tmp/build.log | head -3
grep -E "OutOfMemory|Killed" /tmp/build.log | head -3
echo "result label='"$label"' mem='"$mem"' rc=$rc wall_s=$(awk "BEGIN{print $end - $start}")" \
  "memory_peak=$(cat $cg/memory.peak) anon_peak=$(cat /tmp/anon.max 2>/dev/null || echo 0)" \
  "pids_peak=$(cat $cg/pids.peak 2>/dev/null || echo n/a)" \
  "events=\"$(tr "\n" " " < $cg/memory.events)\"" \
  "reactor=$(grep -c "^\[INFO\] Building .* \[[0-9]*/[0-9]*\]$" /tmp/build.log)"
'
  ;;
grader)
  mem=$2
  limited "$mem" agent '
set -u
cd /workspace
find . -path ./.git -prune -o -type d -name target -prune -exec rm -rf {} +
seed=$HOME/.m2/repository
rm -rf "$seed/org/keycloak"
echo "--- without the tail (fresh local repository, offline): expected to fail"
/opt/maven/bin/mvn -o -B -s /etc/agenteval/grader-settings.xml -Dmaven.repo.local=/tmp/m2-empty \
  -pl common validate > /tmp/notail.log 2>&1; echo "rc=$?"; grep -m2 -E "ERROR" /tmp/notail.log
echo "--- system Maven, fresh local repository over the prefetched one as tail"
start=$(date +%s.%N)
/opt/maven/bin/mvn -o -B -s /etc/agenteval/grader-settings.xml -Dmaven.repo.local=/tmp/m2 \
  -Dmaven.repo.local.tail="$seed" -pl '"$MODULES"' -am install -DskipTests > /tmp/g.log 2>&1
rc=$?
end=$(date +%s.%N)
grep -E "BUILD|ERROR" /tmp/g.log | head -5
echo "grader rc=$rc wall_s=$(awk "BEGIN{print $end - $start}") memory_peak=$(cat /sys/fs/cgroup/memory.peak)" \
  "local_repo_files=$(find /tmp/m2 -type f | wc -l) local_repo_du=$(du -sh /tmp/m2 | cut -f1)" \
  "keycloak_artifacts=$(find /tmp/m2/org/keycloak -name "*.jar" 2>/dev/null | wc -l)" \
  "non_keycloak_in_local=$(find /tmp/m2 -name "*.jar" -not -path "*/org/keycloak/*" | wc -l)"
'
  ;;
static)
  docker run --rm --pull never --network none --user agent "$(image)" bash -c '
set -u
cd /workspace
echo "--- wrapper"; cat ~/p0-wrapper-version.txt | head -3
grep -E "^distributionUrl" .mvn/wrapper/maven-wrapper.properties
echo "--- prefetch"; grep -E "prefetch wall|BUILD" ~/p0-prefetch.log
echo "--- reactor of the prefetch ($(grep -c "^\[INFO\] Building .* \[[0-9]*/[0-9]*\]$" ~/p0-prefetch.log) projects)"
awk "/Reactor Build Order/{on=1; next} on && /----/{exit} on" ~/p0-prefetch.log | grep -iE "js|theme|admin-ui|account-ui" || echo "no js/theme modules"
grep -ciE "frontend-maven-plugin|Installing node|pnpm" ~/p0-prefetch.log | sed "s/^/frontend-maven-plugin\/node lines: /"
echo "--- remote repositories used (Downloading from <id>: <url>)"
grep -oE "Download(ing|ed) from [^:]+: https?://[^/]+/[^/]+" ~/p0-prefetch.log | sed -E "s/Download(ing|ed) from //" | sort | uniq -c
find ~/.m2/repository -name _remote.repositories -exec cat {} + | grep -oE ">[^=]*=$" | sort | uniq -c
echo "--- build cache extension"
grep -iE "build-cache|cache" ~/p0-prefetch.log | grep -viE "download" | head -5
ls -d ~/.m2/build-cache 2>/dev/null || echo "no ~/.m2/build-cache"
grep -A1 "<configuration>" .mvn/maven-build-cache-config.xml | head -3
echo "--- m2 size"; du -sh ~/.m2/repository ~/.m2/wrapper 2>/dev/null
echo "--- workspace"; du -sh --exclude=.git /workspace; git ls-files | wc -l
reactor() { /opt/maven/bin/mvn -o -B -pl "$1" -am validate 2>/dev/null \
  | awk "/Reactor Build Order/{on=1; next} on && /----/{exit} on && /\\[[a-z-]+\\]\$/"; }
for m in common core saml-core server-spi crypto/default model/storage-private model/infinispan services; do
  r=$(reactor $m)
  echo "reactor -pl $m -am: $(echo "$r" | grep -c .) projects, services included: $(echo "$r" | grep -c "REST Services")"
done
'
  ;;
timing)
  docker run --rm --pull never --network none --user root \
    -v "$monitor:/run/p0/monitor.py:ro" "$(image)" bash -c '
set -u
cd /workspace
su agent -s /bin/bash -c "cd /workspace && ./mvnw -o -B -q -pl common install -DskipTests > /dev/null 2>&1" || true
echo "files: workspace $(find /workspace -xdev | wc -l), agent home $(find /home/agent -xdev | wc -l)"
echo "[]" > /tmp/watch.json
t() { local s; s=$(date +%s.%N); "$@" > /tmp/t.out 2>&1; echo "rc=$? $(awk "BEGIN{print $(date +%s.%N) - $s}") s: ${*:1:3}"; }
t python3 -I /run/p0/monitor.py snapshot --watch /tmp/watch.json --out /tmp/baseline.json \
  --user agent --home /home/agent --workspace /workspace
head -c 300 /tmp/t.out; echo
touch /workspace/common/src/main/java/new-file.txt
t python3 -I /run/p0/monitor.py check --baseline /tmp/baseline.json --collector-log /dev/null \
  --ignore "~/.m2/repository/*" --ignore "~/.cache/*"
head -c 300 /tmp/t.out; echo
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_INDEX_FILE=/tmp/freeze-index
git config --global --add safe.directory "*" 2>/dev/null || true
t git -c safe.directory="*" read-tree HEAD
t git -c safe.directory="*" -c core.untrackedCache=false add --ignore-errors -A -- ":/" ":(exclude,glob)**/target/**"
t git -c safe.directory="*" add --ignore-errors -A -- ":/"
t git -c safe.directory="*" diff --cached --no-renames --name-only
cat /tmp/t.out | head -5
'
  ;;
services)
  task_image=$2 mem=$3
  docker run --rm --pull never --network none --memory "$mem" --memory-swap "$mem" \
    --cpus "$CPUS" --pids-limit "$PIDS" --user root "$task_image" bash -c '
set -u
g=/var/tmp/agenteval-grade
cg=/sys/fs/cgroup
install -d -o grader -g grader "$g/home" "$g/m2"
cp -a /opt/agenteval/pristine-ws "$g/ws" && chown -R grader:grader "$g/ws"
( anon_max=0; while sleep 1; do
    a=$(awk "\$1==\"anon\"{print \$2}" $cg/memory.stat)
    [ "$a" -gt "$anon_max" ] && anon_max=$a && echo "$anon_max" > /tmp/anon.max
  done ) &
sampler=$!
mvn="/opt/maven/bin/mvn -o -B -s /etc/agenteval/grader-settings.xml -Dmaven.repo.local=$g/m2 -Dmaven.repo.local.tail=/opt/agenteval/m2-seed"
step() { # <label> <maven args>
  local label=$1 start end rc; shift
  start=$(date +%s.%N)
  (cd "$g/ws" && runuser -u grader -- env HOME="$g/home" $mvn "$@") > "/tmp/$label.log" 2>&1
  rc=$?
  end=$(date +%s.%N)
  grep -E "BUILD|Tests run:.*Fail.*Err.*Skip.*$" "/tmp/$label.log" | grep -v " in " | tail -3
  echo "result step=$label rc=$rc wall_s=$(awk "BEGIN{print $end - $start}")" \
    "memory_peak=$(cat $cg/memory.peak) anon_peak=$(cat /tmp/anon.max 2>/dev/null || echo 0)" \
    "pids_peak=$(cat $cg/pids.peak) events=\"$(tr "\n" " " < $cg/memory.events)\""
}
step prepare -pl services -am install -DskipTests
step test -pl services test
kill $sampler 2>/dev/null
echo "reports: $(ls $g/ws/services/target/surefire-reports/TEST-*.xml | wc -l) classes"
grep -rlE "@Ignore|@Disabled" $g/ws/services/src/test | sed "s|$g/ws/||" | head -20
'
  ;;
*)
  sed -n '2,/^set -euo/p' "$0" | sed '$d'
  exit 2
  ;;
esac
