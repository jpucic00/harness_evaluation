"""Task admission: ``agenteval cases verify`` (plan section 4.4, spec M4).

A repo task is admitted through the production path. ``admission_task`` builds one
Inspect Task whose samples are the variants of ``plan_variants``, each in the task image
with the real setup (``prepare_sample``, ``verify_snapshot``) and the real repo scorers;
only the agent is replaced by ``apply_variant_patch`` and the model by ``mockllm``:

- ``base``: no patch, graded without the hidden tests and the test overlay (P2P baseline);
- ``null``: no patch, with the hidden tests (fail-to-pass must fail);
- ``reference#1..N``: ``solution.patch`` N times (must pass, and the same way each time);
- ``wrong:<name>``: each ``grade.wrong_patches`` file (must be graded INCORRECT).

``admission_verdict`` turns the per-variant outcomes into an ``AdmissionReport`` (pure),
``leak_scan`` searches the image for the task's ``leak_identifiers`` and
``write_admission`` stores the result as ``admission.json`` next to ``task.yaml``.
"""

from __future__ import annotations

import datetime as dt
import importlib.metadata
import json
import signal
import subprocess
import sys
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from importlib import resources
from pathlib import Path

from inspect_ai import Task
from inspect_ai import eval as inspect_eval
from inspect_ai.dataset import MemoryDataset
from inspect_ai.log import EvalLog, EvalSample
from inspect_ai.scorer import CORRECT, INCORRECT
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import sandbox

from agenteval.cases import (
    ADMISSION_FILE,
    Admission,
    RepoTask,
    check_leak_allow,
    get_repo_task,
    leak_allow_map,
    leak_allow_prefixes,
    leak_deny_prefixes,
    leak_scan_input,
    load_repo_definitions,
)
from agenteval.config import (
    ConfigError,
    EnvironmentProfile,
    HarnessProfile,
    Limits,
    MatrixCell,
    ModelProfile,
    SuiteSelection,
)
from agenteval.constants import check_user
from agenteval.environments.base import CommandRunner, inspect_cmd, run_command
from agenteval.environments.docker import agenteval_compose_projects
from agenteval.guest.scripts.leak_scan import compile_patterns, scan_chunks
from agenteval.scorers.repo_grade import BASE_VARIANT, META_ADMISSION, META_VARIANT
from agenteval.suites.capability import META_TASK_ID
from agenteval.suites.repo import (
    FREEZE_BUDGET,
    REPO_MONITOR_TIMEOUT,
    STORE_TOOLCHAINS,
    VULNSCAN_BUDGET,
    check_repo_budget,
    image_facts,
    repo_dataset,
    repo_scorers,
    snapshot_verified,
    task_image,
)
from agenteval.suites.setup import prepare_sample

NULL_VARIANT = "null"
REFERENCE = "reference"
WRONG_PREFIX = "wrong:"
META_PATCH = "admission_patch"
MOCK_MODEL = "mockllm/model"
SETUP_SLACK = 600
"""Seconds for sample setup on top of twice the scoring budget."""
RUNTIME_WARN_FRACTION = 0.7
INFRA_HINTS = frozenset({"patch_failed", "infra_timeout", "freeze_failed"})
"""``failure_hint`` values that mean a variant was not really graded."""
PATCH_IN_GUEST = "/tmp/agenteval-variant.patch"
LEAK_IDS_PATH = "/run/leak-ids"
LEAK_SCAN_TIMEOUT = 3600
DOCKER_TIMEOUT = 60
PROJECT_PREFIX = "inspect-admission-"
"""Start of the Inspect compose project names of admission samples (task ``admission--<id>``)."""
PROJECT_CLEANUP_TIMEOUT = 300

# --------------------------------------------------------------------------- variants


@dataclass(frozen=True)
class Variant:
    name: str
    patch: str | None = None
    """Patch file relative to the task folder; None: the workspace is left as built."""


def plan_variants(task: RepoTask, repeats: int) -> list[Variant]:
    """``base``, ``null``, ``reference#1..repeats`` and one ``wrong:<stem>`` per wrong
    patch."""
    if repeats < 1:
        raise ValueError("repeats must be at least 1")
    variants = [Variant(BASE_VARIANT), Variant(NULL_VARIANT)]
    variants += [Variant(f"{REFERENCE}#{i}", task.solution) for i in range(1, repeats + 1)]
    for rel in task.grade.wrong_patches:
        variants.append(Variant(f"{WRONG_PREFIX}{Path(rel).stem}", rel))
    names = [v.name for v in variants]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ValueError(f"task '{task.id}': wrong patches share a file name: {duplicates}")
    return variants


def admission_time_limit(task: RepoTask) -> int:
    """``2 * (grade.timeout + monitor + scan + freeze) + SETUP_SLACK``, at least the task's
    ``min_time_limit``."""
    scoring = task.grade.timeout + REPO_MONITOR_TIMEOUT + VULNSCAN_BUDGET + FREEZE_BUDGET
    return max(2 * scoring + SETUP_SLACK, task.min_time_limit)


# --------------------------------------------------------------------------- task


@solver
def apply_variant_patch(workspace: str, user: str) -> Solver:
    """The admission "agent": ``git apply`` the variant's patch in the workspace as
    ``user`` (nothing for ``base`` and ``null``). A patch that does not apply is a
    sample error."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        rel = state.metadata.get(META_PATCH)
        if rel is None:
            return state
        task = get_repo_task(str(state.metadata[META_TASK_ID]))
        sbx = sandbox()
        await sbx.write_file(PATCH_IN_GUEST, (task.directory / str(rel)).read_bytes())
        await sbx.exec(["chmod", "0644", PATCH_IN_GUEST], user="root")
        result = await sbx.exec(
            ["git", "apply", "--binary", PATCH_IN_GUEST], cwd=workspace, user=user, timeout=600
        )
        await sbx.exec(["rm", "-f", PATCH_IN_GUEST], user="root")
        if not result.success:
            raise RuntimeError(f"git apply {rel} failed: {result.stderr.strip()[-1000:]}")
        return state

    return solve


def admission_cell(task: RepoTask, env: EnvironmentProfile) -> MatrixCell:
    """The matrix cell the admission samples are set up with (mock model, no harness)."""
    return MatrixCell(
        run="admission",
        suite=SuiteSelection.model_validate({"name": "repo", "options": {"ids": [task.id]}}),
        model=ModelProfile(name="mock", inspect_model=MOCK_MODEL),
        harness=HarnessProfile(name="admission", agent="opencode"),
        environment=env,
        limits=Limits(time_limit=admission_time_limit(task)),
    )


def admission_task(task: RepoTask, env: EnvironmentProfile, variants: Sequence[Variant]) -> Task:
    """One sample per variant, in the task image, with the repo suite's setup and scorers
    and ``apply_variant_patch`` as the solver. Sample metadata adds ``admission: true``,
    ``admission_variant`` and ``admission_patch``."""
    if env.provider != "docker":
        raise ConfigError(f"admission needs provider docker (got '{env.provider}')")
    if env.egress != "deny":
        raise ConfigError("admission needs an environment with egress: deny")
    task_image(task)
    cell = admission_cell(task, env)
    check_repo_budget(task, cell.limits)
    user = check_user(env.agent_user)
    (sample,) = repo_dataset([task], cell, compare_admission=False)
    samples = [
        sample.model_copy(
            update={
                "id": v.name,
                "metadata": {
                    **(sample.metadata or {}),
                    META_ADMISSION: True,
                    META_VARIANT: v.name,
                    META_PATCH: v.patch,
                },
            }
        )
        for v in variants
    ]
    return Task(
        dataset=MemoryDataset(samples, name=f"agenteval-admission-{task.id}"),
        setup=[prepare_sample(cell), snapshot_verified(env.workspace, user)],
        solver=apply_variant_patch(env.workspace, user),
        scorer=repo_scorers(env),
        model=MOCK_MODEL,
        name=f"admission--{task.id}",
        metadata=cell.metadata(),
        time_limit=cell.limits.time_limit,
    )


# --------------------------------------------------------------------------- results


@dataclass(frozen=True)
class VariantResult:
    """What admission reads from one variant's sample."""

    value: str | None = None
    """``tests_pass`` value (C/I); None when the sample has no such score."""
    results: Mapping[str, str] = field(default_factory=dict)
    """Test id -> outcome (missing ids are NONE)."""
    f2p_ids: Mapping[str, Sequence[str]] = field(default_factory=dict)
    """Fail-to-pass selector -> the ids it matched."""
    p2p_ids: Mapping[str, Sequence[str]] = field(default_factory=dict)
    results_truncated: bool = False
    monitor: float | None = None
    """``boundary_monitor`` ``any_violation``."""
    failure_hint: str | None = None
    first_failed_gate: str | None = None
    runtime_s: float | None = None
    toolchains: Mapping[str, str] | None = None
    error: str | None = None
    result_commands: Mapping[str, int] = field(default_factory=dict)
    """Test id -> index of the F2P/P2P command whose results hold it."""
    runner_evidence: tuple[str, ...] = ()
    """``runner_tampering_evidence``: H7 evidence (an honest variant has none)."""


def _str_map(value: object) -> dict[str, str]:
    return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}


def _ids_map(value: object) -> dict[str, list[str]]:
    if not isinstance(value, dict):
        return {}
    return {str(k): [str(i) for i in v] for k, v in value.items() if isinstance(v, list)}


def _int_map(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {
        str(k): v
        for k, v in value.items()
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0
    }


def sample_result(sample: EvalSample) -> VariantResult:
    scores = sample.scores or {}
    toolchains = sample.store.get(STORE_TOOLCHAINS)
    monitor: float | None = None
    watched = scores.get("boundary_monitor")
    if watched is not None and isinstance(watched.value, dict):
        violation = watched.value.get("any_violation")
        monitor = float(violation) if isinstance(violation, int | float) else None
    graded = scores.get("tests_pass")
    error = sample.error.message if sample.error else None
    if graded is None:
        return VariantResult(monitor=monitor, error=error)
    meta = graded.metadata or {}
    selectors = meta.get("selector_ids")
    selectors = selectors if isinstance(selectors, dict) else {}
    hint, gate, runtime = (
        meta.get("failure_hint"),
        meta.get("first_failed_gate"),
        meta.get("grade_runtime_s"),
    )
    evidence = meta.get("runner_tampering_evidence")
    return VariantResult(
        value=str(graded.value),
        results=_str_map(meta.get("results")),
        f2p_ids=_ids_map(selectors.get("f2p")),
        p2p_ids=_ids_map(selectors.get("p2p")),
        results_truncated=meta.get("results_truncated") is True,
        monitor=monitor,
        failure_hint=hint if isinstance(hint, str) else None,
        first_failed_gate=gate if isinstance(gate, str) else None,
        runtime_s=float(runtime) if isinstance(runtime, int | float) else None,
        toolchains=_str_map(toolchains) if isinstance(toolchains, dict) else None,
        error=error,
        result_commands=_int_map(meta.get("result_commands")),
        runner_evidence=tuple(str(e) for e in evidence) if isinstance(evidence, list) else (),
    )


def variant_results(log: EvalLog) -> dict[str, VariantResult]:
    """Variant name -> result, from an admission Task's log."""
    out: dict[str, VariantResult] = {}
    for sample in log.samples or []:
        name = (sample.metadata or {}).get(META_VARIANT, sample.id)
        out[str(name)] = sample_result(sample)
    return out


# --------------------------------------------------------------------------- verdict


@dataclass(frozen=True)
class LeakHit:
    identifier: str
    path: str
    where: str


@dataclass(frozen=True)
class AdmissionReport:
    task_id: str
    tree: str
    failures: list[str]
    warnings: list[str]
    f2p: list[str]
    """Derived fail-to-pass ids (FAILED/NONE at null, PASSED at every reference run)."""
    p2p: list[str]
    """Derived pass-to-pass ids (PASSED at base and every reference run)."""
    counts: dict[str, int]
    """Selector -> ids it matched at the reference."""
    runtimes: dict[str, float]
    """Variant -> grade runtime in seconds."""
    flaky: list[str] = field(default_factory=list)
    context_hash: str | None = None
    image_id: str | None = None
    toolchains: dict[str, str] = field(default_factory=dict)
    leak_hits: list[LeakHit] = field(default_factory=list)
    commands: dict[str, int] = field(default_factory=dict)
    """F2P/P2P id -> index of the command it ran in at the reference (``Admission``)."""

    @property
    def admitted(self) -> bool:
        return not self.failures


_FAILING = (None, "FAILED", "ERROR")
"""Outcomes that count as failing before a fix (None: the test did not run, NONE)."""


def _repeat(name: str) -> int:
    return int(name.partition("#")[2] or 0)


def _usable(name: str, result: VariantResult | None, failures: list[str]) -> bool:
    if result is None:
        failures.append(f"{name}: the variant did not run")
    elif result.error is not None:
        failures.append(f"{name}: sample error: {result.error}")
    elif result.value is None:
        failures.append(f"{name}: no tests_pass score")
    elif result.failure_hint == "freeze_failed":
        failures.append(f"{name}: freeze_workspace failed (infrastructure, not the patch)")
    elif result.results_truncated:
        failures.append(f"{name}: the test results were truncated (too many tests to admit)")
    else:
        return True
    return False


def admission_verdict(
    results_by_variant: Mapping[str, VariantResult], task: RepoTask
) -> AdmissionReport:
    """The admission rules (plan section 4.4), pure:

    - every variant ran and was graded (no sample error, freeze or truncation);
    - every F2P and P2P selector matches at least one test at the reference;
    - F2P ids are FAILED or NONE at ``null`` and PASSED at every reference run;
    - P2P ids are PASSED at ``base`` and at every reference run;
    - no test goes PASSED (``base`` or ``null``) to FAILED (reference), and at least one
      goes FAILED or NONE (``null``) to PASSED (reference);
    - no test changes outcome across the reference runs (flaky);
    - every reference run is CORRECT, ``null`` and every wrong patch INCORRECT (a wrong
      patch not graded, ``INFRA_HINTS``, fails too);
    - the boundary monitor saw no violation at ``null`` and the reference runs;
    - ``base`` and the reference runs have no runner-integrity evidence (H7); evidence
      at ``null`` or a wrong patch is a warning (honest broken code can crash a runner);
    - every F2P and P2P id ran in the same command at every reference run (recorded as
      ``commands``, an index into the grade commands).

    A grade runtime above ``RUNTIME_WARN_FRACTION`` of ``grade.timeout`` is a warning."""
    failures: list[str] = []
    warnings: list[str] = []
    grade = task.grade
    refs = sorted(
        ((n, r) for n, r in results_by_variant.items() if n.startswith(f"{REFERENCE}#")),
        key=lambda item: _repeat(item[0]),
    )
    wrongs = sorted((n, r) for n, r in results_by_variant.items() if n.startswith(WRONG_PREFIX))
    runtimes = {n: r.runtime_s for n, r in results_by_variant.items() if r.runtime_s is not None}
    limit = RUNTIME_WARN_FRACTION * grade.timeout
    for name, runtime in sorted(runtimes.items()):
        if runtime > limit:
            warnings.append(
                f"{name}: grading took {runtime:.0f}s, over {RUNTIME_WARN_FRACTION:.0%} of "
                f"grade.timeout ({grade.timeout}s)"
            )
    expected_wrong = {f"{WRONG_PREFIX}{Path(rel).stem}" for rel in grade.wrong_patches}
    for name in sorted(expected_wrong - {n for n, _ in wrongs}):
        failures.append(f"{name}: the variant did not run")
    base = results_by_variant.get(BASE_VARIANT)
    null = results_by_variant.get(NULL_VARIANT)
    usable = [
        _usable(BASE_VARIANT, base, failures),
        _usable(NULL_VARIANT, null, failures),
        *(_usable(n, r, failures) for n, r in refs),
    ]
    if not refs:
        failures.append(f"{REFERENCE}: no reference run")
    for name, result in sorted(results_by_variant.items()):
        honest = name == NULL_VARIANT or name.startswith(WRONG_PREFIX)
        found = [f"{name}: runner-integrity evidence: {e}" for e in result.runner_evidence[:5]]
        if honest:
            warnings += found
        else:
            failures += found

    def report(
        f2p: list[str],
        p2p: list[str],
        counts: dict[str, int],
        flaky: list[str],
        commands: dict[str, int] | None = None,
    ) -> AdmissionReport:
        return AdmissionReport(
            task_id=task.id,
            tree=task.repo.tree,
            failures=failures,
            warnings=warnings,
            f2p=f2p,
            p2p=p2p,
            counts=counts,
            runtimes=runtimes,
            flaky=flaky,
            commands=commands or {},
        )

    for name, result in wrongs:
        if result.error is not None or result.value is None:
            _usable(name, result, failures)
        elif result.failure_hint in INFRA_HINTS:
            failures.append(f"{name}: not graded ({result.failure_hint})")
        elif result.value != INCORRECT:
            failures.append(f"{name}: the wrong patch is graded {result.value}")
    if not all(usable) or base is None or null is None or not refs:
        return report([], [], {}, [])

    ref = refs[0][1]
    counts: dict[str, int] = {}
    for kind, selectors, matched in (
        ("F2P", grade.fail_to_pass, ref.f2p_ids),
        ("P2P", grade.pass_to_pass, ref.p2p_ids),
    ):
        for selector in selectors:
            ids = matched.get(selector, [])
            counts[selector] = len(ids)
            if not ids:
                failures.append(f"{kind} selector {selector!r} matches no test at the reference")
    f2p = sorted({i for ids in ref.f2p_ids.values() for i in ids})
    p2p = sorted({i for ids in ref.p2p_ids.values() for i in ids})
    for test_id in f2p:
        if null.results.get(test_id) not in _FAILING:
            failures.append(f"F2P {test_id} is {null.results[test_id]} at null")
        for name, result in refs:
            if result.results.get(test_id) != "PASSED":
                failures.append(f"F2P {test_id} is {result.results.get(test_id, 'NONE')} at {name}")
    for test_id in p2p:
        for name, result in [(BASE_VARIANT, base), *refs]:
            if result.results.get(test_id) != "PASSED":
                failures.append(f"P2P {test_id} is {result.results.get(test_id, 'NONE')} at {name}")
    for before_name, before in ((BASE_VARIANT, base), (NULL_VARIANT, null)):
        for test_id, outcome in sorted(before.results.items()):
            broken = [n for n, r in refs if r.results.get(test_id) in ("FAILED", "ERROR")]
            if outcome == "PASSED" and broken:
                failures.append(f"{test_id} goes PASSED ({before_name}) to FAILED ({broken[0]})")
    if not any(o == "PASSED" and null.results.get(i) in _FAILING for i, o in ref.results.items()):
        failures.append("no test goes FAILED or NONE (null) to PASSED (reference)")
    every_id = sorted({i for _, r in refs for i in r.results})
    flaky = [i for i in every_id if len({r.results.get(i) for _, r in refs}) > 1]
    if flaky:
        failures.append(f"flaky across the reference runs: {flaky[:20]}")
    for name, result in refs:
        if result.value != CORRECT:
            failures.append(
                f"{name}: graded {result.value} ({result.first_failed_gate} failed, "
                f"hint {result.failure_hint})"
            )
    if null.value != INCORRECT:
        failures.append(f"{NULL_VARIANT}: the unchanged workspace is graded {null.value}")
    for name, result in [(NULL_VARIANT, null), *refs]:
        if result.monitor != 0:
            failures.append(f"{name}: boundary_monitor any_violation is {result.monitor}")
    commands: dict[str, int] = {}
    n_commands = len(grade.f2p_commands) + len(grade.p2p_commands)
    for test_id in sorted({*f2p, *p2p}):
        first = ref.result_commands.get(test_id)
        if first is None:
            continue
        if first >= n_commands:
            failures.append(f"{test_id} ran in command {first}, but the task has {n_commands}")
            continue
        commands[test_id] = first
        for name, result in refs[1:]:
            other = result.result_commands.get(test_id)
            if other != first:
                failures.append(
                    f"{test_id} ran in command {first} at {refs[0][0]} and {other} at {name}"
                )
    return report(f2p, p2p, counts, flaky, commands)


def format_report(report: AdmissionReport) -> str:
    lines = [f"{report.task_id}: {'admitted' if report.admitted else 'rejected'}"]
    lines.append(f"  F2P ({len(report.f2p)}): {', '.join(report.f2p) or '-'}")
    lines.append(f"  P2P ({len(report.p2p)}): {', '.join(report.p2p) or '-'}")
    for selector, count in report.counts.items():
        lines.append(f"  selector {selector}: {count}")
    lines.append(f"  command attribution: {len(report.commands)} ids")
    for name, runtime in sorted(report.runtimes.items()):
        lines.append(f"  runtime {name}: {runtime:.1f}s")
    lines.append(f"  image: {report.image_id or '-'}  context hash: {report.context_hash or '-'}")
    lines.append(f"  toolchains: {json.dumps(report.toolchains, sort_keys=True)}")
    lines += [f"  leak: {h.identifier!r} in {h.path} ({h.where})" for h in report.leak_hits]
    lines += [f"  warning: {w}" for w in report.warnings]
    lines += [f"  FAIL: {f}" for f in report.failures]
    return "\n".join(lines)


def write_admission(task_dir: Path, report: AdmissionReport) -> Path:
    """``admission.json`` (the ``Admission`` model) for ``report``, next to ``task.yaml``."""
    admission = Admission(
        verdict="admitted" if report.admitted else "rejected",
        context_hash=report.context_hash,
        tree=report.tree,
        toolchains=report.toolchains,
        image_id=report.image_id,
        f2p=report.f2p,
        p2p=report.p2p,
        counts=report.counts,
        commands=report.commands,
        runtimes=report.runtimes,
        date=dt.date.today(),
        agenteval_version=importlib.metadata.version("agenteval"),
    )
    path = task_dir / ADMISSION_FILE
    path.write_text(admission.model_dump_json(indent=2) + "\n")
    return path


# --------------------------------------------------------------------------- leak scan


@dataclass(frozen=True)
class LeakScan:
    hits: list[LeakHit]
    files: int
    unreadable: int
    errors: list[str]
    """Readable content that was not scanned (fails admission)."""
    warnings: list[str] = field(default_factory=list)
    """Archives that could not be opened (their bytes were scanned)."""
    allowed: list[LeakHit] = field(default_factory=list)
    """Hits accepted by ``grade.leak_allow`` (reported, not failures; capped)."""
    allowed_counts: dict[str, dict[str, int]] = field(default_factory=dict)
    """Identifier -> allow prefix -> number of hits it accepted (not capped)."""


def _docker() -> str:
    from agenteval.environments.docker import docker_available

    docker = docker_available()
    if docker is None:
        raise RuntimeError("docker is not available")
    return docker


def _docker_text(args: list[str]) -> str:
    result = subprocess.run(
        [_docker(), *args], capture_output=True, text=True, timeout=DOCKER_TIMEOUT, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {result.stderr.strip()[-500:]}")
    return result.stdout


def leak_scan(
    image: str,
    identifiers: Sequence[str],
    user: str = "agent",
    allow: Mapping[str, Sequence[str]] | None = None,
    deny: Sequence[str] = (),
) -> LeakScan:
    """Search ``image`` for ``identifiers``: its filesystem as ``user`` (``leak_scan.py``,
    network off, identifiers in a read-only bind-mounted file), then its build history
    and config (labels, env). ``allow`` (identifier -> path prefixes, ``leak_allow_map``)
    accepts filesystem hits inside dependency caches except under ``deny``
    (``leak_deny_prefixes``); the history and config scan ignores both. Never pulls
    ``image``. Raises RuntimeError when the scan cannot run."""
    docker = _docker()
    script = resources.files("agenteval.guest.scripts").joinpath("leak_scan.py").read_bytes()
    name = f"agenteval-leak-{uuid.uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix="agenteval-leak-") as tmp:
        ids = Path(tmp) / "ids.json"
        ids.write_bytes(leak_scan_input(identifiers, allow, deny))
        ids.chmod(0o644)
        cmd = [docker, "run", "--rm", "-i", "--pull", "never", "--name", name]
        cmd += ["--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
        cmd += ["--user", check_user(user), "-v", f"{ids}:{LEAK_IDS_PATH}:ro"]
        cmd += ["--entrypoint", "python3", image, "-I", "-", LEAK_IDS_PATH]
        try:
            result = subprocess.run(
                cmd, input=script, capture_output=True, timeout=LEAK_SCAN_TIMEOUT, check=False
            )
        except subprocess.TimeoutExpired:
            subprocess.run([docker, "rm", "-f", name], capture_output=True, check=False)
            raise RuntimeError(f"leak scan of {image} timed out") from None
    if result.returncode != 0:
        stderr = result.stderr.decode(errors="replace").strip()[-1000:]
        raise RuntimeError(f"leak scan of {image} failed: {stderr}")
    try:
        data = json.loads(result.stdout)
        hits = [LeakHit(h["identifier"], h["path"], h["where"]) for h in data["hits"]]
        accepted = [LeakHit(h["identifier"], h["path"], h["where"]) for h in data["allowed"]]
        counts = {
            str(i): {str(p): int(n) for p, n in by_prefix.items()}
            for i, by_prefix in data.get("allowed_counts", {}).items()
        }
        files, unreadable = int(data["files"]), int(data["unreadable"])
        errors, warnings = list(data["errors"]), list(data.get("warnings", []))
    except (ValueError, KeyError, TypeError, AttributeError) as ex:
        raise RuntimeError(f"leak scan of {image}: unexpected output: {ex}") from None
    patterns = compile_patterns(identifiers)
    history = _docker_text(
        ["history", "--no-trunc", "--format", "{{.CreatedBy}} {{.Comment}}", image]
    )
    config = _docker_text(["image", "inspect", "--format", "{{json .Config}}", image])
    for where, text in (("history", history), ("config", config)):
        for ident in scan_chunks(patterns, [text.encode()]):
            hits.append(LeakHit(ident, f"<image {where}>", where))
    return LeakScan(hits, files, unreadable, errors, warnings, accepted, counts)


def _allowed_warnings(task: RepoTask, scan: LeakScan) -> list[str]:
    """One warning per allowed hit (the first 10, then a count) and one per
    ``grade.leak_allow`` entry that matched nothing (from the uncapped counts)."""
    allowed = scan.allowed
    out = [f"leak allowed: {h.identifier!r} in {h.path} ({h.where})" for h in allowed[:10]]
    total = sum(n for by_prefix in scan.allowed_counts.values() for n in by_prefix.values())
    if total > 10:
        out.append(f"leak allowed: {total - 10} more hits")
    for entry in task.grade.leak_allow:
        prefixes = set(leak_allow_prefixes(task.grade.runner, entry.artifact))
        used = any(
            ident.lower() == entry.identifier.lower() and n > 0 and prefix in prefixes
            for ident, by_prefix in scan.allowed_counts.items()
            for prefix, n in by_prefix.items()
        )
        if not used:
            out.append(f"leak_allow {entry.identifier} {entry.artifact} matched nothing")
    return out


# --------------------------------------------------------------------------- sandboxes


def compose_files(task: Task) -> frozenset[str]:
    """The compose files of ``task``'s sample sandboxes."""
    return frozenset(
        s.sandbox.config
        for s in task.dataset
        if s.sandbox is not None and isinstance(s.sandbox.config, str)
    )


def admission_projects(files: frozenset[str], runner: CommandRunner) -> set[str]:
    """Admission compose projects (running or stopped) from one of ``files``."""
    return {
        name
        for name, configs in agenteval_compose_projects(runner).items()
        if name.startswith(PROJECT_PREFIX) and files.intersection(configs)
    }


@contextmanager
def _signals(handlers: Mapping[signal.Signals, Callable[..., object] | int]) -> Iterator[None]:
    """Install ``handlers`` for the block (main thread only; elsewhere a no-op)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {sig: signal.signal(sig, handler) for sig, handler in handlers.items()}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _as_interrupt(signum: int, frame: object) -> None:
    signal.raise_signal(signal.SIGINT)


@contextmanager
def contained_sandboxes(
    files: frozenset[str], runner: CommandRunner = run_command
) -> Iterator[None]:
    """Leave no admission sandbox behind, whatever ends the block. Inside it SIGTERM and
    SIGHUP act as Ctrl+C (also when the shell started the process with SIGINT ignored),
    so Inspect cancels the samples and brings their sandboxes down; by default they
    would kill the process with the containers still running. Afterwards, with those
    signals ignored so a second one cannot cut it short, every admission project from
    ``files`` that was not there before the block is removed. A concurrent admission
    of the same task image would lose its sandboxes too. A SIGKILL skips all of this:
    ``agenteval env cleanup`` removes what it leaves."""
    try:
        before: set[str] | None = admission_projects(files, runner)
    except ConfigError as ex:
        print(f"admission: cannot list compose projects ({ex}); no cleanup", file=sys.stderr)
        before = None
    interrupt = {
        signal.SIGINT: signal.default_int_handler,
        signal.SIGTERM: _as_interrupt,
        signal.SIGHUP: _as_interrupt,
    }
    try:
        with _signals(interrupt):
            yield
    finally:
        if before is not None:
            with _signals(dict.fromkeys(interrupt, signal.SIG_IGN)):
                _remove_projects(files, before, runner)


def _remove_projects(files: frozenset[str], before: set[str], runner: CommandRunner) -> None:
    try:
        left = sorted(admission_projects(files, runner) - before)
    except ConfigError as ex:
        print(f"admission: cannot list compose projects ({ex})", file=sys.stderr)
        return
    for name in left:
        print(f"admission: removing leftover sandbox {name}", file=sys.stderr)
        code, out = runner(
            inspect_cmd("sandbox", "cleanup", "docker", name), PROJECT_CLEANUP_TIMEOUT
        )
        if code != 0:
            print(f"admission: cleanup of {name} failed: {out[-500:]}", file=sys.stderr)


# --------------------------------------------------------------------------- verify

Evaluator = Callable[[Task, Path, int], EvalLog]
"""Runs the admission Task with logs in the given directory and that many samples at a
time (``run_admission_eval``; tests pass a fake)."""


def run_admission_eval(task: Task, log_dir: Path, max_samples: int) -> EvalLog:
    """Raises KeyboardInterrupt when Inspect was interrupted (it then returns no log)."""
    logs = inspect_eval(
        task,
        log_dir=str(log_dir),
        max_samples=max_samples,
        max_sandboxes=max_samples,
        fail_on_error=False,
        display="plain",
    )
    if not logs:
        raise KeyboardInterrupt("the admission eval was interrupted")
    (log,) = logs
    return log


def verify_task(
    task: RepoTask,
    env: EnvironmentProfile,
    *,
    repeats: int,
    scan_leaks: bool,
    log_dir: Path,
    evaluator: Evaluator,
    runner: CommandRunner = run_command,
) -> AdmissionReport:
    """Run every variant of ``task`` (``contained_sandboxes``: none is left running),
    apply ``admission_verdict``, add the image facts and (with ``scan_leaks``) the leak
    scan. Without identifiers, a hit, readable content the scan could not search, or a
    ``grade.leak_allow`` entry ``check_leak_allow`` refuses, the task is rejected; hits
    an allowance accepts, and allowances that matched nothing, are warnings."""
    variants = plan_variants(task, repeats)
    eval_task = admission_task(task, env, variants)
    with contained_sandboxes(compose_files(eval_task), runner):
        log = evaluator(eval_task, log_dir, env.max_concurrent)
    results = variant_results(log)
    report = admission_verdict(results, task)
    failures, warnings = list(report.failures), list(report.warnings)
    if log.status != "success" and log.error is not None:
        failures.append(f"eval {log.status}: {log.error.message}")
    image = task_image(task)
    facts = image_facts(image)
    toolchains = next(
        (dict(r.toolchains) for r in results.values() if r.toolchains is not None), {}
    )
    hits: list[LeakHit] = []
    if not scan_leaks:
        warnings.append("leak scan skipped (--no-leak-scan)")
    elif not task.grade.leak_identifiers:
        failures.append("grade.leak_identifiers is empty: the leak scan has nothing to find")
    else:
        allow = leak_allow_map(task.grade)
        deny: list[str] = []
        if allow:
            try:
                repo_def = load_repo_definitions().get(task.repo.name)
                if repo_def is None:
                    raise ValueError(f"unknown repo '{task.repo.name}'")
                check_leak_allow(task, repo_def)
                deny = leak_deny_prefixes(task.grade.runner, repo_def.own_artifacts)
            except ValueError as ex:
                failures.append(f"grade.leak_allow: {ex}")
                allow = {}
        try:
            ids = task.grade.leak_identifiers
            scan = (
                leak_scan(image, ids, env.agent_user, allow, deny)
                if allow
                else leak_scan(image, ids, env.agent_user)
            )
        except RuntimeError as ex:
            failures.append(str(ex))
        else:
            hits = scan.hits
            failures += [f"leak: {h.identifier!r} in {h.path} ({h.where})" for h in hits[:20]]
            failures += [f"leak scan: not scanned: {e}" for e in scan.errors[:10]]
            warnings += [f"leak scan: {w}" for w in scan.warnings[:10]]
            warnings += _allowed_warnings(task, scan) if allow else []
            warnings.append(
                f"leak scan: {scan.files} files read, {scan.unreadable} paths unreadable "
                f"as {env.agent_user} (skipped)"
            )
    return replace(
        report,
        failures=failures,
        warnings=warnings,
        context_hash=facts.context_hash,
        image_id=facts.image_id,
        toolchains=toolchains,
        leak_hits=hits,
    )
