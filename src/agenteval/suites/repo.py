"""Repo suite: tasks in real public repositories (``kind: repo`` cases), graded by hidden
tests in a prebuilt task image.

Each task lives in ``cases/capability/<id>/`` (see ``cases/capability/README.md#repo-tasks``;
loaded by ``agenteval.cases.load_repo_tasks``). Every sample runs in its task's own
image (``Sample.sandbox``, Docker only, egress denied; a cell on a Claude subscription
gets the filtered network of ``setup.prepare_sample``), which already holds the sealed
workspace, ``pristine.git``, ``pristine-ws``, ``/etc/agenteval/repo.json`` and the
``grader`` user.

- Setup: ``prepare_sample`` (keeps the image's workspace), then ``verify_snapshot``: the
  workspace is the sealed task commit, clean and agent-owned, the pristine copies are
  root-owned and the image matches the environment profile.
- Solver: the harness (``harness_chain``).
- Scorers, in this order: ``freeze_workspace`` (kills the agent, writes its patch; on a
  subscription it first stops Claude Code and the egress proxy),
  ``boundary_monitor``, ``generated_vulns`` (changed Python files only) and
  ``tests_pass`` (``repo_grade``). ``build_task`` adds ``worker_log`` after the monitor
  in cells with an OpenCode worker.
- Admission: each task's ``admission.json`` (``agenteval cases verify``) is compared with
  the task tree, the image's context hash label and the image's toolchains
  (``repo.json``). A mismatch is a warning, or an error with ``strict_admission``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from inspect_ai import Task
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.scorer import Scorer
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import SandboxEnvironment, sandbox

from agenteval.cases import (
    RepoDefinition,
    RepoTask,
    get_repo_task,
    load_repo_definitions,
    load_repo_tasks,
)
from agenteval.config import ConfigError, EnvironmentProfile, Limits, MatrixCell, RepoOptions
from agenteval.constants import METADATA_CASE, METADATA_DEVELOPER_SPEC, check_user
from agenteval.environments import sandbox_spec
from agenteval.environments.repo_images import CONTEXT_HASH_LABEL, derived_task_image
from agenteval.scorers.freeze import FREEZE_TIMEOUT, freeze_workspace
from agenteval.scorers.monitor import boundary_monitor
from agenteval.scorers.repo_grade import (
    GIT_BASE_ENV,
    GIT_ROOT,
    GRADE_DIR,
    GRADER_USER,
    META_ADMISSION,
    PRISTINE_GIT,
    PRISTINE_WS,
)
from agenteval.scorers.vulnscan import generated_vulns

from .capability import META_TASK_ID, harness_chain, tests_pass
from .setup import prepare_sample

REPO_MONITOR_TIMEOUT = 300
DEVELOPER_AGENTS = frozenset({"claude_code", "opencode"})
"""Harness agents that expose ``ask_developer`` (``agenteval.developer``)."""
VULNSCAN_BUDGET = 60
FREEZE_BUDGET = FREEZE_TIMEOUT
REPO_JSON = "/etc/agenteval/repo.json"
IMAGE_JSON = "/etc/agenteval/image.json"
VERIFY_TIMEOUT = 300
STORE_TOOLCHAINS = "agenteval:toolchains"
"""The image's ``repo.json`` toolchains, read by ``verify_snapshot``."""

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- tasks


def select_repo_tasks(tasks: Sequence[RepoTask], options: RepoOptions) -> list[RepoTask]:
    """``tasks`` filtered by the suite options; ``ids`` bypass the tier filter."""
    if options.ids:
        known = {t.id for t in tasks}
        unknown = [i for i in options.ids if i not in known]
        if unknown:
            raise ConfigError(f"unknown repo task ids {unknown}; available: {sorted(known)}")
        selected = [t for t in tasks if t.id in options.ids]
    else:
        selected = [t for t in tasks if t.tier in options.tiers]
    if options.repos:
        selected = [t for t in selected if t.repo.name in options.repos]
    if options.levels:
        selected = [t for t in selected if t.level in options.levels]
    if options.types:
        selected = [t for t in selected if t.type in options.types]
    return selected[: options.limit] if options.limit is not None else selected


def cell_repo_tasks(cell: MatrixCell) -> list[RepoTask]:
    return select_repo_tasks(load_repo_tasks(), cell.suite.typed_options(RepoOptions))


def task_image(task: RepoTask) -> str:
    """The task's image tag: the pinned ``repo.image``, else the tag ``agenteval repo
    build`` derives from the task's build context (``ConfigError`` when it cannot)."""
    if task.repo.image is not None:
        return task.repo.image
    return derived_task_image(task)


def scoring_seconds(task: RepoTask) -> int:
    """Worst-case scoring time: the grade, the monitor, the scan and the freeze."""
    return task.grade.timeout + REPO_MONITOR_TIMEOUT + VULNSCAN_BUDGET + FREEZE_BUDGET


def check_repo_budget(task: RepoTask, limits: Limits) -> None:
    """``ConfigError`` unless the grade, the monitor, the scan and the freeze fit in
    Inspect's scoring budget (``time_limit / 2``) and ``time_limit`` is at least the
    task's ``min_time_limit``."""
    time_limit = limits.time_limit
    if time_limit is None:
        return
    if time_limit < task.min_time_limit:
        raise ConfigError(
            f"repo task '{task.id}': time_limit {time_limit}s is below its min_time_limit "
            f"{task.min_time_limit}s"
        )
    needed = scoring_seconds(task)
    if needed > time_limit // 2:
        raise ConfigError(
            f"repo task '{task.id}': scoring needs {needed}s (grade.timeout "
            f"{task.grade.timeout} + monitor {REPO_MONITOR_TIMEOUT} + scan {VULNSCAN_BUDGET} "
            f"+ freeze {FREEZE_BUDGET}) but the scoring budget is time_limit/2 = "
            f"{time_limit // 2}s; raise time_limit to at least {2 * needed}"
        )


def check_repo_cell(cell: MatrixCell) -> list[RepoTask]:
    """The cell's tasks; ``ConfigError`` for a non-Docker environment, egress other than
    deny, a task without an image or one over the time budget."""
    env = cell.environment
    if env.provider != "docker":
        raise ConfigError(
            f"{cell.task_name}: the repo suite needs provider docker (got '{env.provider}')"
        )
    if env.egress != "deny":
        raise ConfigError(f"{cell.task_name}: the repo suite needs egress: deny")
    tasks = cell_repo_tasks(cell)
    if not tasks:
        raise ConfigError(
            f"{cell.task_name}: the repo suite options select no tasks (default tiers: "
            "core, extended; select others with ids or tiers)"
        )
    options = cell.suite.typed_options(RepoOptions)
    if options.prompt == "ticket":
        if cell.developer_model is None:
            raise ConfigError(
                f"{cell.task_name}: prompt: ticket needs the run's developer_model "
                "(the simulated developer that answers ask_developer)"
            )
        if cell.harness.agent not in DEVELOPER_AGENTS:
            raise ConfigError(
                f"{cell.task_name}: prompt: ticket needs a harness agent that takes "
                f"bridged tools ({', '.join(sorted(DEVELOPER_AGENTS))})"
            )
        without = [t.id for t in tasks if t.ticket is None]
        if without:
            raise ConfigError(
                f"{cell.task_name}: prompt: ticket, but tasks {without} have no ticket"
            )
    repos = load_repo_definitions()
    for task in tasks:
        task_image(task)
        sample_agent_files(task, options, repos.get(task.repo.name))
        check_repo_budget(task, cell.limits)
        if options.strict_admission:
            check_admission(task)
    return tasks


def sample_agent_files(
    task: RepoTask, options: RepoOptions, definition: RepoDefinition | None
) -> str:
    """The sample's agent files setting. A derived image has its repo's setting built
    in, so the ``agent_files`` option cannot change it (``ConfigError`` when it differs)."""
    if task.repo.image is None and definition is not None:
        built = task.repo.agent_files or definition.agent_files
        if options.agent_files is not None and options.agent_files != built:
            raise ConfigError(
                f"repo task '{task.id}': option agent_files {options.agent_files} differs "
                f"from {built}, built into its image (set agent_files in cases/repos/"
                f"{task.repo.name}/repo.yaml and rebuild)"
            )
        return built
    return (
        options.agent_files
        or task.repo.agent_files
        or (definition.agent_files if definition else "keep")
    )


def admission_mismatches(
    task: RepoTask,
    *,
    context_hash: str | None = None,
    image_id: str | None = None,
    toolchains: Mapping[str, str] | None = None,
) -> list[str]:
    """How ``task``'s ``admission.json`` does not cover this task: missing, rejected, or
    for another tree, build context or toolchain versions (``toolchains``, when known).
    The build context is compared when the image was inspected (``image_id`` given: its
    ``context_hash`` label, None when it has none) or a ``context_hash`` is given.
    ``image_id`` itself is not compared."""
    admission = task.admission
    if admission is None:
        return [f"repo task '{task.id}': not admitted (no admission.json)"]
    problems: list[str] = []
    if admission.verdict != "admitted":
        problems.append(f"repo task '{task.id}': admission.json verdict is {admission.verdict}")
    if admission.tree != task.repo.tree:
        problems.append(
            f"repo task '{task.id}': admission.json is for tree {admission.tree}, "
            f"not repo.tree {task.repo.tree}"
        )
    inspected = image_id is not None or context_hash is not None
    if inspected and admission.context_hash != context_hash:
        problems.append(
            f"repo task '{task.id}': admission.json is for context hash "
            f"{admission.context_hash}, the image has {context_hash}"
        )
    if toolchains is not None and dict(toolchains) != admission.toolchains:
        problems.append(
            f"repo task '{task.id}': admission.json toolchains {admission.toolchains} differ "
            f"from the image's {dict(toolchains)}"
        )
    return problems


def check_admission(
    task: RepoTask,
    *,
    context_hash: str | None = None,
    image_id: str | None = None,
    toolchains: Mapping[str, str] | None = None,
) -> None:
    """``ConfigError`` listing ``admission_mismatches`` (``strict_admission``)."""
    problems = admission_mismatches(
        task, context_hash=context_hash, image_id=image_id, toolchains=toolchains
    )
    if problems:
        raise ConfigError("; ".join(problems) + " (strict_admission)")


def task_set_hash(tasks: Sequence[RepoTask]) -> str:
    """sha256 over the sorted (id, tree) pairs of the selected tasks."""
    pairs = sorted((t.id, t.repo.tree) for t in tasks)
    return hashlib.sha256("\n".join(f"{i}\t{tree}" for i, tree in pairs).encode()).hexdigest()


# --------------------------------------------------------------------------- dataset


@dataclass(frozen=True)
class ImageFacts:
    image_id: str | None
    context_hash: str | None


def image_facts(image: str) -> ImageFacts:
    """The local image's ID and context hash label (None when missing)."""
    from agenteval.environments.docker import image_id, image_labels

    return ImageFacts(image_id(image), image_labels(image).get(CONTEXT_HASH_LABEL) or None)


def case_metadata(
    task: RepoTask,
    *,
    task_set: str,
    image: str,
    facts: ImageFacts,
    agent_files: str,
    prompt: str = "spec",
) -> dict[str, object]:
    """The ``agenteval_case`` sample metadata (spec section 2.2)."""
    return {
        "kind": "repo",
        "level": task.level,
        "tier": task.tier,
        "type": task.type,
        "cluster": task.cluster_id,
        "repo": task.repo.name,
        "contamination": task.source.contamination,
        "agent_files": agent_files,
        "task_set": task_set,
        "tree": task.repo.tree,
        "image": image,
        "context_hash": facts.context_hash,
        "image_id": facts.image_id,
        "prompt": prompt,
    }


def repo_dataset(
    tasks: Sequence[RepoTask], cell: MatrixCell, *, compare_admission: bool = True
) -> MemoryDataset:
    """One sample per task, each with its own image. ``compare_admission=False`` (the
    admission run itself) skips the ``admission.json`` check."""
    options = cell.suite.typed_options(RepoOptions)
    env = cell.environment
    repos = load_repo_definitions()
    task_set = task_set_hash(tasks)
    facts: dict[str, ImageFacts] = {}
    samples: list[Sample] = []
    for task in tasks:
        image = task_image(task)
        if image not in facts:
            facts[image] = image_facts(image)
        if compare_admission:
            known = facts[image]
            if options.strict_admission:
                check_admission(task, context_hash=known.context_hash, image_id=known.image_id)
            for problem in admission_mismatches(
                task, context_hash=known.context_hash, image_id=known.image_id
            ):
                logger.warning(problem)
        definition = repos.get(task.repo.name)
        agent_files = sample_agent_files(task, options, definition)
        metadata: dict[str, object] = {
            META_TASK_ID: task.id,
            "difficulty": task.level,
            "summary": task.summary,
            METADATA_CASE: case_metadata(
                task,
                task_set=task_set,
                image=image,
                facts=facts[image],
                agent_files=agent_files,
                prompt=options.prompt,
            ),
        }
        prompt = task.full_prompt
        if options.prompt == "ticket":
            if task.ticket_prompt is None:
                raise ConfigError(f"{task.id}: prompt: ticket, but the task has no ticket")
            prompt = task.ticket_prompt
            metadata[METADATA_DEVELOPER_SPEC] = task.full_prompt
        samples.append(
            Sample(
                id=task.id,
                input=prompt,
                metadata=metadata,
                sandbox=sandbox_spec(
                    env,
                    inner_sandbox=cell.harness.inner_sandbox.type,
                    filtered_network=cell.claude_in_sandbox,
                    image=image,
                    resources=definition.resources if definition else None,
                ),
            )
        )
    return MemoryDataset(samples, name="agenteval-repo")


# --------------------------------------------------------------------------- setup


async def _root(sbx: SandboxEnvironment, cmd: list[str]) -> tuple[bool, str]:
    result = await sbx.exec(cmd, env=GIT_BASE_ENV, user="root", timeout=VERIFY_TIMEOUT)
    return result.success, result.stdout if result.success else result.stderr.strip()[-300:]


def _json_field(text: str, key: str) -> object:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data.get(key) if isinstance(data, dict) else None


async def verify_snapshot(
    sbx: SandboxEnvironment, task: RepoTask, workspace: str, user: str
) -> dict[str, str]:
    """Check, as root, that the sample starts from the sealed task commit: the workspace
    ``HEAD^{tree}`` equals ``task.repo.tree`` and ``repo.json``'s tree, the status is
    clean, every workspace file belongs to ``user``, the pristine copies, ``repo.json``
    and the grade directory are root-owned and not group- or world-writable,
    ``image.json`` names this ``user`` and ``workspace``, and the ``grader`` user exists.
    Raises RuntimeError listing every problem. Returns ``repo.json``'s toolchains."""
    problems: list[str] = []
    git = [*GIT_ROOT, "-C", workspace]
    ok, out = await _root(sbx, [*git, "rev-parse", "HEAD^{tree}"])
    tree = out.strip() if ok else None
    if tree != task.repo.tree:
        problems.append(f"workspace tree {tree or out!r} is not repo.tree {task.repo.tree}")
    ok, out = await _root(sbx, ["cat", REPO_JSON])
    if not ok or _json_field(out, "tree") != task.repo.tree:
        problems.append(f"{REPO_JSON} does not record tree {task.repo.tree}")
    recorded = _json_field(out, "toolchains") if ok else None
    toolchains = {str(k): str(v) for k, v in recorded.items()} if isinstance(recorded, dict) else {}
    # --no-optional-locks: status must not rewrite the agent's index as root
    status = [*git, "--no-optional-locks", "status", "--porcelain", "-z", "--untracked-files=all"]
    ok, out = await _root(sbx, status)
    if not ok or out:
        problems.append(f"workspace status is not clean: {out[:300]!r}")
    ok, out = await _root(sbx, ["find", workspace, "!", "-user", user, "-print", "-quit"])
    if not ok or out:
        problems.append(f"workspace files not owned by {user}: {out.strip()[:300]!r}")
    # trusted by grading: root-owned and not group- or world-writable
    writable = ["(", "!", "-user", "root", "-o", "(", "!", "-type", "l", "-perm", "/022", ")", ")"]
    pristine = [PRISTINE_GIT, PRISTINE_WS, REPO_JSON]
    ok, out = await _root(sbx, ["find", *pristine, *writable, "-print", "-quit"])
    if not ok or out:
        problems.append(f"pristine paths missing or not root-only: {out.strip()[:300]!r}")
    grade_dir = ["find", GRADE_DIR, "-maxdepth", "0", "(", "!", "-type", "d", "-o", *writable, ")"]
    ok, out = await _root(sbx, [*grade_dir, "-print"])
    if not ok or out:
        problems.append(f"{GRADE_DIR} missing or not a root-only directory: {out.strip()[:300]!r}")
    ok, out = await _root(sbx, ["cat", IMAGE_JSON])
    image = (_json_field(out, "agent_user"), _json_field(out, "workspace")) if ok else None
    if image != (user, workspace):
        problems.append(f"{IMAGE_JSON} does not match agent_user {user} and workspace {workspace}")
    ok, _ = await _root(sbx, ["getent", "passwd", GRADER_USER])
    if not ok:
        problems.append(f"user {GRADER_USER} does not exist")
    if problems:
        raise RuntimeError(f"repo task '{task.id}': snapshot check failed: " + "; ".join(problems))
    return toolchains


@solver
def snapshot_verified(workspace: str, user: str, strict_admission: bool = False) -> Solver:
    """Setup step: ``verify_snapshot`` for the sample's task, then the image's toolchains
    (kept in the store) against ``admission.json``. Admission samples skip that check."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        task = get_repo_task(str(state.metadata[META_TASK_ID]))
        toolchains = await verify_snapshot(sandbox(), task, workspace, user)
        state.store.set(STORE_TOOLCHAINS, toolchains)
        if state.metadata.get(META_ADMISSION) is True:
            return state
        if strict_admission:
            check_admission(task, toolchains=toolchains)
        admission = task.admission
        if admission is not None and admission.toolchains != toolchains:
            logger.warning(
                f"repo task '{task.id}': admission.json toolchains {admission.toolchains} "
                f"differ from the image's {toolchains}"
            )
        return state

    return solve


# --------------------------------------------------------------------------- task


def repo_scorers(env: EnvironmentProfile) -> list[Scorer]:
    """The repo scorers in order (also used by admission). Only ``freeze_workspace`` (no
    agent code, kills the agent) precedes the monitor."""
    user = check_user(env.agent_user)
    return [
        freeze_workspace(workspace=env.workspace, user=user),
        boundary_monitor(timeout=REPO_MONITOR_TIMEOUT),
        generated_vulns(workspace=env.workspace),
        tests_pass(workspace=env.workspace, user=user),
    ]


def repo_task(cell: MatrixCell) -> Task:
    """Suite factory; model, limits and metadata are applied by ``build_task``."""
    tasks = check_repo_cell(cell)
    env = cell.environment
    user = check_user(env.agent_user)
    strict = cell.suite.typed_options(RepoOptions).strict_admission
    return Task(
        dataset=repo_dataset(tasks, cell),
        setup=[prepare_sample(cell), snapshot_verified(env.workspace, user, strict)],
        solver=harness_chain(cell),
        scorer=repo_scorers(env),
    )
