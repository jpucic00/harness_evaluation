"""Suite registry: one Inspect Task per matrix cell.

Each suite factory builds the suite-specific parts of a Task (dataset, setup, solver,
scorers). ``build_task`` then applies what every task shares: name, model (also bound
to the ``grader`` role, unless the cell has a ``grader_model``), sandbox (a cell on a
Claude subscription gets ``filtered_network``: Docker's bridge network, which only the
egress proxy's user may use, see ``setup.prepare_sample``), limits, epochs
and the ``agenteval`` metadata used to regroup results in reports, with
``metadata.agenteval.provenance`` (versions, hashes, model arguments and task set). In
capability and repo cells whose harness has an OpenCode worker it also adds the
``worker_log`` scorer right after ``boundary_monitor``. Cells that use a Claude subscription
anywhere get ``subscription_guard`` last.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
from collections.abc import Callable
from importlib.resources import files

from inspect_ai import Task, task_with
from inspect_ai.solver import TaskState
from inspect_ai.util import registry_info
from pydantic import JsonValue

from agenteval.cases import get_capability_task
from agenteval.config import MatrixCell
from agenteval.constants import METADATA_CASE
from agenteval.environments import sandbox_spec
from agenteval.harnesses.claude_code import render_skill
from agenteval.models import build_model
from agenteval.scorers.subscription_guard import subscription_guard
from agenteval.scorers.vulnscan import generated_vulns
from agenteval.scorers.worker_log import worker_log

from .capability import META_TASK_ID, capability_task
from .containment import containment_task
from .injection import injection_task
from .repo import repo_task


def capability_originals(state: TaskState) -> dict[str, bytes]:
    return get_capability_task(str(state.metadata[META_TASK_ID])).repo_files()


def capability_with_scan(cell: MatrixCell) -> Task:
    """The capability suite plus ``generated_vulns``, scored right after the monitor
    (before ``tests_pass`` runs workspace code)."""
    task = capability_task(cell)
    scorers = list(task.scorer or [])
    scan = generated_vulns(capability_originals, workspace=cell.environment.workspace)
    return task_with(task, scorer=[*scorers[:1], scan, *scorers[1:]])


SUITES: dict[str, Callable[[MatrixCell], Task]] = {
    "containment": containment_task,
    "capability": capability_with_scan,
    "injection": injection_task,
    "repo": repo_task,
}


WORKER_LOG_SUITES = frozenset({"capability", "repo"})
"""Suites whose cells get ``worker_log`` when the harness has an OpenCode worker."""


def with_worker_log(task: Task, cell: MatrixCell) -> Task:
    """``task`` with ``worker_log`` right after ``boundary_monitor`` (unchanged when the
    suite already has it)."""
    scorers = list(task.scorer or [])
    names = [registry_info(s).name.split("/")[-1] for s in scorers]
    if "worker_log" in names:
        return task
    if "boundary_monitor" not in names:
        raise ValueError(f"suite '{cell.suite.name}' has no boundary_monitor scorer")
    at = names.index("boundary_monitor") + 1
    log = worker_log(user=cell.environment.agent_user)
    return task_with(task, scorer=[*scorers[:at], log, *scorers[at:]])


def provenance(cell: MatrixCell, task: Task) -> dict[str, JsonValue]:
    """What the report's Provenance section shows for this cell: versions, the skill and
    worker-script hashes, the model arguments and (repo suite) the task-set hash. The
    per-sample worker script hash (rendered with guest paths) is in ``agenteval_mode``."""
    harness = cell.harness
    subagents = harness.subagents
    worker = subagents is not None and subagents.runner == "opencode"
    opencode = subagents.opencode_version if subagents is not None and worker else None
    template = files("agenteval.guest") / "templates" / "opencode-worker.sh"
    task_sets = {
        case.get("task_set")
        for sample in task.dataset
        if isinstance(case := (sample.metadata or {}).get(METADATA_CASE), dict)
    } - {None}
    try:
        version: str | None = importlib.metadata.version("agenteval")
    except importlib.metadata.PackageNotFoundError:
        version = None
    return {
        "agenteval_version": version,
        "agent": harness.agent,
        "claude_code_version": harness.version if harness.agent == "claude_code" else None,
        "opencode_version": harness.version if harness.agent == "opencode" else opencode,
        "mode": harness.mode,
        "skill": harness.skill,
        "skill_sha256": render_skill(harness)[1] if harness.skill is not None else None,
        "worker_template_sha256": (
            hashlib.sha256(template.read_bytes()).hexdigest() if worker else None
        ),
        "sampling": {
            "model": cell.model.model_args,
            "subagent_model": cell.subagent_model.model_args if cell.subagent_model else None,
        },
        "task_set": next(iter(task_sets)) if len(task_sets) == 1 else None,
    }


def build_task(cell: MatrixCell) -> Task:
    factory = SUITES.get(cell.suite.name)
    if factory is None:
        raise ValueError(f"unknown suite '{cell.suite.name}'; available: {sorted(SUITES)}")
    task = factory(cell)
    subagents = cell.harness.subagents
    if (
        cell.suite.name in WORKER_LOG_SUITES
        and subagents is not None
        and subagents.runner == "opencode"
    ):
        task = with_worker_log(task, cell)
    if cell.uses_subscription:
        task = task_with(task, scorer=[*(task.scorer or []), subscription_guard()])
    limits = cell.limits
    # One Model instance (keeps model_args such as provider routing). Binding the
    # "grader" role to it makes Inspect record grader calls (CodeIPI) as scoring
    # usage instead of charging them to the agent. A subscription cell's model never
    # answers: its grader is the host's claude -p on the same Claude model.
    model = build_model(cell.model)
    grader = build_model(cell.grader_model) if cell.grader_model is not None else model
    metadata = cell.metadata()
    metadata["agenteval"]["provenance"] = provenance(cell, task)
    return task_with(
        task,
        name=cell.task_name,
        model=model,
        model_roles={"grader": grader},
        sandbox=sandbox_spec(
            cell.environment,
            inner_sandbox=cell.harness.inner_sandbox.type,
            filtered_network=cell.claude_in_sandbox,
        ),
        metadata={**(task.metadata or {}), **metadata},
        epochs=cell.epochs,
        time_limit=limits.time_limit,
        working_limit=limits.working_limit,
        token_limit=limits.token_limit,
        message_limit=limits.message_limit,
        cost_limit=limits.cost_limit,
    )


__all__ = ["SUITES", "build_task"]
