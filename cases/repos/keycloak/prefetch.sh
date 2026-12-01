#!/usr/bin/env bash
# Keycloak base image: runs in the workspace as the agent user with network on. Builds
# the modules the K tasks touch and their upstream modules, runs one test class per module
# (so the surefire providers and test dependencies are local), then drops the reactor's own
# org.keycloak artifacts: they hold the shared commit's code, every fix included, and
# ~/.m2/repository becomes the grader's seed. The task image rebuilds them (recompile.sh).
# Modules per task: docs/plans/wave1-progress/M6.md.
#
# Network: Maven Central only. Every repository the poms name is mirrored to Central,
# checksums are strict, and model/infinispan's schema check, which fetches old proto.lock
# files from raw.githubusercontent.com when online, is skipped here (offline, as in
# samples and grading, it checks the local proto.lock only). The wrapper's Maven is the
# toolchain image's sha512-checked /opt/maven (the same files as the wrapper's zip),
# installed where ./mvnw looks for it, so ./mvnw never downloads Maven.
set -euo pipefail

modules=common,core,server-spi,saml-core,crypto/default,crypto/elytron,model/storage-private,model/infinispan,services
classes=StringPropertyReplacerTest,ECDSASignatureVerifierContextTest,StringUtilTest,XMLTimeUtilTest
classes+=,DefaultCryptoECDSASignatureVerifierContextTest,ElytronCryptoECDSASignatureVerifierContextTest
classes+=,UserStorageSyncTaskTest,NodeInfoTest,GroupMembershipMapperTest

# ./mvnw's install directory: ~/.m2/wrapper/dists/<zip name without -bin.zip>/<hash of
# the URL> (hash_string in mvnw, wrapper 3.3.4).
hash_string() {
  local str=$1 h=0 char
  while [ -n "$str" ]; do
    char=${str:0:1}
    h=$(((h * 31 + $(LC_CTYPE=C printf %d "'$char")) % 4294967296))
    str=${str:1}
  done
  printf %x "$h"
}
url=$(sed -n 's/^distributionUrl=//p' .mvn/wrapper/maven-wrapper.properties | tr -d '\r')
name=${url##*/}
name=${name%.zip}
name=${name%-bin}
[ -f "/opt/maven/lib/maven-core-${name#apache-maven-}.jar" ] \
  || { echo "the wrapper wants $name, not the toolchain's Maven in /opt/maven" >&2; exit 1; }
wrapper_home=~/.m2/wrapper/dists/$name/$(hash_string "$url")
mkdir -p "${wrapper_home%/*}"
cp -R /opt/maven "$wrapper_home"
./mvnw -v
dists=$(find ~/.m2/wrapper/dists -mindepth 2 -maxdepth 2)
[[ $dists == "$wrapper_home" ]] || { echo "mvnw installed its own Maven: $dists" >&2; exit 1; }

settings=$(mktemp)
cat > "$settings" <<'EOF'
<settings xmlns="http://maven.apache.org/SETTINGS/1.2.0">
  <mirrors>
    <mirror>
      <id>central</id>
      <mirrorOf>external:*</mirrorOf>
      <url>https://repo.maven.apache.org/maven2</url>
    </mirror>
  </mirrors>
</settings>
EOF
mvn=(./mvnw -B -C -s "$settings" -DskipProtoLock=true)
"${mvn[@]}" -pl "$modules" -am install -DskipTests
"${mvn[@]}" -pl "$modules" test -Dtest="$classes" -Dsurefire.failIfNoSpecifiedTests=false \
  -Dmaven.test.failure.ignore=true
version=$("${mvn[@]}" -q -N help:evaluate -Dexpression=project.version -DforceStdout)
rm -f "$settings"

# The fixed code must not reach the seed: fail unless every org.keycloak artifact is gone.
[[ $version =~ ^[0-9][^[:space:]/]*$ ]] || { echo "unexpected project.version: '$version'" >&2; exit 1; }
keycloak=~/.m2/repository/org/keycloak
find "$keycloak" -type d -name "$version" -prune -exec rm -rf {} +
find "$keycloak" -name maven-metadata-local.xml -delete
find "$keycloak" -depth -type d -empty -delete
if [ -e "$keycloak" ]; then
  echo "org.keycloak artifacts left in ~/.m2 (they would reach the grader's seed):" >&2
  find "$keycloak" -type f | head -20 >&2
  exit 1
fi
