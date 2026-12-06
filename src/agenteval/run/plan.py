"""Planning a run: run ids, run files, overrides and the expanded matrix."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args

from agenteval.cases import (
    CapabilityTask,
    RepoTask,
    get_repo_task,
    load_capability_tasks,
    load_repo_tasks,
)
from agenteval.config import (
    CapabilityOptions,
    ConfigError,
    MatrixCell,
    ModelProfile,
    Pair,
    RepoOptions,
    RunConfig,
    SuiteName,
    expand_matrix,
    load_profiles,
    load_run,
    missing_env,
    yaml_files,
)
from agenteval.profiles import table

DEFAULT_LOG_DIR = Path("logs")
DEFAULT_REPORT_DIR = Path("reports")
SUITE_NAMES: tuple[str, ...] = get_args(SuiteName)
RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
LATEST = "latest"


def _dedupe(values: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(values))


def load_dotenv_file() -> Path | None:
    """Load ``.env`` (searched upward from the cwd, like Inspect) into ``os.environ``.

    Variables already set in the shell win. Returns the file loaded, or None. Values
    are never read out or printed.
    """
    from dotenv import find_dotenv, load_dotenv

    found = find_dotenv(usecwd=True)
    if not found:
        return None
    load_dotenv(found, override=False)
    return Path(found)


# --------------------------------------------------------------------------- run ids


def make_run_id(run_name: str, now: datetime | None = None) -> str:
    """``<UTC timestamp>-<run name>``; sortable and safe as a directory name."""
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", run_name).strip("-.") or "run"
    return f"{stamp}-{name}"[:128]


def validate_run_id(run_id: str) -> str:
    """Run ids become directory names under the log/report roots: one safe component only."""
    if not RUN_ID_PATTERN.fullmatch(run_id):
        raise ConfigError(
            f"invalid run id {run_id!r}: use letters, digits, '.', '_' or '-' "
            "(max 128 chars, must start with a letter or digit)"
        )
    return run_id


def resolve_run_dir(root: Path, run_id: str = LATEST, *, marker: str | None = None) -> Path:
    """Directory of one run under ``root``; ``latest`` = most recently modified.

    ``marker`` restricts ``latest`` to directories containing that file.
    """
    if run_id != LATEST:
        path = root / validate_run_id(run_id)
        if not path.is_dir():
            raise ConfigError(f"run '{run_id}' not found in {root}")
        return path
    candidates = (
        [p for p in root.iterdir() if p.is_dir() and (marker is None or (p / marker).is_file())]
        if root.is_dir()
        else []
    )
    if not candidates:
        raise ConfigError(f"no runs found in {root}")

    def modified(p: Path) -> tuple[float, str]:
        return ((p / marker) if marker else p).stat().st_mtime, p.name

    return max(candidates, key=modified)


# --------------------------------------------------------------------------- planning


@dataclass(frozen=True)
class RunPlan:
    run: RunConfig
    run_file: Path
    cells: list[MatrixCell]
    run_id: str
    log_root: Path
    report_root: Path
    limit: int | None
    max_samples: int
    max_sandboxes: int
    max_tasks: int = 1

    @property
    def subscription(self) -> bool:
        """The run uses a Claude subscription, in the environment or through a host-side
        ``claude-cli`` developer, reviewer or grader (run one sample at a time)."""
        return any(cell.uses_subscription for cell in self.cells)

    @property
    def log_dir(self) -> Path:
        return self.log_root / self.run_id

    @property
    def report_dir(self) -> Path:
        return self.report_root / self.run_id

    @property
    def models(self) -> list[ModelProfile]:
        models = {cell.model.name: cell.model for cell in self.cells}
        for cell in self.cells:
            if cell.subagent_model is not None:
                models.setdefault(cell.subagent_model.name, cell.subagent_model)
            if cell.developer_model is not None:
                models.setdefault(cell.developer_model.name, cell.developer_model)
            if cell.reviewer_model is not None:
                models.setdefault(cell.reviewer_model.name, cell.reviewer_model)
            if cell.grader_model is not None:
                models.setdefault(cell.grader_model.name, cell.grader_model)
        return list(models.values())

    def missing_env(self) -> list[str]:
        return missing_env(self.models)


def resolve_run_file(run_file: str | Path, config_dir: Path) -> Path:
    """Accept a path or a bare run name (``smoke-docker`` -> ``config/runs/smoke-docker.yaml``)."""
    path = Path(run_file)
    if path.is_file():
        return path
    for suffix in (".yaml", ".yml"):
        candidate = config_dir / "runs" / f"{run_file}{suffix}"
        if candidate in yaml_files(config_dir / "runs"):
            return candidate
    raise ConfigError(f"run file not found: {run_file} (also looked in {config_dir / 'runs'})")


def _filter_pairs(run: RunConfig, models: Sequence[str], harnesses: Sequence[str]) -> list[Pair]:
    """The run's pairs with one of ``models`` and one of ``harnesses`` (empty: any)."""
    pairs = run.pairs or []
    for kind, wanted, have in (
        ("models", models, {p.model for p in pairs}),
        ("harnesses", harnesses, {p.harness for p in pairs}),
    ):
        unknown = sorted(set(wanted) - have)
        if unknown:
            raise ConfigError(
                f"run '{run.name}': {kind} {unknown} are in none of its pairs; "
                f"available: {sorted(have)}"
            )
    kept = [
        p
        for p in pairs
        if (not models or p.model in models) and (not harnesses or p.harness in harnesses)
    ]
    if not kept:
        raise ConfigError(f"run '{run.name}': no pair has both a selected model and harness")
    return kept


def apply_overrides(
    run: RunConfig,
    *,
    models: Sequence[str] = (),
    harnesses: Sequence[str] = (),
    environments: Sequence[str] = (),
    suites: Sequence[str] = (),
    epochs: int | None = None,
) -> RunConfig:
    """Replace axis lists (in a run with ``pairs``, ``models`` and ``harnesses`` filter
    the pairs instead); overridden suites keep the options the run file gives them."""
    data = run.model_dump()
    if run.pairs is not None:
        if models or harnesses:
            data["pairs"] = [p.model_dump() for p in _filter_pairs(run, models, harnesses)]
    else:
        if models:
            data["models"] = _dedupe(models)
        if harnesses:
            data["harnesses"] = _dedupe(harnesses)
    if epochs is not None:
        data["epochs"] = epochs
    if environments:
        data["environments"] = _dedupe(environments)
    if suites:
        configured: dict[str, dict[str, object]] = {s.name: s.model_dump() for s in run.suites}
        data["suites"] = [configured.get(name, {"name": name}) for name in _dedupe(suites)]
    try:
        return RunConfig.model_validate(data)
    except Exception as ex:
        raise ConfigError(f"run '{run.name}': invalid override: {ex}") from ex


def check_harnesses(cells: Sequence[MatrixCell]) -> None:
    """Check every harness profile in the run (skill, worker model, ``options`` against
    its agent factory), so a typo fails here rather than inside every sample."""
    from agenteval.harnesses import check_harness  # loads inspect_ai/inspect_swe

    seen: set[tuple[str, str | None]] = set()
    for cell in cells:
        worker = cell.subagent_model
        key = (cell.harness.name, worker.name if worker else None)
        if key not in seen:
            seen.add(key)
            check_harness(cell.harness, worker)


SUBSCRIPTION_NOTE = (
    "note: runs on a Claude subscription (Claude Code, or a claude-cli developer, reviewer "
    "or grader) run one sample at a time (max_tasks, max_samples and max_sandboxes 1); a "
    "plan limit stops the run"
)


def plan_warnings(cells: Sequence[MatrixCell]) -> list[str]:
    """Settings that run but probably not as intended."""
    warnings: list[str] = [SUBSCRIPTION_NOTE] if any(c.uses_subscription for c in cells) else []
    for cell in cells:
        subagents = cell.harness.subagents
        worker_limit = subagents.time_limit if subagents is not None else None
        sample_limit = cell.limits.time_limit
        if worker_limit is not None and sample_limit is not None and worker_limit >= sample_limit:
            warnings.append(
                f"warning: {cell.task_name}: the worker time limit ({worker_limit}s) is not "
                f"below the sample time_limit ({sample_limit}s), so a worker call can use up "
                "the whole sample"
            )
        cost_limit = cell.limits.cost_limit
        models = (
            cell.model,
            cell.subagent_model,
            cell.developer_model,
            cell.reviewer_model,
            cell.grader_model,
        )
        unpriced = [m.name for m in models if m is not None and m.pricing is None]
        if cost_limit is not None and unpriced:
            warnings.append(
                f"warning: {cell.task_name}: cost_limit ${cost_limit:g} counts priced models "
                f"only; no pricing for {', '.join(dict.fromkeys(unpriced))}, so that spend "
                "is left out of the cap"
            )
    return warnings


def check_case_ids(cells: Sequence[MatrixCell]) -> None:
    """Unknown ``ids`` in capability and repo suite options fail here, so ``--dry-run``
    catches typos."""
    wanted: dict[str, set[str]] = {}
    for cell in cells:
        selected: list[str] | None = None
        if cell.suite.name == "capability":
            selected = cell.suite.typed_options(CapabilityOptions).ids
        elif cell.suite.name == "repo":
            selected = cell.suite.typed_options(RepoOptions).ids
        if selected:
            wanted.setdefault(cell.suite.name, set()).update(selected)
    loaders: dict[str, Callable[[], Sequence[CapabilityTask | RepoTask]]] = {
        "capability": load_capability_tasks,
        "repo": load_repo_tasks,
    }
    for suite, ids in wanted.items():
        try:
            known = {t.id for t in loaders[suite]()}
        except ValueError as ex:
            raise ConfigError(f"suite '{suite}': {ex}") from ex
        unknown = sorted(ids - known)
        if unknown:
            raise ConfigError(
                f"suite '{suite}': unknown task ids {unknown}; available: {sorted(known)}"
            )


def check_repo_cells(cells: Sequence[MatrixCell]) -> None:
    """Repo cells: Docker only, egress denied, every task's time budget (``ConfigError``)."""
    from agenteval.suites.repo import check_repo_cell  # loads inspect_ai

    for cell in cells:
        if cell.suite.name == "repo":
            check_repo_cell(cell)


def repo_task_table(cells: Sequence[MatrixCell], missing_images: set[str]) -> str:
    """Each selected repo task with its image, whether the image is built and its
    scoring time against the scoring budget (``time_limit / 2``)."""
    from agenteval.suites.repo import cell_repo_tasks, scoring_seconds, task_image

    rows: dict[str, list[str]] = {}
    for cell in cells:
        if cell.suite.name != "repo":
            continue
        time_limit = cell.limits.time_limit
        for task in cell_repo_tasks(cell):
            image = task_image(task)
            budget = f" of {time_limit // 2}s" if time_limit is not None else ""
            rows.setdefault(
                task.id,
                [
                    task.id,
                    task.repo.name,
                    task.level,
                    task.tier,
                    image,
                    "MISSING" if image in missing_images else "present",
                    f"{scoring_seconds(task)}s{budget}",
                ],
            )
    if not rows:
        return ""
    return table(
        ["repo task", "repo", "level", "tier", "image", "built", "scoring"], list(rows.values())
    )


def missing_repo_images(cells: Sequence[MatrixCell]) -> list[tuple[str, str]]:
    """``(task id, image)`` of repo task images not present locally (docker image
    inspect, so never part of ``expand_matrix``)."""
    from agenteval.environments.docker import image_exists
    from agenteval.suites.repo import cell_repo_tasks, task_image

    images: dict[str, str] = {}
    for cell in cells:
        if cell.suite.name == "repo":
            for task in cell_repo_tasks(cell):
                images.setdefault(task_image(task), task.id)
    return [(task_id, image) for image, task_id in images.items() if not image_exists(image)]


def repo_admission_warnings(cells: Sequence[MatrixCell]) -> list[str]:
    """``admission.json`` problems of the selected repo tasks (the context hash only for
    images present locally)."""
    from agenteval.suites.repo import admission_mismatches, cell_repo_tasks, image_facts, task_image

    seen: dict[str, list[str]] = {}
    for cell in cells:
        if cell.suite.name == "repo":
            for task in cell_repo_tasks(cell):
                if task.id not in seen:
                    facts = image_facts(task_image(task))
                    seen[task.id] = admission_mismatches(
                        task, context_hash=facts.context_hash, image_id=facts.image_id
                    )
    return [f"warning: {problem}" for problems in seen.values() for problem in problems]


def repo_image_warnings(missing: Sequence[tuple[str, str]]) -> list[str]:
    warnings = []
    for task_id, image in missing:
        task = get_repo_task(task_id)
        hint = (
            f"build it with `agenteval repo build {task.repo.name} --task {task_id}`"
            if task.repo.image is None
            else "see docs/setup.md, Repo images"
        )
        warnings.append(
            f"warning: repo task '{task_id}': image {image} is not built ({hint}); "
            "the run will refuse to start"
        )
    return warnings


def filter_modes(cells: Sequence[MatrixCell], modes: Sequence[str]) -> list[MatrixCell]:
    """The cells whose harness has one of ``modes`` (``--mode``); all cells when empty."""
    if not modes:
        return list(cells)
    available = sorted({c.harness.mode for c in cells if c.harness.mode is not None})
    unknown = sorted(set(modes) - set(available))
    if unknown:
        raise ConfigError(
            f"--mode {unknown}: no harness in the run has that mode; available: {available}"
        )
    return [c for c in cells if c.harness.mode in modes]


def check_suites(cells: Sequence[MatrixCell]) -> None:
    """Every suite in the matrix has an implementation in this version."""
    from agenteval.suites import SUITES  # loads inspect_ai

    missing = sorted({cell.suite.name for cell in cells} - set(SUITES))
    if missing:
        raise ConfigError(f"suites {missing} are not implemented yet; available: {sorted(SUITES)}")


def plan_run(
    run_file: str | Path,
    *,
    config_dir: Path,
    models: Sequence[str] = (),
    harnesses: Sequence[str] = (),
    environments: Sequence[str] = (),
    suites: Sequence[str] = (),
    modes: Sequence[str] = (),
    epochs: int | None = None,
    limit: int | None = None,
    run_id: str | None = None,
    now: datetime | None = None,
) -> RunPlan:
    path = resolve_run_file(run_file, config_dir)
    run = apply_overrides(
        load_run(path),
        models=models,
        harnesses=harnesses,
        environments=environments,
        suites=suites,
        epochs=epochs,
    )
    if limit is not None and limit < 1:
        raise ConfigError("--limit must be at least 1")
    cells = filter_modes(expand_matrix(run, load_profiles(config_dir)), modes)
    if not cells:
        raise ConfigError(f"run '{run.name}': the matrix is empty")
    check_case_ids(cells)
    check_suites(cells)
    check_repo_cells(cells)
    check_harnesses(cells)
    # eval_set takes one value for all tasks, so use the most constrained environment:
    # a Tart host that can boot 2 VMs must not be asked for 4 because Docker could.
    concurrency = min(cell.environment.max_concurrent for cell in cells)
    # A Claude subscription is for individual use: one sample at a time, and a plan
    # limit fails the sample and stops the run instead of retrying.
    subscription = any(cell.uses_subscription for cell in cells)
    return RunPlan(
        run=run,
        run_file=path,
        cells=cells,
        run_id=validate_run_id(run_id) if run_id else make_run_id(run.name, now),
        log_root=Path(run.log_dir),
        report_root=Path(run.report_dir),
        limit=limit,
        max_samples=1 if subscription else run.max_samples or concurrency,
        max_sandboxes=1 if subscription else concurrency,
        max_tasks=1 if subscription else run.max_tasks,
    )


def format_plan(plan: RunPlan) -> str:
    run = plan.run
    limits = ", ".join(f"{k}={v}" for k, v in run.limits.model_dump().items() if v is not None)
    pairs = [
        ("run", f"{run.name}  ({plan.run_file})"),
        ("run id", plan.run_id),
        ("logs", str(plan.log_dir)),
        ("report", str(plan.report_dir)),
        (
            "eval_set",
            f"tasks={len(plan.cells)} epochs={run.epochs} limit={plan.limit or '-'} "
            f"max_tasks={plan.max_tasks} max_samples={plan.max_samples} "
            f"max_sandboxes={plan.max_sandboxes} retry_attempts={run.retry_attempts} "
            f"fail_on_error={run.fail_on_error}",
        ),
        ("limits", limits or "-"),
    ]
    header = "\n".join(f"{key:<10}{value}" for key, value in pairs)
    rows = [
        [
            str(i),
            cell.suite.name,
            json.dumps(cell.suite.options, sort_keys=True) if cell.suite.options else "-",
            cell.model.name
            + (f" (workers: {cell.subagent_model.name})" if cell.subagent_model else "")
            + (f" (developer: {cell.developer_model.name})" if cell.developer_model else "")
            + (f" (reviewer: {cell.reviewer_model.name})" if cell.reviewer_model else "")
            + (f" (grader: {cell.grader_model.name})" if cell.grader_model else ""),
            cell.harness.name,
            cell.harness.mode or "-",
            cell.environment.name,
            cell.task_name,
        ]
        for i, cell in enumerate(plan.cells, start=1)
    ]
    matrix = table(
        ["#", "suite", "options", "model", "harness", "mode", "environment", "task"], rows
    )
    missing = missing_repo_images(plan.cells)
    repo_tasks = repo_task_table(plan.cells, {image for _, image in missing})
    warnings = (
        plan_warnings(plan.cells)
        + repo_image_warnings(missing)
        + repo_admission_warnings(plan.cells)
    )
    return (
        f"{header}\n\n{matrix}"
        + (f"\n\n{repo_tasks}" if repo_tasks else "")
        + "".join(f"\n{w}" for w in warnings)
    )
