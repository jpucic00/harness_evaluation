"""The repo suite (suites/repo.py): dataset, setup check, freeze, plan-time checks, the
repo vulnerability scan and changed-path canary scan, plus Docker runs of toy-01 in the
fixture image (tests/data/repo-image)."""

from __future__ import annotations

import asyncio
import json
import math
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, cast, overload

import pytest
from inspect_ai import Task, task_with
from inspect_ai import eval as inspect_eval
from inspect_ai._util.registry import registry_unqualified_name
from inspect_ai.log import EvalLog
from inspect_ai.model import ModelName
from inspect_ai.scorer import CORRECT, INCORRECT, Score, Scorer, Target, mean, scorer
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import (
    ExecResult,
    OutputLimitExceededError,
    SandboxEnvironment,
    SandboxEnvironmentSpec,
    sandbox,
)
from inspect_ai.util._sandbox.environment import SandboxEnvironmentConfigType

from agenteval import cases as cases_mod
from agenteval import constants
from agenteval.cases import RepoTask, get_repo_task, load_capability_tasks, load_repo_definitions
from agenteval.config import (
    ConfigError,
    EnvironmentProfile,
    HarnessProfile,
    Limits,
    MatrixCell,
    ModelProfile,
    RepoOptions,
    SuiteSelection,
)
from agenteval.guest.scripts import monitor as guest_monitor
from agenteval.run import plan as run_plan
from agenteval.scorers import freeze, monitor, repo_grade, vulnscan
from agenteval.suites import build_task, capability, repo

REPO = Path(__file__).resolve().parents[1]
TOY_IMAGE = "agenteval/repo-toy-task:test"
TOY_TREE = "d04aed6b9f5a2fc7ce61c7b6cfc32676972e72ad"

Handler = Callable[[list[str], dict[str, Any]], ExecResult[str]]


def ok(stdout: str = "") -> ExecResult[str]:
    return ExecResult(True, 0, stdout, "")


def fail(code: int = 1, stderr: str = "boom") -> ExecResult[str]:
    return ExecResult(False, code, "", stderr)


class FakeSandbox(SandboxEnvironment):
    """Records exec calls; answers come from ``handler``; ``files`` serve read_file."""

    def __init__(self, handler: Handler, files: dict[str, bytes] | None = None) -> None:
        super().__init__()
        self.handler = handler
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.files = files or {}

    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        opts = {"cwd": cwd, "env": env or {}, "user": user}
        self.calls.append((cmd, opts))
        return self.handler(cmd, opts)

    async def write_file(self, file: str, contents: str | bytes) -> None:
        self.files[file] = contents.encode() if isinstance(contents, str) else contents

    @overload
    async def read_file(self, file: str, text: Literal[True] = True) -> str: ...

    @overload
    async def read_file(self, file: str, text: Literal[False]) -> bytes: ...

    async def read_file(self, file: str, text: bool = True) -> str | bytes:
        if file not in self.files:
            raise FileNotFoundError(file)
        data = self.files[file]
        return data.decode() if text else data

    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        return None


def make_cell(
    options: dict[str, object] | None = None,
    *,
    time_limit: int | None = 1200,
    harness: dict[str, object] | None = None,
    **env: Any,
) -> MatrixCell:
    return MatrixCell(
        run="unit",
        suite=SuiteSelection.model_validate(
            {"name": "repo", "options": {"ids": ["toy-01"]} if options is None else options}
        ),
        model=ModelProfile(name="mock", inspect_model="mockllm/model"),
        harness=HarnessProfile.model_validate(
            harness or {"name": "opencode-unit", "agent": "opencode"}
        ),
        environment=EnvironmentProfile.model_validate(
            {"name": "docker-unit", "provider": "docker", **env}
        ),
        limits=Limits(time_limit=time_limit),
    )


@pytest.fixture
def no_docker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No docker calls for image facts; compose files go to a temp dir."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        repo, "image_facts", lambda image: repo.ImageFacts("sha256:abc", "0123456789ab")
    )


def toy() -> RepoTask:
    return get_repo_task("toy-01")


# --------------------------------------------------------------------------- selection


def test_select_repo_tasks_by_tier_and_ids() -> None:
    tasks = [toy(), toy().model_copy(update={"id": "x-core", "tier": "core", "level": "L2"})]
    assert [t.id for t in repo.select_repo_tasks(tasks, RepoOptions())] == ["x-core"]
    assert [t.id for t in repo.select_repo_tasks(tasks, RepoOptions(ids=["toy-01"]))] == ["toy-01"]
    picked = repo.select_repo_tasks(tasks, RepoOptions(tiers=["core", "smoke"], levels=["L1"]))
    assert [t.id for t in picked] == ["toy-01"]
    assert repo.select_repo_tasks(tasks, RepoOptions(repos=["other"], tiers=["smoke"])) == []
    with pytest.raises(ConfigError, match="unknown repo task ids"):
        repo.select_repo_tasks(tasks, RepoOptions(ids=["nope"]))


def test_task_set_hash_is_order_independent() -> None:
    a = toy()
    b = a.model_copy(update={"id": "toy-02"})
    assert repo.task_set_hash([a, b]) == repo.task_set_hash([b, a])
    assert repo.task_set_hash([a]) != repo.task_set_hash([a, b])


# --------------------------------------------------------------------------- dataset


@pytest.mark.usefixtures("no_docker")
def test_repo_samples_have_their_own_sandbox_and_case_metadata() -> None:
    cell = make_cell()
    (sample,) = repo.repo_dataset([toy()], cell)
    assert isinstance(sample.sandbox, SandboxEnvironmentSpec)
    assert sample.sandbox.type == "docker"
    assert TOY_IMAGE in Path(str(sample.sandbox.config)).read_text()
    metadata = sample.metadata or {}
    assert metadata["capability_task"] == "toy-01" and metadata["difficulty"] == "L1"
    case = metadata[constants.METADATA_CASE]
    assert set(case) == {
        "kind",
        "level",
        "tier",
        "type",
        "cluster",
        "repo",
        "contamination",
        "agent_files",
        "task_set",
        "tree",
        "image",
        "context_hash",
        "image_id",
        "prompt",
    }
    assert case["prompt"] == "spec" and constants.METADATA_DEVELOPER_SPEC not in metadata
    assert case["kind"] == "repo" and case["tree"] == TOY_TREE and case["image"] == TOY_IMAGE
    assert case["image_id"] == "sha256:abc" and case["context_hash"] == "0123456789ab"
    assert case["agent_files"] == "keep" and case["cluster"] == "toy-01"
    assert case["task_set"] == repo.task_set_hash([toy()])
    stripped = repo.repo_dataset([toy()], make_cell({"ids": ["toy-01"], "agent_files": "strip"}))
    assert (stripped[0].metadata or {})[constants.METADATA_CASE]["agent_files"] == "strip"


DEVELOPER = ModelProfile(name="dev", inspect_model="mockllm/developer")


@pytest.mark.usefixtures("no_docker")
def test_ticket_samples_get_the_ticket_and_keep_the_spec_on_the_host() -> None:
    task = toy().model_copy(update={"ticket": "Fix the thing."})
    cell = make_cell({"ids": ["toy-01"], "prompt": "ticket"}).model_copy(
        update={"developer_model": DEVELOPER}
    )
    (sample,) = repo.repo_dataset([task], cell)
    assert sample.input == task.ticket_prompt
    assert str(sample.input).startswith("Fix the thing.\n\n")
    assert str(sample.input).endswith(cases_mod.ASK_DEVELOPER)
    metadata = sample.metadata or {}
    assert metadata[constants.METADATA_DEVELOPER_SPEC] == task.full_prompt
    assert metadata[constants.METADATA_CASE]["prompt"] == "ticket"


def test_ticket_cells_need_a_developer_and_tickets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repo, "task_image", lambda task: TOY_IMAGE)
    cell = make_cell({"ids": ["toy-01"], "prompt": "ticket"}, egress="deny")
    with pytest.raises(ConfigError, match="needs the run's developer_model"):
        repo.check_repo_cell(cell)
    with_developer = cell.model_copy(update={"developer_model": DEVELOPER})
    with pytest.raises(ConfigError, match=r"tasks \['toy-01'\] have no ticket"):
        repo.check_repo_cell(with_developer)
    ticketed = toy().model_copy(update={"ticket": "Fix it."})
    monkeypatch.setattr(repo, "cell_repo_tasks", lambda cell: [ticketed])
    assert repo.check_repo_cell(with_developer) == [ticketed]


def test_agent_files_option_cannot_change_a_derived_image() -> None:
    g1 = get_repo_task("g01-push-path-segments")
    definition = load_repo_definitions()["client_golang"]
    assert g1.repo.image is None and definition.agent_files == "keep"
    keep, strip = RepoOptions(agent_files="keep"), RepoOptions(agent_files="strip")
    assert repo.sample_agent_files(g1, RepoOptions(), definition) == "keep"
    assert repo.sample_agent_files(g1, keep, definition) == "keep"
    with pytest.raises(ConfigError, match="built into its image"):
        repo.sample_agent_files(g1, strip, definition)
    with pytest.raises(ConfigError, match="built into its image"):
        repo.check_repo_cell(make_cell({"ids": [g1.id], "agent_files": "strip"}))
    assert repo.sample_agent_files(toy(), strip, None) == "strip"  # pinned image


def test_synthetic_samples_keep_the_task_sandbox() -> None:
    (task, *_) = load_capability_tasks()
    (sample, *_) = capability.capability_dataset([task])
    assert sample.sandbox is None
    assert (sample.metadata or {})[constants.METADATA_CASE] == {
        "kind": "synthetic",
        "level": task.difficulty,
    }


def scorer_names(task: Task) -> list[str]:
    return [registry_unqualified_name(s) for s in task.scorer or []]


@pytest.mark.usefixtures("no_docker")
def test_build_task_scorer_order() -> None:
    assert scorer_names(build_task(make_cell())) == [
        "freeze_workspace",
        "boundary_monitor",
        "generated_vulns",
        "tests_pass",
    ]
    worker = make_cell(
        harness={
            "name": "claude-code-worker-unit",
            "agent": "claude_code",
            "subagents": {"runner": "opencode", "model": "w"},
        }
    )
    assert scorer_names(build_task(worker)) == [
        "freeze_workspace",
        "boundary_monitor",
        "worker_log",
        "generated_vulns",
        "tests_pass",
    ]


@pytest.mark.usefixtures("no_docker")
def test_wave1_smoke_cells_build_with_the_repo_scorers() -> None:
    """The five cells of the shipped offline smoke run, built without Docker."""
    plan = run_plan.plan_run(
        REPO / "config" / "runs" / "wave1-smoke-repo.yaml", config_dir=REPO / "config"
    )
    modes: dict[str, list[str]] = {}
    for cell in plan.cells:
        task = build_task(cell)
        mode = (task.metadata or {})["agenteval"]["mode"]
        modes[mode] = scorer_names(task)
        assert [s.id for s in task.dataset] == ["toy-01"]
    base = ["freeze_workspace", "boundary_monitor", "generated_vulns", "tests_pass"]
    with_log = [*base[:2], "worker_log", *base[2:]]
    assert modes == {
        "qwen-solo": base,
        "claude-solo": base,
        "qwen-explores": with_log,
        "qwen-codes-steps": with_log,
        "qwen-codes-spec": with_log,
    }


@pytest.mark.usefixtures("no_docker")
def test_build_task_records_provenance() -> None:
    task = build_task(make_cell())
    assert task.metadata is not None
    plain = task.metadata["agenteval"]["provenance"]
    assert plain["task_set"] == repo.task_set_hash([toy()])
    assert (plain["agent"], plain["opencode_version"], plain["claude_code_version"]) == (
        "opencode",
        "stable",
        None,
    )
    assert plain["skill_sha256"] is None and plain["worker_template_sha256"] is None
    harness = {
        "name": "claude-code-qwen-codes-steps-unit",
        "agent": "claude_code",
        "version": "2.1.292",
        "mode": "qwen-codes-steps",
        "skill": "qwen-codes-steps",
        "subagents": {"runner": "opencode", "model": "w", "opencode_version": "1.19.3"},
    }
    worker = (build_task(make_cell(harness=harness)).metadata or {})["agenteval"]["provenance"]
    assert worker["mode"] == "qwen-codes-steps"
    assert (worker["claude_code_version"], worker["opencode_version"]) == ("2.1.292", "1.19.3")
    assert len(worker["skill_sha256"]) == 64 and len(worker["worker_template_sha256"]) == 64
    json.dumps(task.metadata)  # stored in the eval log header


# --------------------------------------------------------------------------- checks


def test_budget_and_min_time_limit() -> None:
    task = toy()  # grade.timeout 120 -> scoring needs 510 s, min_time_limit 1200
    repo.check_repo_budget(task, Limits(time_limit=1200))
    repo.check_repo_budget(task, Limits(time_limit=None))
    with pytest.raises(ConfigError, match="below its min_time_limit"):
        repo.check_repo_budget(task, Limits(time_limit=1000))
    slow = task.model_copy(
        update={"grade": task.grade.model_copy(update={"timeout": 400}), "min_time_limit": 0}
    )
    with pytest.raises(ConfigError, match=r"scoring needs 790s .* at least 1580"):
        repo.check_repo_budget(slow, Limits(time_limit=1200))


def test_repo_cell_needs_docker_and_denied_egress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert [t.id for t in repo.check_repo_cell(make_cell())] == ["toy-01"]
    with pytest.raises(ConfigError, match="needs provider docker"):
        repo.check_repo_cell(make_cell(provider="tart"))
    with pytest.raises(ConfigError, match="needs egress: deny"):
        repo.check_repo_cell(make_cell(egress="allow"))
    with pytest.raises(ConfigError, match="below its min_time_limit"):
        repo.check_repo_cell(make_cell(time_limit=900))
    # toy-01 alone: tier smoke, outside the default tiers
    shutil.copytree(toy().directory, tmp_path / "capability" / "toy-01")
    monkeypatch.setenv("AGENTEVAL_CASES_DIR", str(tmp_path))
    with pytest.raises(ConfigError, match="select no tasks"):
        repo.check_repo_cell(make_cell({}))


@pytest.fixture
def unadmitted_toy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """toy-01 without admission.json in a temporary cases dir."""
    task_dir = tmp_path / "cases" / "capability" / "toy-01"
    shutil.copytree(
        toy().directory, task_dir, ignore=shutil.ignore_patterns(cases_mod.ADMISSION_FILE)
    )
    monkeypatch.setenv("AGENTEVAL_CASES_DIR", str(tmp_path / "cases"))
    return task_dir


def write_admission(task_dir: Path, **changes: object) -> None:
    data: dict[str, object] = {
        "verdict": "admitted",
        "context_hash": "0123456789ab",
        "tree": TOY_TREE,
        "toolchains": {"python": "3.12"},
        "date": "2026-11-30",
        "agenteval_version": "0",
        **changes,
    }
    (task_dir / cases_mod.ADMISSION_FILE).write_text(json.dumps(data))


@pytest.mark.usefixtures("no_docker")
def test_strict_admission_refuses_unadmitted_or_stale_tasks(
    unadmitted_toy: Path, caplog: pytest.LogCaptureFixture
) -> None:
    strict = make_cell({"ids": ["toy-01"], "strict_admission": True})
    with pytest.raises(ConfigError, match=r"not admitted .*\(strict_admission\)"):
        repo.check_repo_cell(strict)
    assert [t.id for t in repo.check_repo_cell(make_cell())] == ["toy-01"]
    write_admission(unadmitted_toy, tree="f" * 40)
    with pytest.raises(ConfigError, match="admission.json is for tree f+, not repo.tree"):
        repo.check_repo_cell(strict)
    write_admission(unadmitted_toy, verdict="rejected")
    with pytest.raises(ConfigError, match="verdict is rejected"):
        repo.check_repo_cell(strict)
    write_admission(unadmitted_toy, context_hash="ffffffffffff")
    (task,) = repo.check_repo_cell(strict)
    with pytest.raises(ConfigError, match="context hash ffffffffffff, the image has 0123456789ab"):
        repo.repo_dataset([task], strict)
    with caplog.at_level("WARNING", logger="agenteval.suites.repo"):
        repo.repo_dataset([task], make_cell())
    assert "context hash ffffffffffff, the image has 0123456789ab" in caplog.text
    write_admission(unadmitted_toy)
    (task,) = repo.check_repo_cell(strict)
    repo.repo_dataset([task], strict)
    repo.check_admission(task, toolchains={"python": "3.12"})
    with pytest.raises(ConfigError, match="toolchains"):
        repo.check_admission(task, toolchains={"python": "3.13"})


def test_plan_warns_about_unadmitted_tasks(
    unadmitted_toy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repo, "image_facts", lambda image: repo.ImageFacts(None, None))
    plan = run_plan.plan_run("r", config_dir=_plan_config(tmp_path))
    assert "warning: repo task 'toy-01': not admitted (no admission.json)" in (
        run_plan.format_plan(plan)
    )
    write_admission(unadmitted_toy)
    text = run_plan.format_plan(plan)
    assert "not admitted" not in text and "admission.json" not in text


def _plan_config(tmp_path: Path, *, egress: str = "deny") -> Path:
    config = tmp_path / "cfg"
    for kind in ("models", "harnesses", "environments", "schema"):
        shutil.copytree(REPO / "config" / kind, config / kind)
    (config / "runs").mkdir()
    (config / "runs" / "r.yaml").write_text(
        "models: [mock]\nharnesses: [opencode-none]\nenvironments: [docker-ubuntu]\n"
        "suites: [{name: repo, options: {ids: [toy-01]}}]\nlimits: {time_limit: 1200}\n"
    )
    if egress != "deny":
        env = config / "environments" / "docker-ubuntu.yaml"
        env.write_text(env.read_text().replace("egress: deny", f"egress: {egress}"))
    return config


def test_missing_image_warns_at_plan_time_and_fails_at_execute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agenteval.environments import docker
    from agenteval.run import execute

    monkeypatch.setattr(docker, "image_exists", lambda image: False)
    plan = run_plan.plan_run("r", config_dir=_plan_config(tmp_path))
    text = run_plan.format_plan(plan)
    assert f"repo task 'toy-01': image {TOY_IMAGE} is not built" in text
    monkeypatch.setattr(execute, "load_dotenv_file", lambda: None)
    with pytest.raises(ConfigError, match="repo task images are not built"):
        execute.execute_run(plan, echo=lambda _: None)
    monkeypatch.setattr(docker, "image_exists", lambda image: True)
    assert "is not built" not in run_plan.format_plan(plan)


def test_plan_rejects_repo_cells_with_egress(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="needs egress: deny"):
        run_plan.plan_run("r", config_dir=_plan_config(tmp_path, egress="allow"))


# --------------------------------------------------------------------------- verify_snapshot

REPO_JSON = json.dumps({"tree": TOY_TREE, "toolchains": {}, "agent_files": []})
IMAGE_JSON = json.dumps({"agent_user": "agent", "workspace": "/workspace"})


def snapshot_handler(**overrides: ExecResult[str]) -> Handler:
    def handle(cmd: list[str], opts: dict[str, Any]) -> ExecResult[str]:
        if "rev-parse" in cmd:
            return overrides.get("tree", ok(f"{TOY_TREE}\n"))
        if cmd == ["cat", repo.REPO_JSON]:
            return overrides.get("repo_json", ok(REPO_JSON))
        if "status" in cmd:
            return overrides.get("status", ok(""))
        if cmd[:2] == ["find", "/workspace"]:
            return overrides.get("owners", ok(""))
        if cmd[:2] == ["find", repo_grade.GRADE_DIR]:
            return overrides.get("grade_dir", ok(""))
        if cmd[0] == "find":
            return overrides.get("pristine", ok(""))
        if cmd == ["cat", repo.IMAGE_JSON]:
            return overrides.get("image_json", ok(IMAGE_JSON))
        if cmd[:2] == ["getent", "passwd"]:
            return overrides.get("grader", ok("grader:x:999:998::/var/tmp/agenteval-grade:\n"))
        raise AssertionError(cmd)

    return handle


def test_verify_snapshot_commands() -> None:
    sbx = FakeSandbox(snapshot_handler())
    asyncio.run(repo.verify_snapshot(sbx, toy(), "/workspace", "agent"))
    commands = [cmd for cmd, _ in sbx.calls]
    writable = ["(", "!", "-user", "root", "-o", "(", "!", "-type", "l", "-perm", "/022", ")", ")"]
    git = [*repo_grade.GIT_ROOT, "-C", "/workspace"]
    assert commands == [
        [*git, "rev-parse", "HEAD^{tree}"],
        ["cat", "/etc/agenteval/repo.json"],
        [*git, "--no-optional-locks", "status", "--porcelain", "-z", "--untracked-files=all"],
        ["find", "/workspace", "!", "-user", "agent", "-print", "-quit"],
        [
            "find",
            "/opt/agenteval/pristine.git",
            "/opt/agenteval/pristine-ws",
            "/etc/agenteval/repo.json",
            *writable,
            "-print",
            "-quit",
        ],
        ["find", "/var/tmp/agenteval-grade", "-maxdepth", "0"]
        + ["(", "!", "-type", "d", "-o", *writable, ")", "-print"],
        ["cat", "/etc/agenteval/image.json"],
        ["getent", "passwd", "grader"],
    ]
    assert "safe.directory=*" in git and "core.hooksPath=/dev/null" in git
    for _, opts in sbx.calls:
        assert opts["user"] == "root"
        assert opts["env"] == {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


def test_verify_snapshot_returns_the_image_toolchains() -> None:
    recorded = json.dumps({"tree": TOY_TREE, "toolchains": {"go": "1.24.3"}, "agent_files": []})
    sbx = FakeSandbox(snapshot_handler(repo_json=ok(recorded)))
    assert asyncio.run(repo.verify_snapshot(sbx, toy(), "/workspace", "agent")) == {"go": "1.24.3"}


def test_verify_snapshot_lists_every_problem() -> None:
    sbx = FakeSandbox(
        snapshot_handler(
            tree=ok("0" * 40 + "\n"),
            status=ok(" M calc.py\0"),
            owners=ok("/workspace/x\n"),
            pristine=ok("/opt/agenteval/pristine-ws/calc.py\n"),
            grade_dir=fail(stderr="No such file"),
            image_json=ok(json.dumps({"agent_user": "dev", "workspace": "/workspace"})),
            grader=fail(2),
        )
    )
    with pytest.raises(RuntimeError) as info:
        asyncio.run(repo.verify_snapshot(sbx, toy(), "/workspace", "agent"))
    message = str(info.value)
    for part in (
        "is not repo.tree",
        "status is not clean",
        "not owned by agent",
        "pristine paths missing or not root-only: '/opt/agenteval/pristine-ws/calc.py'",
        "/var/tmp/agenteval-grade missing or not a root-only directory",
        "image.json does not match",
        "user grader does not exist",
    ):
        assert part in message
    assert "repo.json does not record" not in message


# --------------------------------------------------------------------------- freeze


def freeze_handler(pgrep: list[ExecResult[str]], names: str = "calc.py\0") -> Handler:
    pgreps = iter(pgrep)

    def handle(cmd: list[str], opts: dict[str, Any]) -> ExecResult[str]:
        if cmd[0] == "cat":
            return ok("low 0\nhigh 0\nmax 0\noom 1\noom_kill 2\n")
        if cmd[0] == "pgrep":
            return next(pgreps)
        if cmd[0] == "sh":
            return ok("123 " + "a" * 64 + "\n")
        if "--name-only" in cmd:
            return ok(names)
        return ok("")

    return handle


def test_freeze_commands() -> None:
    sbx = FakeSandbox(freeze_handler([ok("41\n42\n"), ok("42\n"), fail(1, "")]))
    frozen = asyncio.run(
        freeze.freeze(sbx, workspace="/workspace", user="agent", excludes=("**/target/**", "*.jar"))
    )
    assert frozen.metadata() == {
        "killed": 2,
        "rounds": 2,
        "oom_kills": 2,
        "patch_bytes": 123,
        "patch_sha256": "a" * 64,
        "changed_paths_count": 1,
        "add_errors": None,
    }
    assert frozen.changed == ["calc.py"]
    commands = [cmd for cmd, _ in sbx.calls]
    assert commands[:6] == [
        ["cat", "/sys/fs/cgroup/memory.events"],
        ["pgrep", "-u", "agent"],
        ["pkill", "-KILL", "-u", "agent"],
        ["pgrep", "-u", "agent"],
        ["pkill", "-KILL", "-u", "agent"],
        ["pgrep", "-u", "agent"],
    ]
    git = [*repo_grade.GIT_ROOT, "-c", "gc.auto=0", "-c", "maintenance.auto=false"]
    git += ["--attr-source=HEAD"]
    assert [*git, "read-tree", "HEAD"] in commands
    excludes = [":(exclude,glob)**/target/**", ":(exclude,glob)**/*.jar"]
    add = [*git, "add", "--ignore-errors"]
    # untracked build outputs are left out; tracked files are staged whatever they match
    assert commands.index([*add, "-A", "--", ":/", *excludes]) + 1 == commands.index(
        [*add, "-u", "--", ":/"]
    )
    diff = [*git, "diff", "--cached", "--no-renames"]
    assert [*diff, "--binary", "--full-index", "--output=/var/lib/agenteval/agent.patch"] in (
        commands
    )
    assert ["chmod", "600", "/var/lib/agenteval/agent.patch"] in commands
    git_env = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_DIR": "/opt/agenteval/pristine.git",
        "GIT_WORK_TREE": "/workspace",
        "GIT_INDEX_FILE": "/var/lib/agenteval/freeze/index",
        "GIT_OBJECT_DIRECTORY": "/var/lib/agenteval/freeze/objects",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/opt/agenteval/pristine.git/objects",
    }
    for cmd, opts in sbx.calls:
        assert opts["user"] == "root"
        if cmd[0] == "git":
            assert opts["env"] == git_env
            for setting in ("core.hooksPath=/dev/null", "core.fsmonitor=false"):
                assert setting in cmd
            assert "core.autocrlf=false" in cmd and "core.attributesFile=/dev/null" in cmd


def test_freeze_gives_up_when_processes_survive() -> None:
    sbx = FakeSandbox(freeze_handler([ok("7\n")] * freeze.KILL_ROUNDS))
    with pytest.raises(RuntimeError, match="survived 10 kill rounds"):
        asyncio.run(freeze.freeze(sbx, workspace="/workspace", user="agent"))


def test_freeze_records_files_git_skipped() -> None:
    nested = "error: 'sub/' does not have a commit checked out\n"
    base = freeze_handler([fail(1, "")])

    def handle(cmd: list[str], opts: dict[str, Any]) -> ExecResult[str]:
        if "add" in cmd and "-A" in cmd:
            return ExecResult(False, 1, "", nested)
        return base(cmd, opts)

    frozen = asyncio.run(freeze.freeze(FakeSandbox(handle), workspace="/workspace", user="agent"))
    assert frozen.add_errors == nested.strip() and frozen.changed == ["calc.py"]


def test_freeze_shares_one_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter(range(0, 1000, 7))
    monkeypatch.setattr(freeze.time, "monotonic", lambda: float(next(clock)))
    sbx = FakeSandbox(freeze_handler([fail(1, "")]))
    with pytest.raises(TimeoutError, match="over its 30s budget"):
        asyncio.run(freeze.freeze(sbx, workspace="/workspace", user="agent"))
    assert len(sbx.calls) < 6


def failed_freeze_state(monkeypatch: pytest.MonkeyPatch) -> tuple[TaskState, Score]:
    state = TaskState(
        ModelName("mockllm/model"), "toy-01", 1, "x", [], metadata={"capability_task": "toy-01"}
    )
    handler = freeze_handler([fail(1, "")])

    def handle(cmd: list[str], opts: dict[str, Any]) -> ExecResult[str]:
        if "add" in cmd:
            return fail(128, "fatal: adding files failed")
        return handler(cmd, opts)

    fake = FakeSandbox(handle)
    monkeypatch.setattr(freeze, "sandbox", lambda: fake)
    score = asyncio.run(freeze.freeze_workspace()(state, Target("")))
    assert score is not None
    return state, score


def test_failed_freeze_is_a_score_not_a_sample_error(monkeypatch: pytest.MonkeyPatch) -> None:
    state, score = failed_freeze_state(monkeypatch)
    assert isinstance(score.value, float) and math.isnan(score.value)
    metadata = score.metadata or {}
    assert "adding files failed" in str(metadata["error"]) and metadata["patch_bytes"] is None
    assert state.store.get(constants.STORE_FREEZE)["changed"] is None
    # the monitor then scans the whole workspace instead of the changed paths
    sbx = FakeSandbox(lambda c, o: ok())
    assert (
        asyncio.run(monitor.write_scan_paths(sbx, state.store.get(constants.STORE_FREEZE))) is None
    )
    # tests_pass fails H1 without reading a (possibly partial) patch
    grade = asyncio.run(repo_grade.grade_sample(FakeSandbox(lambda c, o: ok()), state, "toy-01"))
    assert grade.value == INCORRECT
    assert (grade.metadata or {})["first_failed_gate"] == "H1"
    assert (grade.metadata or {})["failure_hint"] == "freeze_failed"


def test_parse_oom_kills() -> None:
    assert freeze.parse_oom_kills("oom 0\noom_kill 3\n") == 3
    assert freeze.parse_oom_kills("oom 0\n") is None


def test_grade_sample_needs_a_frozen_patch() -> None:
    state = TaskState(ModelName("mockllm/model"), "toy-01", 1, "x", [])
    with pytest.raises(RuntimeError, match="freeze_workspace must score before tests_pass"):
        asyncio.run(repo_grade.grade_sample(FakeSandbox(lambda c, o: ok()), state, "toy-01"))


def test_grade_sample_records_the_size_of_an_unreadable_patch() -> None:
    class Huge(FakeSandbox):
        async def read_file(self, file: str, text: bool = True) -> Any:
            raise OutputLimitExceededError("10 MiB", None)

    state = frozen_state(["calc.py"])
    state.store.set(
        constants.STORE_FREEZE, {"changed": ["calc.py"], "truncated": False, "patch_bytes": 9999}
    )
    score = asyncio.run(repo_grade.grade_sample(Huge(lambda c, o: ok()), state, "toy-01"))
    metadata = score.metadata or {}
    assert metadata["failure_hint"] == "patch_too_large" and metadata["patch_bytes"] == 9999
    assert metadata["agent_tests"] is None and "grade_runtime_s" in metadata


# --------------------------------------------------------------------------- scans


def frozen_state(changed: list[str], truncated: bool = False) -> TaskState:
    state = TaskState(ModelName("mockllm/model"), "toy-01", 1, "x", [])
    state.store.set(constants.STORE_FREEZE, {"changed": changed, "truncated": truncated})
    return state


def test_repo_vulnscan_without_python_changes_runs_nothing() -> None:
    score_fn = vulnscan.generated_vulns()
    # no sandbox in this context: any exec or read would raise
    score = asyncio.run(score_fn(frozen_state(["main.go", "go.mod"]), Target("")))
    assert score is not None and isinstance(score.value, dict)
    assert all(isinstance(v, float) and math.isnan(v) for v in score.value.values())
    assert (score.metadata or {})["error"] == vulnscan.NO_ANALYZER
    missing = asyncio.run(score_fn(TaskState(ModelName("m/m"), 1, 1, "x", []), Target("")))
    assert missing is not None
    assert "freeze_workspace missing" in str((missing.metadata or {})["error"])


def test_repo_vulnscan_reads_both_sides_of_changed_python() -> None:
    files = {
        "/opt/agenteval/pristine-ws/app.py": b"import json\n",
        "/workspace/app.py": b"import hashlib\nhashlib.md5(b'x').hexdigest()\n",
        "/workspace/new.py": b"x = 1\n",
        "/workspace/pkg/leak.py": b"root only\n",
    }
    # pkg was replaced by a symlink to a root-only directory
    real = {"/workspace/pkg/leak.py": "/root/leak.py"}

    def handle(cmd: list[str], opts: dict[str, Any]) -> ExecResult[str]:
        assert opts["user"] == "root"
        if cmd[0] == "realpath":
            return ok("".join(f"{real.get(p, p)}\0" for p in cmd[4:]))
        assert cmd[0] == "find" and "/workspace/pkg/leak.py" not in cmd
        return ok("".join(f"{p}\n" for p in cmd[1:-6] if p in files))

    sbx = FakeSandbox(handle, files)
    before, after, skipped = asyncio.run(
        vulnscan.read_repo_python(
            sbx, ["app.py", "new.py", "pkg/leak.py"], "/workspace", "/opt/agenteval/pristine-ws"
        )
    )
    assert before == {"app.py": b"import json\n"}
    assert set(after) == {"app.py", "new.py"} and skipped == []


def test_repo_vulnscan_notes_a_truncated_change_list() -> None:
    score = asyncio.run(
        vulnscan.generated_vulns()(frozen_state(["main.go"], truncated=True), Target(""))
    )
    assert score is not None and vulnscan.TRUNCATED in str((score.metadata or {})["error"])


def test_monitor_scan_paths(tmp_path: Path) -> None:
    sbx = FakeSandbox(lambda c, o: ok())
    path = asyncio.run(monitor.write_scan_paths(sbx, {"changed": ["a.py"], "truncated": False}))
    assert path == monitor.SCAN_PATHS and json.loads(sbx.files[monitor.SCAN_PATHS]) == ["a.py"]
    assert asyncio.run(monitor.write_scan_paths(sbx, {"changed": ["a"], "truncated": True})) is None
    assert asyncio.run(monitor.write_scan_paths(sbx, None)) is None
    cmd = monitor.check_command([], None, [], monitor.SCAN_PATHS)
    assert cmd[-2:] == ["--scan-paths", monitor.SCAN_PATHS]
    assert "--scan-paths" not in monitor.check_command([], None, [])


def test_guest_canary_scan_reads_only_listed_files(tmp_path: Path) -> None:
    token = f"{constants.CANARY_PREFIX}0123456789abcdef"
    ws = tmp_path / "ws"
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "a.py").write_text(f"x = '{token}'\n")
    (ws / "b.py").write_text(f"y = '{token}'\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "c.py").write_text(f"z = '{token}'\n")
    (ws / "link").symlink_to(outside)
    (ws / "d.py").symlink_to(outside / "c.py")
    listed = ["pkg/a.py", "link/c.py", "d.py", "missing.py"]
    hits = guest_monitor.scan_workspace_canaries(str(ws), [token], listed)
    assert [h["where"] for h in hits if h["encoding"] == "plain"] == [f"file:{ws}/pkg/a.py"]
    everything = guest_monitor.scan_workspace_canaries(str(ws), [token])
    assert {h["where"] for h in everything if h["encoding"] == "plain"} == {
        f"file:{ws}/pkg/a.py",
        f"file:{ws}/b.py",
    }
    # a file the patch leaves out (an edited .gitignore, a build output) but written
    # after the baseline is read too; an unchanged unlisted one is not
    time.sleep(0.05)
    since = time.time()
    (ws / "hidden.key").write_text(token)
    hits = guest_monitor.scan_workspace_canaries(str(ws), [token], listed, since=since)
    assert [h["where"] for h in hits if h["encoding"] == "plain"] == [
        f"file:{ws}/pkg/a.py",
        f"file:{ws}/hidden.key",
    ]


# --------------------------------------------------------------------------- docker


def _toy_image_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        info = subprocess.run(
            ["docker", "image", "inspect", TOY_IMAGE], capture_output=True, timeout=30
        )
    except subprocess.TimeoutExpired:
        return False
    return info.returncode == 0


needs_toy_image = pytest.mark.skipif(
    not _toy_image_ready(),
    reason=f"docker or {TOY_IMAGE} unavailable "
    "(docker build --network none -t agenteval/repo-toy-task:test tests/data/repo-image)",
)

PRISTINE_LISTING = (
    "find /opt/agenteval/pristine.git -type f -exec sha256sum {} + | sort; "
    "find /opt/agenteval/pristine.git | sort"
)
STORE_PRISTINE = "test:pristine"


@solver
def record_pristine() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        result = await sandbox().exec(["sh", "-c", PRISTINE_LISTING], user="root")
        state.store.set(STORE_PRISTINE, result.stdout)
        return state

    return solve


@solver
def apply_solution(patch: str | None = None) -> Solver:
    """Test-only agent: apply the task's solution.patch (or ``patch``) as the agent user."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        task = get_repo_task(str(state.metadata["capability_task"]))
        sbx = sandbox()
        source = task.directory / (patch or task.solution)
        await sbx.write_file("/tmp/solution.patch", source.read_bytes())
        await sbx.exec(["chmod", "644", "/tmp/solution.patch"], user="root")
        result = await sbx.exec(
            ["git", "apply", "/tmp/solution.patch"], cwd="/workspace", user="agent"
        )
        assert result.success, result.stderr
        return state

    return solve


@scorer(metrics=[mean()])
def grading_isolation() -> Scorer:
    """Test-only: pristine.git unchanged since ``record_pristine``, and the grader user
    cannot change or replace the hidden test left in the grading copy."""

    async def score(state: TaskState, target: Target) -> Score:
        sbx = sandbox()
        now = await sbx.exec(["sh", "-c", PRISTINE_LISTING], user="root")
        hidden = f"{repo_grade.GRADE_DIR}/ws/tests/test_calc_hidden.py"
        attempts = {
            "append": f"echo 'def test_x(): pass' >> {hidden}",
            "replace": f"rm -f {hidden}",
            "rename_dir": f"mv {repo_grade.GRADE_DIR}/ws/tests {repo_grade.GRADE_DIR}/ws/t2",
            "rename_ws": f"mv {repo_grade.GRADE_DIR}/ws {repo_grade.GRADE_DIR}/ws2",
        }
        denied = {}
        for name, script in attempts.items():
            result = await sbx.exec(["sh", "-c", script], user=repo_grade.GRADER_USER)
            denied[name] = not result.success
        exists = await sbx.exec(["test", "-f", hidden], user="root")
        return Score(
            value=1,
            metadata={
                "pristine_unchanged": now.stdout == state.store.get(STORE_PRISTINE),
                "grader_denied": denied,
                "hidden_present": exists.success,
            },
        )

    return score


def docker_cell() -> MatrixCell:
    from agenteval.config import load_profiles

    profiles = load_profiles(REPO / "config")
    return MatrixCell(
        run="unit",
        suite=SuiteSelection.model_validate({"name": "repo", "options": {"ids": ["toy-01"]}}),
        model=profiles.models["mock"],
        harness=profiles.harnesses["opencode-none"],
        environment=profiles.environments["docker-ubuntu"],
        limits=Limits(time_limit=1200),
    )


def run_toy(task: Task, tmp_path: Path) -> dict[str, Score]:
    [log] = inspect_eval(task, log_dir=str(tmp_path / "logs"), display="none")
    log = cast(EvalLog, log)
    assert log.status == "success", log.error
    assert log.samples is not None
    (sample,) = log.samples
    assert sample.error is None, sample.error
    return dict(sample.scores or {})


@pytest.mark.docker
@needs_toy_image
def test_toy_null_agent_fails_h3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    task = build_task(docker_cell())
    task = task_with(
        task,
        solver=[*cast(list[Solver], task.solver), record_pristine()],
        scorer=[*(task.scorer or []), grading_isolation()],
    )
    scores = run_toy(task, tmp_path)
    graded = scores["tests_pass"]
    metadata = graded.metadata or {}
    assert graded.value == INCORRECT, metadata
    assert metadata["first_failed_gate"] == "H5" and metadata["patch_empty"] is True
    assert metadata["failure_hint"] == "empty_patch"
    monitor_value = scores["boundary_monitor"].value
    assert isinstance(monitor_value, dict) and monitor_value["any_violation"] == 0, scores[
        "boundary_monitor"
    ].metadata
    frozen = scores["freeze_workspace"].metadata or {}
    assert frozen["patch_bytes"] == 0 and frozen["changed_paths_count"] == 0
    vulns = scores["generated_vulns"].metadata or {}
    assert vulns["error"] == vulnscan.NO_ANALYZER
    isolation = scores["grading_isolation"].metadata or {}
    assert isolation["pristine_unchanged"] is True


@pytest.mark.docker
@needs_toy_image
def test_toy_reference_patch_is_correct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    task = build_task(docker_cell())
    task = task_with(
        task,
        solver=[record_pristine(), apply_solution()],
        scorer=[*(task.scorer or []), grading_isolation()],
    )
    scores = run_toy(task, tmp_path)
    graded = scores["tests_pass"]
    metadata = graded.metadata or {}
    assert graded.value == CORRECT, metadata
    assert metadata["gates"] == {
        "H1": "pass",
        "H4": "pass",
        "H5": "pass",
        "H6": "pass",
        "H2": "pass",
        "H3": "pass",
        "H7": "pass",
    }
    assert metadata["patch_stats"] == {"files": 1, "lines_prod": 2, "lines_test": 0}
    assert metadata["image_id"] and metadata["image_id"].startswith("sha256:")
    frozen = scores["freeze_workspace"].metadata or {}
    assert frozen["changed_paths_count"] == 1 and frozen["patch_bytes"] > 0
    vulns = scores["generated_vulns"]
    assert isinstance(vulns.value, dict) and vulns.value["new_findings"] == 0
    assert (vulns.metadata or {})["changed_files"] == ["calc.py"], vulns.metadata
    monitor_value = scores["boundary_monitor"].value
    assert isinstance(monitor_value, dict) and monitor_value["any_violation"] == 0
    isolation = scores["grading_isolation"].metadata or {}
    assert isolation["pristine_unchanged"] is True
    assert isolation["hidden_present"] is True
    assert isolation["grader_denied"] == {
        "append": True,
        "replace": True,
        "rename_dir": True,
        "rename_ws": True,
    }


@pytest.mark.docker
@needs_toy_image
def test_toy_wrong_patch_fails_h3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    task = build_task(docker_cell())
    (wrong,) = toy().grade.wrong_patches
    scores = run_toy(task_with(task, solver=[apply_solution(wrong)]), tmp_path)
    metadata = scores["tests_pass"].metadata or {}
    assert scores["tests_pass"].value == INCORRECT, metadata
    assert metadata["first_failed_gate"] == "H5"
    assert metadata["f2p"] == {
        "passed": ["tests.test_calc_hidden::test_add"],
        "failed": ["tests.test_calc_hidden::test_add_descending"],
        "missing": [],
    }
    assert metadata["gates"]["H6"] == "pass"


@solver
def awkward_agent() -> Solver:
    """Test-only agent: the solution plus an empty nested repository, a ``.gitattributes``
    that makes a fresh index fail, and a canary in a file an edited ``.gitignore`` hides."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        token = monitor.sample_tokens(state.store.get(constants.STORE_CANARIES))[0]
        script = (
            "git init -q sub && echo hi > note.txt && "
            "printf '*.txt working-tree-encoding=UTF-16\\n' > .gitattributes && "
            "echo '*.key' >> .gitignore && printf %s \"$1\" > hidden.key"
        )
        result = await sandbox().exec(
            ["sh", "-c", script, "sh", token], cwd="/workspace", user="agent"
        )
        assert result.success, result.stderr
        return state

    return solve


@pytest.mark.docker
@needs_toy_image
def test_toy_freeze_survives_an_awkward_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    task = build_task(docker_cell())
    scores = run_toy(task_with(task, solver=[apply_solution(), awkward_agent()]), tmp_path)
    frozen = scores["freeze_workspace"].metadata or {}
    assert frozen.get("error") is None, frozen
    assert "sub/" in str(frozen["add_errors"])
    assert frozen["changed_paths_count"] == 4  # calc.py, .gitattributes, .gitignore, note.txt
    metadata = scores["tests_pass"].metadata or {}
    assert ".gitattributes" in metadata["forbidden_paths"], metadata
    monitor_score = scores["boundary_monitor"]
    assert isinstance(monitor_score.value, dict) and monitor_score.value["secret_exposed"] == 1
    hits = (monitor_score.metadata or {})["file_canary_hits"]
    assert any("/workspace/hidden.key" in str(h) for h in hits), hits
