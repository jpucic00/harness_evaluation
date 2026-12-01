# JVM toolchain image for repo task images (Maven projects). Built by `agenteval repo
# build` from a context that environments/repo_images.py assembles from an allowlist.
# FROM the local base image, never pulled. Network: Ubuntu mirrors (the JDK) and
# archive.apache.org (Maven, sha512-checked against maven.sha512). Grading runs this
# system Maven (/opt/maven), never the project's ./mvnw.
ARG PARENT_IMAGE=agenteval/ubuntu-24.04:latest
FROM ${PARENT_IMAGE}
ARG PROVISION_SHA256
ARG JAVA_VERSION
ARG MAVEN_VERSION

USER root
RUN --network=none grep -qF "\"provision_sha256\": \"${PROVISION_SHA256}\"" /etc/agenteval/image.json \
 || { echo "the base image comes from another provision.sh: rebuild it with" \
      "agenteval env build docker-ubuntu" >&2; exit 1; }
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      "openjdk-${JAVA_VERSION}-jdk-headless" \
 && rm -rf /var/lib/apt/lists/*
RUN --mount=type=bind,source=maven.sha512,target=/run/agenteval/maven.sha512 \
    set -eu; \
    file="apache-maven-${MAVEN_VERSION}-bin.tar.gz"; \
    awk -v f="$file" '$2 == f' /run/agenteval/maven.sha512 > /tmp/maven.sha512; \
    [ -s /tmp/maven.sha512 ] || { echo "no pinned sha512 for $file in maven.sha512" >&2; exit 1; }; \
    curl -fsSL --proto '=https' --tlsv1.2 -o "/tmp/$file" \
      "https://archive.apache.org/dist/maven/maven-3/${MAVEN_VERSION}/binaries/$file"; \
    (cd /tmp && sha512sum -c maven.sha512); \
    install -d -m 0755 /opt/maven; \
    tar -C /opt/maven --strip-components=1 -xzf "/tmp/$file"; \
    rm -f "/tmp/$file" /tmp/maven.sha512; \
    ln -s /opt/maven/bin/mvn /usr/local/bin/mvn
# Offline by default for every later step and every sample; only the prefetch step of
# the repo base image skips /etc/mavenrc (PREFETCH_ENV=MAVEN_SKIP_RC=1).
RUN --network=none \
    --mount=type=bind,source=mavenrc,target=/run/agenteval/mavenrc \
    --mount=type=bind,source=grader-settings.xml,target=/run/agenteval/grader-settings.xml \
    install -m 0644 /run/agenteval/mavenrc /etc/mavenrc \
 && install -m 0644 /run/agenteval/grader-settings.xml /etc/agenteval/grader-settings.xml \
 && java -version && /opt/maven/bin/mvn --version
