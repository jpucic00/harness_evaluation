"""Repo task images (``agenteval repo build``): build contexts, context hashes, tags and
the builds.

Three images per task, each built FROM the one before (Dockerfiles in ``guest/images/``):

- toolchain ``agenteval/toolchain-<tool>:<ctx12>`` (``toolchain-go.Dockerfile``,
  ``toolchain-jvm.Dockerfile``), FROM the ``docker-ubuntu`` base image;
- repo base ``agenteval/repo-<repo>-base:<ctx12>`` (``repo-base.Dockerfile``): the
  repository at its commit, agent files stripped, dependencies prefetched, sealed, with
  the root-owned pristine copies and the ``grader`` user;
- task ``agenteval/repo-<repo>-task:<id>-<ctx12>`` (``repo-task.Dockerfile``): the task's
  ``base.patch`` applied and recompiled, sealed again, proven to grade offline and
  leak-checked.

A build context is an allowlist of files (``ImageSpec.files``) written to
``.agenteval/build/<tag>/``: never the repository root (so never ``.env``), never
``task.yaml``. ``ctx12`` is ``context_hash``: a sha256 over the context's files, the build
arguments and the parent's tag, whose own hash covers its parent down to the base image's
``provision.sh``. A changed script, patch, hidden test or parent therefore gives a new
tag, a tag present locally is current, and the hash is the same on every machine
(``admission.json`` pins it). Tags are derived without Docker, so a plan names the
images it needs before they exist. Builds never pull, and pass no ``--secret`` or
``--ssh``.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from agenteval.cases import (
    RepoDefinition,
    RepoTask,
    check_leak_allow,
    leak_allow_map,
    leak_deny_prefixes,
    leak_scan_input,
    load_repo_definitions,
    load_repo_tasks,
)
from agenteval.config import ConfigError, DockerSettings
from agenteval.environments.base import PROVISION_SCRIPT, Echo
from agenteval.environments.docker import DockerError, docker_available, image_exists, image_id

GUEST_DIR = Path(__file__).parents[1] / "guest"
IMAGES_DIR = GUEST_DIR / "images"
BUILD_FILES = IMAGES_DIR / "build"
LEAK_SCAN = GUEST_DIR / "scripts" / "leak_scan.py"
BUILD_ROOT = Path(".agenteval") / "build"
"""Assembled build contexts, relative to the current directory (gitignored)."""
ROOT_IMAGE = DockerSettings().image
"""What toolchain images are built FROM (``agenteval env build docker-ubuntu``)."""
CONTEXT_HASH_LABEL = "agenteval.context_hash"
BASE_PATCH = "base.patch"
REPO_JSON = "/etc/agenteval/repo.json"

ImageKind = Literal["toolchain", "base", "task"]
_NAME = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*")
"""A Docker repository path component (repo names and task ids go into tags)."""

BASE_SCRIPTS = ("fetch-source.sh", "strip-agent-files.sh", "seal-workspace.sh", "repo_json.py")
TASK_SCRIPTS = (
    "seal-workspace.sh",
    "clean-outputs.sh",
    "sync_pristine.py",
    "repo_json.py",
    "offline-proof.sh",
)


@dataclass(frozen=True)
class Toolchain:
    tool: str
    dockerfile: str
    files: tuple[str, ...]
    """``build/`` files copied to the context root."""
    versions: tuple[str, ...]
    """``repo.yaml`` toolchain keys, passed as ``<KEY>_VERSION`` build arguments."""
    prefetch_env: str
    """Online settings for the base image's prefetch step only (the toolchain image
    defaults to offline)."""


TOOLCHAINS: dict[str, Toolchain] = {
    "go_json": Toolchain(
        "go",
        "toolchain-go.Dockerfile",
        ("go.env", "go.sha256"),
        ("go",),
        "GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org",
    ),
    "junit": Toolchain(
        "jvm",
        "toolchain-jvm.Dockerfile",
        ("mavenrc", "grader-settings.xml", "maven.sha512"),
        ("java", "maven"),
        "MAVEN_SKIP_RC=1",
    ),
}
"""Toolchain image per grade runner."""


@dataclass(frozen=True)
class ImageSpec:
    kind: ImageKind
    tag: str
    parent: str
    """The image this one is built FROM (a tag: BuildKit cannot resolve local image IDs)."""
    files: Mapping[str, bytes]
    """The build context: relative path -> content (``Dockerfile`` included)."""
    args: Mapping[str, str]
    """Build arguments besides ``PARENT_IMAGE``."""
    context_hash: str


@dataclass(frozen=True)
class BuiltImage:
    kind: ImageKind
    tag: str
    context_hash: str
    image_id: str | None
    built: bool
    """False when the tag already existed and was kept."""
    tree: str | None = None
    """Task images: the sealed tree in ``/etc/agenteval/repo.json``."""
    task_id: str | None = None


def context_hash(files: Mapping[str, bytes], parent: str, args: Mapping[str, str]) -> str:
    """12 hex digits of a sha256 over the context files (path and content), the build
    arguments and the parent's tag."""
    digest = {
        "parent": parent,
        "args": dict(args),
        "files": {path: hashlib.sha256(content).hexdigest() for path, content in files.items()},
    }
    return hashlib.sha256(json.dumps(digest, sort_keys=True).encode()).hexdigest()[:12]


def _name(value: str, what: str) -> str:
    if not _NAME.fullmatch(value):
        raise ConfigError(f"{what} {value!r} cannot be used in an image tag (lowercase a-z0-9._-)")
    return value


def toolchain_tag(tool: str, ctx_hash: str) -> str:
    return f"agenteval/toolchain-{_name(tool, 'toolchain')}:{ctx_hash}"


def base_tag(repo: str, ctx_hash: str) -> str:
    return f"agenteval/repo-{_name(repo, 'repo name')}-base:{ctx_hash}"


def task_tag(repo: str, task_id: str, ctx_hash: str) -> str:
    return f"agenteval/repo-{_name(repo, 'repo name')}-task:{_name(task_id, 'task id')}-{ctx_hash}"


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as ex:
        raise ConfigError(f"build file {path}: {ex.strerror}") from ex


def toolchain_spec(repo: RepoDefinition) -> ImageSpec:
    toolchain = TOOLCHAINS.get(repo.runner)
    if toolchain is None:
        raise ConfigError(f"repo '{repo.name}': no toolchain image for runner '{repo.runner}'")
    missing = [k for k in toolchain.versions if k not in repo.toolchain]
    if missing:
        raise ConfigError(f"repo '{repo.name}': toolchain needs versions for {missing}")
    files = {"Dockerfile": _read(IMAGES_DIR / toolchain.dockerfile)}
    files |= {name: _read(BUILD_FILES / name) for name in toolchain.files}
    args = {"PROVISION_SHA256": hashlib.sha256(_read(PROVISION_SCRIPT)).hexdigest()}
    args |= {f"{k.upper()}_VERSION": repo.toolchain[k] for k in toolchain.versions}
    ctx_hash = context_hash(files, ROOT_IMAGE, args)
    return ImageSpec(
        "toolchain", toolchain_tag(toolchain.tool, ctx_hash), ROOT_IMAGE, files, args, ctx_hash
    )


def base_spec(repo: RepoDefinition, commit: str | None = None) -> ImageSpec:
    """The repo base image at ``commit`` (default: the repo's shared commit)."""
    parent = toolchain_spec(repo)
    files = {"Dockerfile": _read(IMAGES_DIR / "repo-base.Dockerfile")}
    files |= {f"build/{name}": _read(BUILD_FILES / name) for name in BASE_SCRIPTS}
    files["repo/prefetch.sh"] = _read(repo.directory / repo.prefetch)
    args = {
        "UPSTREAM": repo.upstream,
        "COMMIT": commit or repo.commit,
        "AGENT_FILES": repo.agent_files,
        "TOOLCHAINS": json.dumps(repo.toolchain, sort_keys=True, separators=(",", ":")),
        "PREFETCH_ENV": TOOLCHAINS[repo.runner].prefetch_env,
    }
    ctx_hash = context_hash(files, parent.tag, args)
    return ImageSpec("base", base_tag(repo.name, ctx_hash), parent.tag, files, args, ctx_hash)


def _grade_files(task: RepoTask) -> dict[str, str]:
    """``grade/`` for the offline proof: the grade commands as the grader runs them, the
    grader environment and the hidden test paths."""
    from agenteval.scorers.repo_grade import GRADE_DIR, grader_argv, grader_env  # inspect_ai

    grade = task.grade
    commands = [*([grade.prepare] if grade.prepare else []), *grade.f2p_commands]
    commands += grade.p2p_commands
    env = grader_env(grade.runner, GRADE_DIR)
    hidden = [rel.split("/", 1)[1] for rel in grade.hidden_tests]
    return {
        "grade/commands": "".join(f"{shlex.join(grader_argv(c, GRADE_DIR))}\n" for c in commands),
        "grade/env": "".join(f"{k}={v}\n" for k, v in sorted(env.items())),
        "grade/hidden": "".join(f"{rel}\n" for rel in hidden),
    }


def _base_commit(task: RepoTask, repo: RepoDefinition) -> str | None:
    """The commit of the task's base image: its own for ``per-base``, else None (the
    repo's shared commit, which ``revert-at-shared`` tasks must name)."""
    if task.base is None:
        return None
    if task.base.strategy == "per-base":
        return task.base.commit
    if task.base.commit != repo.commit:
        raise ConfigError(
            f"repo task '{task.id}': base.commit {task.base.commit} is not the shared "
            f"commit {repo.commit} of repo '{repo.name}' (strategy revert-at-shared)"
        )
    return None


def task_spec(task: RepoTask, repo: RepoDefinition) -> ImageSpec:
    if task.repo.name != repo.name:
        raise ConfigError(f"repo task '{task.id}' belongs to repo '{task.repo.name}'")
    agent_files = task.repo.agent_files or repo.agent_files
    if agent_files != repo.agent_files:
        raise ConfigError(
            f"repo task '{task.id}': agent_files {agent_files} differs from the repo's "
            f"{repo.agent_files}; one base image serves every task of a repo"
        )
    try:
        check_leak_allow(task, repo)
    except ValueError as ex:
        raise ConfigError(str(ex)) from None
    parent = base_spec(repo, _base_commit(task, repo))
    directory = task.directory
    files = {
        "Dockerfile": _read(IMAGES_DIR / "repo-task.Dockerfile"),
        BASE_PATCH: _read(directory / BASE_PATCH),
        "solution.patch": _read(directory / task.solution),
        "leak-ids.json": leak_scan_input(
            task.grade.leak_identifiers,
            leak_allow_map(task.grade),
            leak_deny_prefixes(task.grade.runner, repo.own_artifacts),
        ),
        "repo/recompile.sh": _read(repo.directory / repo.recompile),
        "build/leak_scan.py": _read(LEAK_SCAN),
    }
    files |= {rel: _read(directory / rel) for rel in task.grade.hidden_tests}
    files |= {name: text.encode() for name, text in _grade_files(task).items()}
    files |= {f"build/{name}": _read(BUILD_FILES / name) for name in TASK_SCRIPTS}
    args = {"RUNNER": task.grade.runner}
    ctx_hash = context_hash(files, parent.tag, args)
    tag = task_tag(repo.name, task.id, ctx_hash)
    return ImageSpec("task", tag, parent.tag, files, args, ctx_hash)


def repo_definition(name: str) -> RepoDefinition:
    repo = load_repo_definitions().get(name)
    if repo is None:
        raise ConfigError(f"unknown repo '{name}' (no cases/repos/{name}/repo.yaml)")
    return repo


def derived_task_image(task: RepoTask) -> str:
    """The task image tag ``agenteval repo build`` gives ``task``."""
    repo = load_repo_definitions().get(task.repo.name)
    if repo is None:
        raise ConfigError(
            f"repo task '{task.id}': no repo.image, and no cases/repos/{task.repo.name}/"
            "repo.yaml to derive the image from"
        )
    return task_spec(task, repo).tag


def assemble_context(spec: ImageSpec, root: Path | None = None) -> Path:
    """Write ``spec.files`` (only those) to ``<root>/.agenteval/build/<tag>/``, replacing
    an earlier copy; return the directory."""
    ctx = (root or Path.cwd()) / BUILD_ROOT / re.sub(r"[/:]", "_", spec.tag)
    if ctx.exists():
        shutil.rmtree(ctx)
    for rel, content in spec.files.items():
        parts = PurePosixPath(rel).parts
        if not parts or PurePosixPath(rel).is_absolute() or ".." in parts:
            raise ValueError(f"bad build context path {rel!r}")
        path = ctx.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return ctx


def build_command(spec: ImageSpec, ctx: Path, *, force: bool = False) -> list[str]:
    """``docker build`` for ``spec`` from the assembled ``ctx``: labelled with the context
    hash, never pulling; task images build with the network off."""
    cmd = [
        "docker",
        "build",
        "--tag",
        spec.tag,
        "--label",
        f"{CONTEXT_HASH_LABEL}={spec.context_hash}",
        "--build-arg",
        f"PARENT_IMAGE={spec.parent}",
    ]
    for key, value in sorted(spec.args.items()):
        cmd += ["--build-arg", f"{key}={value}"]
    if spec.kind == "task":
        cmd += ["--network", "none"]
    if force:
        cmd.append("--no-cache")
    cmd += ["--file", str(ctx / "Dockerfile"), str(ctx)]
    return cmd


def run_docker(cmd: Sequence[str]) -> int:
    """Run a docker command with its output on the terminal; the exit code."""
    docker = docker_available()
    if docker is None:
        raise DockerError("docker CLI not found on PATH")
    return subprocess.run([docker, *cmd[1:]], check=False).returncode


def image_tree(tag: str) -> str | None:
    """The sealed tree recorded in the image's ``repo.json`` (None when unreadable)."""
    docker = docker_available()
    if docker is None:
        return None
    cmd = [docker, "run", "--rm", "--pull", "never", "--network", "none"]
    cmd += ["--entrypoint", "cat", tag, REPO_JSON]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
        tree = json.loads(result.stdout).get("tree") if result.returncode == 0 else None
    except (subprocess.TimeoutExpired, json.JSONDecodeError, AttributeError):
        return None
    return tree if isinstance(tree, str) else None


def repo_tasks(repo: RepoDefinition, task_ids: Sequence[str] = ()) -> list[RepoTask]:
    """The repo's tasks (L1 first), or the named ones (each must belong to the repo)."""
    tasks = [t for t in load_repo_tasks() if t.repo.name == repo.name and t.repo.image is None]
    if not task_ids:
        return tasks
    known = {t.id: t for t in tasks}
    unknown = [i for i in task_ids if i not in known]
    if unknown:
        raise ConfigError(
            f"repo '{repo.name}' has no task {unknown} with a derived image; "
            f"available: {sorted(known)}"
        )
    return [known[i] for i in dict.fromkeys(task_ids)]


def repo_image_specs(repo: RepoDefinition, tasks: Sequence[RepoTask]) -> list[ImageSpec]:
    """Every image ``tasks`` need, parents first, each once."""
    specs = {spec.tag: spec for spec in (toolchain_spec(repo), base_spec(repo))}
    for task in tasks:
        base = base_spec(repo, _base_commit(task, repo))
        task_image = task_spec(task, repo)
        specs.setdefault(base.tag, base)
        specs.setdefault(task_image.tag, task_image)
    return list(specs.values())


def build_repo(
    name: str,
    task_ids: Sequence[str] = (),
    *,
    all_tasks: bool = False,
    force: bool = False,
    echo: Echo = print,
    run: Callable[[Sequence[str]], int] = run_docker,
    root: Path | None = None,
) -> list[BuiltImage]:
    """Build the toolchain and base images of repo ``name``, plus the task images of
    ``task_ids`` (or every task with ``all_tasks``). Existing tags are kept unless
    ``force`` (which also skips the layer cache). Task images report their sealed tree."""
    repo = repo_definition(name)
    tasks = repo_tasks(repo, task_ids) if task_ids or all_tasks else []
    if not image_exists(ROOT_IMAGE):
        raise ConfigError(
            f"base image {ROOT_IMAGE} is not built: run `agenteval env build docker-ubuntu`"
        )
    task_of = {task_spec(t, repo).tag: t.id for t in tasks}
    built: list[BuiltImage] = []
    for spec in repo_image_specs(repo, tasks):
        if not force and image_exists(spec.tag):
            echo(f"{spec.kind} image {spec.tag}: present")
            done = False
        else:
            echo(f"{spec.kind} image {spec.tag}: building")
            ctx = assemble_context(spec, root)
            code = run(build_command(spec, ctx, force=force))
            if code != 0:
                raise DockerError(f"docker build of {spec.tag} failed with exit code {code}")
            done = True
        built.append(
            BuiltImage(
                spec.kind,
                spec.tag,
                spec.context_hash,
                image_id(spec.tag),
                done,
                image_tree(spec.tag) if spec.kind == "task" else None,
                task_of.get(spec.tag),
            )
        )
    return built


@dataclass(frozen=True)
class ImageRow:
    kind: ImageKind
    tag: str
    context_hash: str
    image_id: str | None
    task_id: str | None


def repo_images(names: Sequence[str] = ()) -> list[ImageRow]:
    """Every image the repos' tasks need (all repos by default), built or not."""
    repos = load_repo_definitions()
    rows: list[ImageRow] = []
    for name in names or sorted(repos):
        repo = repo_definition(name)
        tasks = repo_tasks(repo)
        task_of = {task_spec(t, repo).tag: t.id for t in tasks}
        for spec in repo_image_specs(repo, tasks):
            tag = spec.tag
            rows.append(
                ImageRow(spec.kind, tag, spec.context_hash, image_id(tag), task_of.get(tag))
            )
    return rows
