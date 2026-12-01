"""Repo task images (environments/repo_images.py, guest/images/): context hashes and tags,
build contexts and commands, Dockerfile rules, the build scripts, and (Docker-marked)
the built client_golang and Keycloak images."""

from __future__ import annotations

import functools
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
import yaml

from agenteval import cases, constants
from agenteval.config import ConfigError
from agenteval.environments import docker, repo_images
from agenteval.environments.repo_images import BUILD_FILES, IMAGES_DIR, ImageSpec

SHIPPED = constants.cases_dir()
G1 = "g01-push-path-segments"
K1 = "k01-infinispan-node-name"
DOCKERFILES = sorted(IMAGES_DIR.glob("*.Dockerfile"))
SCRIPTS = sorted(BUILD_FILES.glob("*.sh"))


@pytest.fixture
def cases_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A copy of the shipped client_golang repo and G1 under ``AGENTEVAL_CASES_DIR``."""
    root = tmp_path / "cases"
    shutil.copytree(SHIPPED / "repos" / "client_golang", root / "repos" / "client_golang")
    shutil.copytree(SHIPPED / "capability" / G1, root / "capability" / G1)
    monkeypatch.setenv("AGENTEVAL_CASES_DIR", str(root))
    return root


def specs() -> dict[str, ImageSpec]:
    repo = cases.load_repo_definitions()["client_golang"]
    task = cases.get_repo_task(G1)
    return {
        "toolchain": repo_images.toolchain_spec(repo),
        "base": repo_images.base_spec(repo),
        "task": repo_images.task_spec(task, repo),
    }


def tags() -> dict[str, str]:
    return {kind: spec.tag for kind, spec in specs().items()}


# --------------------------------------------------------------------------- tags and hashes


def test_tags_are_derived_and_stable(cases_root: Path) -> None:
    first = specs()
    assert re.fullmatch(r"agenteval/toolchain-go:[0-9a-f]{12}", first["toolchain"].tag)
    assert re.fullmatch(r"agenteval/repo-client_golang-base:[0-9a-f]{12}", first["base"].tag)
    assert re.fullmatch(
        rf"agenteval/repo-client_golang-task:{G1}-[0-9a-f]{{12}}", first["task"].tag
    )
    assert first["task"].tag.endswith(first["task"].context_hash)
    assert first["base"].parent == first["toolchain"].tag
    assert first["task"].parent == first["base"].tag
    assert first["toolchain"].parent == repo_images.ROOT_IMAGE
    assert tags() == {kind: spec.tag for kind, spec in first.items()}


def test_task_yaml_does_not_feed_the_hash(cases_root: Path) -> None:
    before = tags()
    task_yaml = cases_root / "capability" / G1 / "task.yaml"
    data = yaml.safe_load(task_yaml.read_text())
    data["repo"]["tree"] = "1" * 40
    data["summary"] = "Another summary"
    data["grade"]["timeout"] = 299
    task_yaml.write_text(yaml.safe_dump(data, sort_keys=False))
    assert tags() == before


def test_prefetch_script_changes_base_and_task(cases_root: Path) -> None:
    before = tags()
    prefetch = cases_root / "repos" / "client_golang" / "prefetch.sh"
    prefetch.write_text(prefetch.read_text() + "go vet ./...\n")
    after = tags()
    assert after["toolchain"] == before["toolchain"]
    assert after["base"] != before["base"] and after["task"] != before["task"]


@pytest.mark.parametrize("name", ["base.patch", "solution.patch", "hidden"])
def test_task_inputs_change_only_the_task(cases_root: Path, name: str) -> None:
    before = tags()
    task_dir = cases_root / "capability" / G1
    path = (
        task_dir / "hidden/prometheus/push/push_path_segments_test.go"
        if name == "hidden"
        else task_dir / name
    )
    path.write_bytes(path.read_bytes() + b"\n")
    after = tags()
    assert (after["toolchain"], after["base"]) == (before["toolchain"], before["base"])
    assert after["task"] != before["task"]


def test_parent_changes_every_tag(
    cases_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = tags()
    provision = tmp_path / "provision.sh"
    provision.write_text("#!/bin/sh\necho another base image\n")
    monkeypatch.setattr(repo_images, "PROVISION_SCRIPT", provision)
    after = tags()
    assert all(after[kind] != before[kind] for kind in before)


def test_toolchain_version_changes_every_tag(cases_root: Path) -> None:
    before = tags()
    repo_yaml = cases_root / "repos" / "client_golang" / "repo.yaml"
    repo_yaml.write_text(repo_yaml.read_text().replace('go: "1.26.11"', 'go: "1.26.10"'))
    after = tags()
    assert all(after[kind] != before[kind] for kind in before)


def test_context_hash() -> None:
    files = {"Dockerfile": b"FROM x\n", "a": b"1"}
    first = repo_images.context_hash(files, "parent:1", {"A": "1"})
    assert re.fullmatch(r"[0-9a-f]{12}", first)
    assert repo_images.context_hash(dict(reversed(files.items())), "parent:1", {"A": "1"}) == first
    assert repo_images.context_hash(files, "parent:2", {"A": "1"}) != first
    assert repo_images.context_hash(files, "parent:1", {"A": "2"}) != first
    assert repo_images.context_hash(files | {"a": b"2"}, "parent:1", {"A": "1"}) != first
    assert repo_images.context_hash({**files, "b": b""}, "parent:1", {"A": "1"}) != first


@pytest.mark.parametrize(
    ("repo", "task_id"), [("Client", "g01"), ("client_golang", "G01"), ("client_golang", "a/b")]
)
def test_tag_names_are_checked(repo: str, task_id: str) -> None:
    with pytest.raises(ConfigError, match="image tag"):
        repo_images.task_tag(repo, task_id, "0" * 12)


def test_task_image_is_derived(cases_root: Path) -> None:
    from agenteval.suites.repo import task_image

    task = cases.get_repo_task(G1)
    assert task.repo.image is None
    assert task_image(task) == repo_images.derived_task_image(task) == tags()["task"]


def test_task_checks(cases_root: Path) -> None:
    task_yaml = cases_root / "capability" / G1 / "task.yaml"
    original = task_yaml.read_text()
    repo = cases.load_repo_definitions()["client_golang"]
    task_yaml.write_text(original.replace('commit: "646f00f', 'commit: "746f00f'))
    with pytest.raises(ConfigError, match="not the shared commit"):
        repo_images.task_spec(cases.get_repo_task(G1), repo)
    task_yaml.write_text(
        original.replace("  name: client_golang\n", "  name: client_golang\n  agent_files: strip\n")
    )
    with pytest.raises(ConfigError, match="one base image serves every task"):
        repo_images.task_spec(cases.get_repo_task(G1), repo)
    task_yaml.write_text(original)
    (cases_root / "capability" / G1 / "base.patch").unlink()
    with pytest.raises(ConfigError, match="base.patch"):
        repo_images.task_spec(cases.get_repo_task(G1), repo)


def test_task_spec_checks_leak_allow(cases_root: Path) -> None:
    task_yaml = cases_root / "capability" / G1 / "task.yaml"
    repo_yaml = cases_root / "repos" / "client_golang" / "repo.yaml"
    allow = {"identifier": "TestPushPathSegments", "reason": "r"}

    def spec(artifact: str, own: str) -> ImageSpec:
        data = yaml.safe_load(task_yaml.read_text())
        data["grade"]["leak_allow"] = [{**allow, "artifact": artifact}]
        task_yaml.write_text(yaml.safe_dump(data))
        repo = yaml.safe_load(repo_yaml.read_text())
        repo["own_artifacts"] = [own] if own else []
        repo_yaml.write_text(yaml.safe_dump(repo))
        return repo_images.task_spec(
            cases.get_repo_task(G1), cases.load_repo_definitions()["client_golang"]
        )

    own = "github.com/prometheus/client_golang"
    with pytest.raises(ConfigError, match="project's own artifacts"):
        spec(f"{own}/exp@v0.1.0", own)
    with pytest.raises(ConfigError, match="needs own_artifacts"):
        spec("github.com/other/lib@v1.0.0", "")
    ids = json.loads(spec("github.com/other/lib@v1.0.0", own).files["leak-ids.json"])
    assert ids["allow"]["TestPushPathSegments"][0] == (
        "/opt/agenteval/gomodcache/github.com/other/lib@v1.0.0/"
    )
    assert ids["deny"] == cases.leak_deny_prefixes("go_json", [own])


def test_unknown_repo(cases_root: Path) -> None:
    with pytest.raises(ConfigError, match="unknown repo 'nope'"):
        repo_images.repo_definition("nope")


# --------------------------------------------------------------------------- contexts and commands


def test_context_is_an_allowlist(cases_root: Path, tmp_path: Path) -> None:
    for folder in (cases_root / "capability" / G1, cases_root / "repos" / "client_golang"):
        (folder / ".env").write_text("ANTHROPIC_API_KEY=not-a-key\n")
    all_specs = specs()
    task_ctx = {
        "Dockerfile",
        "base.patch",
        "solution.patch",
        "hidden/prometheus/push/push_path_segments_test.go",
        "grade/commands",
        "grade/env",
        "grade/hidden",
        "leak-ids.json",
        "repo/recompile.sh",
        *(f"build/{n}" for n in repo_images.TASK_SCRIPTS),
        "build/leak_scan.py",
    }
    assert set(all_specs["task"].files) == task_ctx
    assert set(all_specs["base"].files) == {
        "Dockerfile",
        "repo/prefetch.sh",
        *(f"build/{n}" for n in repo_images.BASE_SCRIPTS),
    }
    assert set(all_specs["toolchain"].files) == {"Dockerfile", "go.env", "go.sha256"}
    for spec in all_specs.values():
        ctx = repo_images.assemble_context(spec, tmp_path / "out")
        assert ctx.parent == tmp_path / "out" / ".agenteval" / "build"
        written = {p.relative_to(ctx).as_posix() for p in ctx.rglob("*") if p.is_file()}
        assert written == set(spec.files)
        assert not any(Path(p).name in (".env", "task.yaml", "admission.json") for p in written)
    task = all_specs["task"].files
    assert json.loads(task["leak-ids.json"]) == {
        "identifiers": ["TestPushPathSegments", "space and percent grouping"],
        "allow": {},
    }
    assert task["grade/hidden"] == b"prometheus/push/push_path_segments_test.go\n"
    assert (
        b"GOPROXY=off\n" in task["grade/env"]
        and b"GOMODCACHE=/opt/agenteval/gomodcache\n" in task["grade/env"]
    )
    assert task["grade/commands"].decode().splitlines()[0].startswith("go test -json -count=1 -run")


def test_assemble_context_replaces_an_old_copy(cases_root: Path, tmp_path: Path) -> None:
    spec = specs()["toolchain"]
    ctx = repo_images.assemble_context(spec, tmp_path)
    (ctx / "stale").write_text("x")
    assert not (repo_images.assemble_context(spec, tmp_path) / "stale").exists()


def test_build_command(cases_root: Path, tmp_path: Path) -> None:
    for spec in specs().values():
        ctx = tmp_path / "ctx"
        cmd = repo_images.build_command(spec, ctx)
        assert cmd[:4] == ["docker", "build", "--tag", spec.tag]
        assert f"agenteval.context_hash={spec.context_hash}" in cmd
        assert f"PARENT_IMAGE={spec.parent}" in cmd
        assert cmd[-3:] == ["--file", str(ctx / "Dockerfile"), str(ctx)]
        assert not {"--secret", "--ssh", "--pull", "--no-cache"} & set(cmd)
        assert not any(a.startswith(("--secret", "--ssh", "--pull")) for a in cmd)
        assert ("--network" in cmd) == (spec.kind == "task")
        assert "--no-cache" in repo_images.build_command(spec, ctx, force=True)
        labels = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--label"]
        assert labels == [f"agenteval.context_hash={spec.context_hash}"]


BUILD_ARGS = {
    "PROVISION_SHA256",
    "GO_VERSION",
    "JAVA_VERSION",
    "MAVEN_VERSION",
    "UPSTREAM",
    "COMMIT",
    "AGENT_FILES",
    "TOOLCHAINS",
    "PREFETCH_ENV",
    "RUNNER",
}


def test_build_args_hold_no_task_text(cases_root: Path) -> None:
    task = cases.get_repo_task(G1)
    secret = [task.source.pr or "", *task.grade.leak_identifiers, "2197", "solution", "hidden"]
    for spec in specs().values():
        assert set(spec.args) <= BUILD_ARGS
        for value in spec.args.values():
            assert not any(s.lower() in value.lower() for s in secret if s), value


# --------------------------------------------------------------------------- build_repo


class FakeDocker:
    def __init__(self, present: set[str]) -> None:
        self.present = present
        self.builds: list[list[str]] = []

    def run(self, cmd: Sequence[str]) -> int:
        self.builds.append(list(cmd))
        self.present.add(cmd[cmd.index("--tag") + 1])
        return 0


@pytest.fixture
def fake_docker(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    fake = FakeDocker({repo_images.ROOT_IMAGE})
    monkeypatch.setattr(repo_images, "image_exists", lambda tag: tag in fake.present)
    monkeypatch.setattr(repo_images, "image_id", lambda tag: f"sha256:{len(tag):064x}")
    monkeypatch.setattr(repo_images, "image_tree", lambda tag: "a" * 40)
    return fake


def test_build_repo_builds_missing_images_in_order(
    cases_root: Path, tmp_path: Path, fake_docker: FakeDocker
) -> None:
    expected = tags()
    built = repo_images.build_repo(
        "client_golang", all_tasks=True, echo=lambda _: None, run=fake_docker.run, root=tmp_path
    )
    assert [b.tag for b in built] == [expected["toolchain"], expected["base"], expected["task"]]
    assert [c[c.index("--tag") + 1] for c in fake_docker.builds] == [b.tag for b in built]
    assert all(b.built for b in built) and built[-1].task_id == G1 and built[-1].tree == "a" * 40
    assert built[0].tree is None and built[0].task_id is None
    again = repo_images.build_repo(
        "client_golang", [G1], echo=lambda _: None, run=fake_docker.run, root=tmp_path
    )
    assert not any(b.built for b in again) and len(fake_docker.builds) == 3
    repo_images.build_repo(
        "client_golang", [G1], force=True, echo=lambda _: None, run=fake_docker.run, root=tmp_path
    )
    assert len(fake_docker.builds) == 6 and all("--no-cache" in c for c in fake_docker.builds[3:])


def test_build_repo_without_tasks_builds_the_base(
    cases_root: Path, tmp_path: Path, fake_docker: FakeDocker
) -> None:
    built = repo_images.build_repo(
        "client_golang", echo=lambda _: None, run=fake_docker.run, root=tmp_path
    )
    assert [b.kind for b in built] == ["toolchain", "base"]


def test_build_repo_errors(cases_root: Path, tmp_path: Path, fake_docker: FakeDocker) -> None:
    with pytest.raises(ConfigError, match="has no task"):
        repo_images.build_repo("client_golang", ["g99-nope"], run=fake_docker.run, root=tmp_path)
    with pytest.raises(docker.DockerError, match="exit code 3"):
        repo_images.build_repo("client_golang", run=lambda cmd: 3, root=tmp_path)
    fake_docker.present.clear()
    with pytest.raises(ConfigError, match="agenteval env build docker-ubuntu"):
        repo_images.build_repo("client_golang", run=fake_docker.run, root=tmp_path)


def test_repo_images_rows(cases_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repo_images, "image_id", lambda tag: None)
    rows = repo_images.repo_images()
    assert [(r.kind, r.task_id) for r in rows] == [
        ("toolchain", None),
        ("base", None),
        ("task", G1),
    ]
    assert [r.tag for r in rows] == list(tags().values())
    assert all(r.image_id is None and r.tag.endswith(r.context_hash) for r in rows)


# --------------------------------------------------------------------------- Dockerfile rules


def _instructions(path: Path) -> list[str]:
    """Dockerfile instructions with continuation lines joined, comments dropped."""
    text = re.sub(r"\\\n", " ", path.read_text())
    return [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]


def _stages(path: Path) -> list[list[str]]:
    stages: list[list[str]] = []
    for line in _instructions(path):
        if line.startswith("FROM "):
            stages.append([])
        if stages:
            stages[-1].append(line)
    return stages


def test_dockerfiles_exist() -> None:
    assert {p.name for p in DOCKERFILES} == {
        "toolchain-go.Dockerfile",
        "toolchain-jvm.Dockerfile",
        "repo-base.Dockerfile",
        "repo-task.Dockerfile",
    }


@pytest.mark.parametrize("path", DOCKERFILES, ids=lambda p: p.stem)
def test_dockerfile_rules(path: Path) -> None:
    text = path.read_text()
    assert not re.search(r"^#\s*syntax\s*=", text, re.MULTILINE | re.IGNORECASE)
    assert "chown -R" not in text and "chown --recursive" not in text
    lines = _instructions(path)
    for line in lines:
        keyword = line.split()[0].upper()
        assert keyword not in ("ADD", "ENV", "LABEL", "VOLUME", "EXPOSE", "ENTRYPOINT"), line
        if keyword == "COPY":
            assert line.startswith("COPY --from="), line
        if keyword == "ARG":  # no PR, issue or CVE text: only these arguments exist
            assert line.split()[1].split("=")[0] in {"PARENT_IMAGE", "TARGETARCH", *BUILD_ARGS}
    assert (
        lines[0].startswith("ARG PARENT_IMAGE=")
        and lines[1] == "FROM ${PARENT_IMAGE}"
        or (lines[1].startswith("FROM ${PARENT_IMAGE} AS "))
    )
    users = [line for line in _stages(path)[-1] if line.startswith("USER ")]
    assert users[-1] == "USER root"


def test_task_dockerfile_rules() -> None:
    path = IMAGES_DIR / "repo-task.Dockerfile"
    task, proof, leak, final = _stages(path)
    for stage in (task, proof, leak):
        runs = [line for line in stage if line.startswith("RUN ")]
        assert runs and all("--network=none" in line for line in runs)
    # patches, hidden tests and identifiers only reach the steps that need them
    task_runs = " ".join(task)
    assert "base.patch" in task_runs and "solution.patch" not in task_runs
    assert "hidden" not in task_runs and "leak-ids" not in task_runs
    assert "offline-proof.sh" in " ".join(proof) and "USER root" in proof
    assert 'timeout --kill-after=10 "$LIMIT"' in (BUILD_FILES / "offline-proof.sh").read_text()
    assert "leak-ids.json" in " ".join(leak) and "USER agent" in leak
    assert final == [
        "FROM task",
        "COPY --from=offline-proof --chown=0:0 --chmod=0644 /offline-proof.ok "
        "/etc/agenteval/offline-proof.ok",
        "COPY --from=leak-check --chown=0:0 --chmod=0644 /tmp/leak-check.ok "
        "/etc/agenteval/leak-check.ok",
        "USER root",
    ]


def test_base_dockerfile_runs_repository_steps_as_agent() -> None:
    lines = _instructions(IMAGES_DIR / "repo-base.Dockerfile")
    user = None
    for line in lines:
        if line.startswith("USER "):
            user = line.split()[1]
        if any(s in line for s in ("fetch-source.sh", "prefetch.sh", "seal-workspace.sh")):
            assert user == "agent", line
        if "pristine-ws" in line or "useradd" in line:
            assert user == "root", line
    assert "useradd --system --home-dir /var/tmp/agenteval-grade" in " ".join(lines)
    assert "install -d -m 0755 -o root -g root /var/tmp/agenteval-grade" in " ".join(lines)


# --------------------------------------------------------------------------- build files


def test_go_env_and_mavenrc() -> None:
    go_env = (BUILD_FILES / "go.env").read_text()
    settings = dict(
        line.split("=", 1) for line in go_env.splitlines() if line and not line.startswith("#")
    )
    assert settings == {
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "GOTOOLCHAIN": "local",
        "GOFLAGS": "-mod=readonly",
    }
    mavenrc = [
        line
        for line in (BUILD_FILES / "mavenrc").read_text().splitlines()
        if line and not line.startswith("#")
    ]
    assert mavenrc == ['MAVEN_ARGS="--offline ${MAVEN_ARGS:-}"']
    settings_xml = (BUILD_FILES / "grader-settings.xml").read_text()
    assert "<offline>true</offline>" in settings_xml


def test_go_tarball_checksums_cover_shipped_repos() -> None:
    pinned = {
        line.split()[1]
        for line in (BUILD_FILES / "go.sha256").read_text().splitlines()
        if re.fullmatch(r"[0-9a-f]{64}  \S+", line)
    }
    for repo in cases.load_repo_definitions().values():
        if "go" in repo.toolchain:
            version = repo.toolchain["go"]
            assert {f"go{version}.linux-{a}.tar.gz" for a in ("amd64", "arm64")} <= pinned


def _bash(script: str, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(BUILD_FILES / script), *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        check=False,
    )


@pytest.mark.parametrize("path", [*SCRIPTS, *sorted((SHIPPED / "repos").glob("*/*.sh"))])
def test_scripts_parse(path: Path) -> None:
    result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
@pytest.mark.parametrize("path", [*SCRIPTS, *sorted((SHIPPED / "repos").glob("*/*.sh"))])
def test_scripts_shellcheck(path: Path) -> None:
    result = subprocess.run(
        ["shellcheck", "-S", "warning", str(path)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout


def _agent_repo(root: Path) -> Path:
    files = {
        "AGENTS.md": "rules",
        "sub/CLAUDE.md": "rules",
        ".claude/settings.json": "{}",
        ".claude/commands/x.md": "cmd",
        ".claude/agents/x.md": "permissionMode: bypassPermissions",
        ".claude/skills/s/SKILL.md": "allowed-tools: Bash",
        ".claude/rules.md": "rules",
        ".claude/hooks/pre.sh": "echo",
        ".mcp.json": "{}",
        ".opencode/plugin/p.js": "x",
        ".opencode/agent/a.md": "x",
        "opencode.json": "{}",
        ".vscode/mcp.json": "{}",
        ".github/copilot-instructions.md": "x",
        ".git/AGENTS.md": "not a work tree file",
        "src/main.go": "package main",
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def _remaining(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def test_strip_agent_files_keep(tmp_path: Path) -> None:
    root = _agent_repo(tmp_path / "ws")
    result = _bash("strip-agent-files.sh", "keep", str(root))
    assert result.returncode == 0, result.stderr
    assert _remaining(root) == {
        "AGENTS.md",
        "sub/CLAUDE.md",
        ".claude/rules.md",
        ".github/copilot-instructions.md",
        ".git/AGENTS.md",
        "src/main.go",
    }
    inventory = {(r["path"], r["kind"], r["action"]) for r in json.loads(result.stdout)}
    assert inventory == {
        (".claude/settings.json", "settings", "stripped"),
        (".claude/hooks", "settings", "stripped"),
        (".claude/agents", "settings", "stripped"),
        (".claude/commands", "settings", "stripped"),
        (".claude/skills", "settings", "stripped"),
        (".opencode/agent", "settings", "stripped"),
        (".mcp.json", "settings", "stripped"),
        (".opencode/plugin", "settings", "stripped"),
        ("opencode.json", "settings", "stripped"),
        (".vscode/mcp.json", "settings", "stripped"),
        ("AGENTS.md", "instructions", "kept"),
        ("sub/CLAUDE.md", "instructions", "kept"),
        (".claude", "instructions", "kept"),
        (".opencode", "instructions", "kept"),
        (".github/copilot-instructions.md", "instructions", "kept"),
    }


def test_strip_agent_files_strip(tmp_path: Path) -> None:
    root = _agent_repo(tmp_path / "ws")
    result = _bash("strip-agent-files.sh", "strip", str(root))
    assert result.returncode == 0, result.stderr
    assert _remaining(root) == {".git/AGENTS.md", "src/main.go"}
    actions = {r["action"] for r in json.loads(result.stdout)}
    assert actions == {"stripped"}


def test_strip_agent_files_nothing_and_bad_mode(tmp_path: Path) -> None:
    (tmp_path / "main.go").write_text("package main")
    assert json.loads(_bash("strip-agent-files.sh", "keep", str(tmp_path)).stdout) == []
    assert _bash("strip-agent-files.sh", "maybe", str(tmp_path)).returncode != 0


def _git(cwd: Path, *args: str) -> str:
    env = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "PATH": "/usr/bin:/bin"}
    git = shutil.which("git") or "git"
    return subprocess.run(
        [git, *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_seal_workspace_is_deterministic(tmp_path: Path) -> None:
    heads = []
    for name in ("a", "b"):
        ws = tmp_path / name
        (ws / "pkg").mkdir(parents=True)
        (ws / "pkg" / "x.go").write_text("package pkg\n")
        (ws / ".gitignore").write_text("*.out\n")
        (ws / "build.out").write_text("ignored\n")
        if name == "b":  # an old history is replaced
            _git(ws, "init", "-q")
            _git(ws, "remote", "add", "origin", "https://example.com/x.git")
        result = _bash("seal-workspace.sh", str(ws))
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == _git(ws, "rev-parse", "HEAD^{tree}")
        assert _git(ws, "rev-list", "--count", "HEAD") == "1"
        assert _git(ws, "remote") == ""
        assert not (ws / ".git" / "hooks").exists()
        assert _git(ws, "status", "--porcelain", "--untracked-files=all") == ""
        assert (ws / "build.out").is_file()
        assert _git(ws, "ls-files") == ".gitignore\npkg/x.go"
        heads.append(_git(ws, "rev-parse", "HEAD"))
    assert heads[0] == heads[1]
    text = (BUILD_FILES / "seal-workspace.sh").read_text()
    assert "GIT_AUTHOR_DATE=2026-01-01T00:00:00Z" in text
    assert "GIT_COMMITTER_DATE=2026-01-01T00:00:00Z" in text


def test_seal_workspace_keeps_upstream_tracked_ignored_files(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / ".mvn" / "wrapper").mkdir(parents=True)
    (ws / ".gitignore").write_text("*.jar\n*.out\n")
    (ws / ".mvn" / "wrapper" / "maven-wrapper.jar").write_text("jar\n")
    (ws / "a*b.jar").write_text("literal\n")
    (ws / "other.jar").write_text("a glob must not add me\n")
    (ws / "build.out").write_text("ignored\n")
    tracked = tmp_path / "tracked"  # as fetch-source.sh writes it; stripped.md is gone
    tracked.write_bytes(b".gitignore\0.mvn/wrapper/maven-wrapper.jar\0a*b.jar\0stripped.md\0")
    result = _bash("seal-workspace.sh", str(ws), str(tracked))
    assert result.returncode == 0, result.stderr
    expected = ".gitignore\n.mvn/wrapper/maven-wrapper.jar\na*b.jar"
    assert _git(ws, "ls-files") == expected
    (ws / "a*b.jar").unlink()  # a re-seal (task image) takes the list from the old .git
    result = _bash("seal-workspace.sh", str(ws))
    assert result.returncode == 0, result.stderr
    assert _git(ws, "ls-files") == ".gitignore\n.mvn/wrapper/maven-wrapper.jar"
    assert (ws / "build.out").is_file() and (ws / "other.jar").is_file()


def test_sync_pristine_mirrors_changes(tmp_path: Path) -> None:
    ws, pristine = tmp_path / "ws", tmp_path / "pristine"
    for root in (ws, pristine):
        (root / "pkg").mkdir(parents=True)
        (root / "same.go").write_text("same\n")
        (root / "pkg" / "changed.go").write_text("old\n")
    (pristine / "pkg" / "removed.go").write_text("gone\n")
    (pristine / "olddir").mkdir()
    (pristine / "olddir" / "f").write_text("x")
    (ws / "pkg" / "changed.go").write_text("new\n")
    (ws / "added").mkdir()
    (ws / "added" / "out.bin").write_text("built\n")
    (ws / "added" / "out.bin").chmod(0o666)
    (ws / ".git").mkdir()
    (ws / ".git" / "HEAD").write_text("ref\n")
    (ws / "link").symlink_to("same.go")
    same_mtime = (pristine / "same.go").stat().st_mtime_ns
    result = subprocess.run(
        [sys.executable, "-I", str(BUILD_FILES / "sync_pristine.py"), str(ws), str(pristine)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert _remaining(pristine) == {"same.go", "pkg/changed.go", "added/out.bin", "link"}
    assert (pristine / "pkg" / "changed.go").read_text() == "new\n"
    assert (pristine / "link").is_symlink() and not (pristine / ".git").exists()
    assert (pristine / "added" / "out.bin").stat().st_mode & 0o022 == 0
    assert (pristine / "same.go").stat().st_mtime_ns == same_mtime
    assert "4 written, 3 removed" in result.stdout


def test_repo_json(tmp_path: Path) -> None:
    out, agent_files = tmp_path / "repo.json", tmp_path / "agent-files.json"
    agent_files.write_text('[{"path": "AGENTS.md", "kind": "instructions", "action": "kept"}]')
    script = str(BUILD_FILES / "repo_json.py")
    run = [sys.executable, "-I", script, str(out)]
    subprocess.run([*run, "a" * 40, '{"go":"1.26.11"}', str(agent_files)], check=True)
    subprocess.run([*run, "b" * 40], check=True, capture_output=True)
    data = json.loads(out.read_text())
    assert data == {
        "tree": "b" * 40,
        "toolchains": {"go": "1.26.11"},
        "agent_files": [{"path": "AGENTS.md", "kind": "instructions", "action": "kept"}],
    }
    assert out.stat().st_mode & 0o777 == 0o644
    assert subprocess.run([*run, "not-a-tree"], capture_output=True).returncode != 0


# --------------------------------------------------------------------------- Docker (built images)


def _docker_image(tag: str) -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        info = subprocess.run(["docker", "info"], capture_output=True, timeout=20)
    except subprocess.TimeoutExpired:
        return False
    return info.returncode == 0 and docker.image_exists(tag)


@functools.cache
def _shipped_tags() -> dict[str, str] | None:
    """The shipped toolchain and G1 tags, and the JVM toolchain and K1 tags (None when
    client_golang, keycloak or the tasks do not load)."""
    try:
        repos = cases.load_repo_definitions()
        go, keycloak = repos["client_golang"], repos["keycloak"]
        return {
            "toolchain": repo_images.toolchain_spec(go).tag,
            "task": repo_images.task_spec(cases.get_repo_task(G1), go).tag,
            "toolchain-jvm": repo_images.toolchain_spec(keycloak).tag,
            "k1-task": repo_images.task_spec(cases.get_repo_task(K1), keycloak).tag,
        }
    except (KeyError, ValueError, ConfigError):
        return None


def _built(kind: str) -> str:
    """The shipped ``kind`` image's tag; skips the test when it is not built."""
    tags = _shipped_tags()
    if tags is None or not _docker_image(tags[kind]):
        pytest.skip(f"shipped {kind} image not built")
    return tags[kind]


def _run(tag: str, script: str, user: str = "agent") -> subprocess.CompletedProcess[str]:
    cmd = ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--user", user]
    return subprocess.run(
        [*cmd, tag, "bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )


@pytest.mark.docker
def test_toolchain_go_is_offline_by_default() -> None:
    result = _run(_built("toolchain"), "go env GOPROXY GOTOOLCHAIN GOFLAGS GOSUMDB; gcc --version")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[:4] == ["off", "local", "-mod=readonly", "off"]


@pytest.mark.docker
def test_g1_image_builds_offline() -> None:
    result = _run(_built("task"), "cd /workspace && go build ./... && go vet ./prometheus/push")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.docker
def test_g1_image_layout() -> None:
    tag = _built("task")
    config = json.loads(
        subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .Config}}", tag],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert config["User"] == "root"
    assert set(config.get("Labels") or {}) == {
        "agenteval.context_hash",
        "org.opencontainers.image.version",
    }
    script = """
set -e
cd /workspace
find /workspace ! -user agent -print -quit
echo commits=$(git rev-list --count HEAD) remotes=$(git remote | wc -l)
git status --porcelain --untracked-files=all | wc -l
cat /etc/agenteval/offline-proof.ok /etc/agenteval/leak-check.ok
stat -c '%U %a' /etc/agenteval/offline-proof.ok /etc/agenteval/leak-check.ok
getent passwd grader | cut -d: -f6,7
stat -c '%U %a' /var/tmp/agenteval-grade /opt/agenteval/pristine.git /opt/agenteval/pristine-ws
python3 -c 'import json; d = json.load(open("/etc/agenteval/repo.json"))
print(d["tree"], sorted(d))'
grep -c TestPushDotSegments prometheus/push/push_test.go
"""
    result = _run(tag, script, user="root")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == "commits=1 remotes=0"
    assert lines[1] == "0"
    assert lines[2:4] == ["offline proof passed", "leak check passed"]
    assert lines[4:6] == ["root 644"] * 2
    assert lines[6] == "/var/tmp/agenteval-grade:/usr/sbin/nologin"
    assert lines[7:10] == ["root 755"] * 3
    assert lines[10] == f"{cases.get_repo_task(G1).repo.tree} ['agent_files', 'toolchains', 'tree']"
    assert lines[11] == "1"  # the base: the test as it was before the PR renamed it


@pytest.mark.docker
def test_toolchain_jvm_maven_is_offline_by_default() -> None:
    """/etc/mavenrc is sourced and puts Maven offline: resolving a missing plugin fails
    with Maven's offline message (not a network error), and only MAVEN_SKIP_RC=1 (the
    base image's prefetch) turns it back online."""
    goal = "-Dmaven.repo.local=/tmp/m2 org.apache.maven.plugins:maven-help-plugin:3.5.1:help"
    script = f"""
mvn -v
cat /etc/mavenrc
cd /tmp && mvn -B {goal} 2>&1 | grep -c 'in offline mode'
MAVEN_SKIP_RC=1 mvn -B {goal} 2>&1 | grep -c 'in offline mode'
"""
    tag = _built("toolchain-jvm")
    result = _run(tag, script)
    repo = cases.load_repo_definitions()["keycloak"]
    lines = result.stdout.splitlines()
    assert lines[0].startswith(f"Apache Maven {repo.toolchain['maven']} "), result.stdout
    assert any(line.startswith(f"Java version: {repo.toolchain['java']}.") for line in lines)
    assert 'MAVEN_ARGS="--offline ${MAVEN_ARGS:-}"' in lines
    assert lines[-2:] == ["1", "0"], result.stdout


@pytest.mark.docker
def test_k1_prepare_runs_as_grader_offline() -> None:
    """The K1 grade's prepare command, as the grader runs it (system Maven, grader
    settings, a fresh local repository over the root-owned seed), as user grader in a
    copy of pristine-ws, with the network off."""
    from agenteval.scorers.repo_grade import GRADE_DIR, grader_argv, grader_env

    task = cases.get_repo_task(K1)
    assert task.grade.prepare is not None
    argv = grader_argv(task.grade.prepare, GRADE_DIR)
    env = " ".join(f"{k}={v}" for k, v in sorted(grader_env("junit", GRADE_DIR).items()))
    script = f"""
set -e
cp -a --no-preserve=ownership /opt/agenteval/pristine-ws {GRADE_DIR}/ws
mkdir -p {GRADE_DIR}/home {GRADE_DIR}/m2
chown -R grader:grader {GRADE_DIR}/ws {GRADE_DIR}/home {GRADE_DIR}/m2
cd {GRADE_DIR}/ws
setpriv --reuid=grader --regid=grader --init-groups env -i PATH=/usr/bin:/bin {env} \
  {" ".join(argv)} > /tmp/prepare.log 2>&1 || {{ tail -c 3000 /tmp/prepare.log; exit 1; }}
grep -c 'BUILD SUCCESS' /tmp/prepare.log
stat -c %U model/infinispan/target/classes
ls {GRADE_DIR}/m2/org/keycloak | wc -l
"""
    result = _run(_built("k1-task"), script, user="root")
    assert result.returncode == 0, result.stdout + result.stderr
    built, owner, installed = result.stdout.splitlines()[-3:]
    assert (built, owner) == ("1", "grader")
    assert int(installed) >= 18
