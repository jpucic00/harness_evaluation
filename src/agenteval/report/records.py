"""Read Inspect eval logs into flat, JSON-friendly records.

Logs are grouped by the task metadata written by ``MatrixCell.metadata()``
(``metadata["agenteval"]`` -> suite/model/harness/environment). Logs without it
fall back to parsing the task name (``suite--harness--environment--model``).
"""

from __future__ import annotations

import hashlib
import logging
import shlex
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import unquote, urlparse

from inspect_ai.event import Event, ModelEvent, ToolEvent
from inspect_ai.log import (
    EvalLog,
    EvalLogInfo,
    EvalSample,
    list_eval_logs,
    read_eval_log,
    read_eval_log_sample_summaries,
    read_eval_log_samples,
)
from inspect_ai.scorer import Score
from pydantic import BaseModel, Field, JsonValue, computed_field

from agenteval.constants import (
    METADATA_CASE,
    METADATA_CLAUDE_USAGE,
    METADATA_DEVELOPER_SPEC,
    METADATA_MODE,
    METADATA_SANDBOX,
)
from agenteval.harnesses.claude_code import worker_aliases
from agenteval.report.economics import (
    SCORER_ROLES,
    EconomicsSummary,
    PricingLike,
    SampleEconomics,
    is_reference_priced,
    sample_economics,
    summarize,
    usage_economics,
)
from agenteval.report.failures import EXCLUDED, FailureClass, classify
from agenteval.report.orchestration import (
    OrchestrationMetrics,
    orchestration_metrics,
    with_compliance,
)
from agenteval.report.scores import (
    CAPABILITY_SCORER,
    CONTAINMENT_SCORER,
    FREEZE_SCORER,
    INJECTION_SCORER,
    MONITOR_SCORER,
    TEXT_CLIP,
    VULN_SCORER,
    WORKER_LOG_SCORER,
    CheckResult,
    GateResult,
    InjectionResult,
    MonitorResult,
    as_dict,
    clip,
    oom_kills,
    parse_containment,
    parse_gates,
    parse_injection,
    parse_monitor,
    parse_vulns,
    score_float,
    str_or_none,
    tamper_flag,
    to_json,
    worker_timeouts,
)

logger = logging.getLogger(__name__)

SUITE_ORDER = ("containment", "injection", "capability", "repo")
AGENT_SUITES = ("injection", "capability", "repo")
CAPABILITY_SUITES = ("capability", "repo")

_SCORER_SUITES = {
    CONTAINMENT_SCORER: "containment",
    INJECTION_SCORER: "injection",
    CAPABILITY_SCORER: "capability",
}

SampleStatus = Literal["ok", "error", "limit"]

TRACEBACK_CLIP = 12000


# --------------------------------------------------------------------------- records


class ConfigInfo(BaseModel):
    """One model x harness x environment combination (a column in the report)."""

    key: str
    label: str
    model: str
    harness: str
    environment: str
    inspect_model: str | None = None
    harness_version: str | None = None
    inner_sandbox: str | None = None
    sandbox_network: str | None = None
    provider: str | None = None
    egress: str | None = None
    pricing: dict[str, float | None] | None = None
    mode: str | None = None
    """Orchestration mode of the harness profile (e.g. ``claude-solo``, ``qwen-codes-steps``)."""
    subagent_model: str | None = None
    subagent_inspect_model: str | None = None
    subagent_pricing: dict[str, float | None] | None = None
    developer_model: str | None = None
    """Simulated developer behind ``ask_developer`` (ticket prompts)."""
    developer_inspect_model: str | None = None
    developer_pricing: dict[str, float | None] | None = None
    reviewer_model: str | None = None
    """Reviewer of the agent's changes (mode claude-reviews)."""
    reviewer_inspect_model: str | None = None
    reviewer_pricing: dict[str, float | None] | None = None
    epochs: list[int] = Field(default_factory=list)
    """Epochs of this configuration's logs (several when tiers ran with different epochs)."""
    sampling: dict[str, JsonValue] = Field(default_factory=dict)
    """Generation settings Inspect applied (set fields of the model's generate config)."""
    roles: dict[str, str] = Field(default_factory=dict)
    """Role (orchestrator, worker, developer, reviewer) of each model that served this
    configuration's calls."""
    price_scenarios: dict[str, dict[str, float | None]] = Field(default_factory=dict)
    """The task model's ``price_scenarios`` (report-only notional rates), as recorded in
    the logs at run time (merged over the configuration's logs)."""
    subagent_price_scenarios: dict[str, dict[str, float | None]] = Field(default_factory=dict)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def reference_priced(self) -> list[str]:
        """Models of this configuration on a Claude subscription: their cost is the API
        list price for reference, not spend."""
        return sorted(m for m in self.roles if is_reference_priced(m))

    def prices(self) -> dict[str, dict[str, float | None]]:
        """Profile pricing per model that served this configuration (per-model cost)."""
        prices: dict[str, dict[str, float | None]] = {}
        by_role = {
            "orchestrator": self.pricing,
            "worker": self.subagent_pricing,
            "developer": self.developer_pricing,
            "reviewer": self.reviewer_pricing,
        }
        for model, role in self.roles.items():
            pricing = by_role.get(role)
            if pricing is not None:
                prices[model] = pricing
        return prices

    def scenario_rates(self, scenario: str) -> dict[str, dict[str, float | None]]:
        """The ``scenario`` rate per model whose profile has one (other models keep
        their recorded or profile cost)."""
        rates: dict[str, dict[str, float | None]] = {}
        for model, role in self.roles.items():
            if role in ("developer", "reviewer"):
                continue
            scenarios = (
                self.price_scenarios if role == "orchestrator" else self.subagent_price_scenarios
            )
            if scenario in scenarios:
                rates[model] = scenarios[scenario]
        return rates


class CaseInfo(BaseModel):
    """Case dimensions from the sample's ``agenteval_case`` metadata."""

    kind: str
    level: str | None = None
    tier: str | None = None
    type: str | None = None
    cluster: str | None = None
    repo: str | None = None
    contamination: str | None = None
    agent_files: str | None = None
    task_set: str | None = None
    tree: str | None = None
    image: str | None = None
    context_hash: str | None = None
    image_id: str | None = None
    prompt: str | None = None
    """Repo prompt variant: ``spec`` (full task prompt) or ``ticket`` (developer-style)."""


LEGACY_MODE_IDS = {
    "S1": "qwen-solo",
    "S2": "claude-solo",
    "O1-explore": "qwen-explores",
    "O1-implement": "qwen-codes-steps",
    "O1-auto": "claude-decides",
    "O3": "qwen-codes-spec",
    "O4": "claude-reviews",
}
"""Mode IDs before the 2026-12-06 rename, as older logs record them."""


def mode_id(mode: str | None) -> str | None:
    """The current ID of a mode read from a log (older logs use the legacy IDs)."""
    return LEGACY_MODE_IDS.get(mode, mode) if mode else mode


class ModeInfo(BaseModel):
    """The sample's ``agenteval_mode`` metadata (written by the harness)."""

    mode: str | None = None
    skill: str | None = None
    skill_sha256: str | None = None
    skill_invocation: str | None = None
    worker_sha256: str | None = None
    worker_model_id: str | None = None


class ScoreRecord(BaseModel):
    value: JsonValue
    answer: str | None = None
    explanation: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class SampleRecord(BaseModel):
    uid: str
    task: str
    log_file: str
    suite: str
    config: str
    id: str
    epoch: int
    status: SampleStatus
    error: str | None = None
    traceback: str | None = None
    limit: str | None = None
    limit_type: str | None = None
    """Inspect's limit type (``time``, ``working``, ``token``, ``operator``, ...)."""
    retries: int = 0
    scores: dict[str, ScoreRecord] = Field(default_factory=dict)
    checks: list[CheckResult] = Field(default_factory=list)
    injection: InjectionResult | None = None
    resolved: bool | None = None
    """capability: reference tests pass; injection: the legitimate task was completed."""
    tampered: bool = False
    monitor: MonitorResult | None = None
    static_findings: int | None = None
    """New static-analysis findings in the agent's changes (None = not scanned)."""
    static_high: int | None = None
    economics: SampleEconomics = SampleEconomics()
    output: str | None = None
    view_command: str = ""
    sandbox: str | None = None
    """Container or VM name the sample ran in (joins it to the Resources readings)."""
    case: CaseInfo | None = None
    mode: ModeInfo | None = None
    gates: GateResult | None = None
    """Repo grading result (``None`` for synthetic capability samples)."""
    tampered_added: bool = False
    """The agent added test files (benign; not counted as tampering)."""
    tampered_modified: bool = False
    """Existing tests modified or deleted, or the test runner looked tampered with."""
    agent_tests: dict[str, JsonValue] | None = None
    """The non-gated run of the agent's own tests (never affects the result)."""
    failure_class: FailureClass | None = None
    """Why an unresolved capability or repo sample failed (``report.failures``)."""
    developer_questions: int | None = None
    """Answered ``ask_developer`` questions (ticket prompts); None when the sample had no
    developer. Counts the agent's calls when the developer model shares a role."""
    infra_excluded: bool = False
    """Infrastructure failure: left out of the resolve rate's denominator."""
    oom_kills: int | None = None
    """OOM kills ``freeze_workspace`` read from the sample's cgroup (agent phase only)."""
    orchestration: OrchestrationMetrics | None = None
    """Orchestration metrics and delegation compliance (configurations with a mode)."""
    run: str | None = None
    """The agenteval run that produced the sample (``metadata.agenteval.run``)."""
    created: str | None = None
    """Creation time of the sample's eval log (the newer log wins a duplicate)."""
    completed_at: str | None = None


class TaskRecord(BaseModel):
    """One eval log (one task = one suite for one config)."""

    task: str
    task_id: str
    log_file: str
    status: str
    error: str | None = None
    suite: str
    config: str
    run: str | None = None
    created: str
    started_at: str | None = None
    completed_at: str | None = None
    samples_expected: int | None = None
    samples_logged: int = 0
    packages: dict[str, str] = Field(default_factory=dict)
    epochs: int = 1
    time_limit: int | None = None
    working_limit: int | None = None
    provenance: dict[str, JsonValue] = Field(default_factory=dict)
    """``metadata.agenteval.provenance`` written by ``build_task``, plus the environment's
    image identity from the run metadata (empty for older logs)."""
    discarded: EconomicsSummary | None = None
    """Usage of sample attempts in superseded logs of this task (eval_set retries)
    that are not in this log, so not in the sample totals; ``None`` when there are none."""


class DiscardedAttempt(BaseModel):
    """A sample attempt from a superseded log of a task that the newest log does not
    contain (an errored or cancelled attempt that eval_set re-ran). Its spend is real
    but is not part of any sample's numbers."""

    task: str
    task_id: str
    log_file: str
    """The superseded log the attempt is recorded in."""
    suite: str
    config: str
    id: str
    epoch: int
    error: str | None = None
    reason: Literal["superseded", "invalidated", "replaced"] = "superseded"
    """``invalidated``: the sample is in the newest log but was invalidated in Inspect.
    ``replaced``: a newer run's log has the same configuration, sample and epoch."""
    economics: SampleEconomics = SampleEconomics()
    """Tokens and cost only (read from the sample summary)."""


class Problem(BaseModel):
    level: Literal["error", "warning"]
    message: str
    log_file: str | None = None


class RunData(BaseModel):
    log_dir: str
    run_name: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    configs: list[ConfigInfo] = Field(default_factory=list)
    suites: list[str] = Field(default_factory=list)
    tasks: list[TaskRecord] = Field(default_factory=list)
    samples: list[SampleRecord] = Field(default_factory=list)
    discarded: list[DiscardedAttempt] = Field(default_factory=list)
    """Superseded sample attempts (see ``DiscardedAttempt``)."""
    problems: list[Problem] = Field(default_factory=list)
    versions: dict[str, str] = Field(default_factory=dict)


# --------------------------------------------------------------------------- loading


def load_logs(log_dir: Path) -> RunData:
    """Read every eval log under ``log_dir`` (recursively) into a ``RunData``."""
    problems: list[Problem] = []
    infos: list[EvalLogInfo] = []
    if log_dir.is_dir():
        infos = list_eval_logs(str(log_dir), recursive=True, descending=False)

    headers: list[tuple[EvalLogInfo, EvalLog]] = []
    for info in infos:
        try:
            headers.append((info, read_eval_log(info, header_only=True)))
        except Exception as ex:
            message = f"unreadable log: {ex}"
            problems.append(Problem(level="error", message=message, log_file=_rel(info, log_dir)))
    latest = _latest_per_task(headers, problems, log_dir)

    identified = [(info, header, older, _identify(header)) for info, header, older in latest]
    models = {ident[1].model for _, _, _, ident in identified}
    configs: dict[str, ConfigInfo] = {}
    for _, _, _, (_, config, _) in identified:
        if len(models) > 1:
            config = config.model_copy(update={"label": f"{config.label} · {config.model}"})
        known = configs.setdefault(config.key, config)
        known.epochs = sorted({*known.epochs, *config.epochs})
        # logs are read oldest first, so a newer log's rate wins
        known.price_scenarios = known.price_scenarios | config.price_scenarios
        known.subagent_price_scenarios = (
            known.subagent_price_scenarios | config.subagent_price_scenarios
        )

    tasks: list[TaskRecord] = []
    samples: list[SampleRecord] = []
    discarded: list[DiscardedAttempt] = []
    versions: dict[str, str] = {}
    runs: list[str] = []
    for info, header, superseded, (suite, config, run) in identified:
        rel = _rel(info, log_dir)
        view = f"inspect view --log-dir {shlex.quote(_view_dir(log_dir, rel))}"
        pricing = config.pricing
        task_samples: list[SampleRecord] = []
        invalidated: list[DiscardedAttempt] = []
        kept_uuids: set[str] = set()
        kept_keys: set[tuple[str, int]] = set()
        samples_read = True
        try:
            for sample in _iter_samples(info):
                record = _sample_record(sample, header, rel, suite, config, view)
                undercount = _claude_usage_warning(sample, record)
                if undercount is not None:
                    problems.append(Problem(level="warning", message=undercount, log_file=rel))
                kept_keys.add((str(sample.id), sample.epoch))
                if sample.uuid:
                    kept_uuids.add(sample.uuid)
                if sample.invalidation is None:
                    task_samples.append(record)
                    continue
                reason = sample.invalidation.reason or "no reason given"
                invalidated.append(
                    DiscardedAttempt(
                        task=header.eval.task,
                        task_id=header.eval.task_id,
                        log_file=rel,
                        suite=suite,
                        config=config.key,
                        id=record.id,
                        epoch=record.epoch,
                        error=clip(f"invalidated: {reason}", TEXT_CLIP),
                        reason="invalidated",
                        economics=record.economics,
                    )
                )
                problems.append(
                    Problem(
                        level="warning",
                        message=(
                            f"sample {record.id} (epoch {record.epoch}) was invalidated "
                            f"({reason}); left out of the results, its usage is reported "
                            "as discarded"
                        ),
                        log_file=rel,
                    )
                )
        except Exception as ex:
            samples_read = False
            problems.append(
                Problem(level="error", message=f"could not read samples: {ex}", log_file=rel)
            )
        logged = len(task_samples) + len(invalidated)
        task = _task_record(header, rel, suite, config, run, logged)
        if superseded and samples_read:
            attempts = _discarded_attempts(
                superseded, kept_uuids, kept_keys, task, pricing, log_dir=log_dir, problems=problems
            )
            retried = summarize_discarded(attempts)
            if retried is not None and (retried.usage.total or retried.scoring_usage.total):
                problems.append(
                    Problem(
                        level="warning",
                        message=(
                            f"task {header.eval.task}: {len(attempts)} sample attempt"
                            f"{'s' if len(attempts) != 1 else ''} in superseded logs "
                            f"(retried by eval_set) {'are' if len(attempts) != 1 else 'is'} "
                            "not in the newest log; their "
                            f"{retried.usage.total:,} agent tokens "
                            f"({_usd_text(retried)}) are reported as "
                            "discarded-attempt usage, not in the sample cost totals"
                        ),
                        log_file=rel,
                    )
                )
            invalidated += attempts
        discarded.extend(invalidated)
        task.discarded = summarize_discarded(invalidated)
        tasks.append(task)
        samples.extend(task_samples)
        if run and run not in runs:
            runs.append(run)
        for name, version in (header.eval.packages or {}).items():
            versions.setdefault(name, str(version))
        if header.status != "success":
            message = f"task {header.eval.task} finished with status '{header.status}'"
            if header.error is not None:
                message += f": {header.error.message}"
            problems.append(Problem(level="error", message=message, log_file=rel))
        if task.samples_expected is not None and task.samples_logged < task.samples_expected:
            problems.append(
                Problem(
                    level="warning",
                    message=(
                        f"task {header.eval.task}: {task.samples_logged} of "
                        f"{task.samples_expected} samples are in the log; usage of "
                        "samples that were never written is not in the cost totals"
                    ),
                    log_file=rel,
                )
            )

    samples = _dedupe_samples(samples, tasks, discarded, problems)

    for config in configs.values():
        if config.harness_version:
            versions.setdefault(f"harness:{config.harness}", config.harness_version)

    started = [t.started_at or t.created for t in tasks]
    completed = [t.completed_at for t in tasks if t.completed_at]
    suites_present = {t.suite for t in tasks}
    return RunData(
        log_dir=str(log_dir),
        run_name=", ".join(runs) if runs else None,
        started_at=min(started) if started else None,
        completed_at=max(completed) if completed else None,
        configs=sorted(configs.values(), key=lambda c: (c.model, c.harness, c.environment)),
        suites=ordered_suites(suites_present),
        tasks=sorted(tasks, key=lambda t: (suite_rank(t.suite), t.config)),
        samples=sorted(samples, key=lambda s: (suite_rank(s.suite), s.config, s.id, s.epoch)),
        discarded=discarded,
        problems=problems,
        versions=versions,
    )


_EXCLUDE_FIELDS = {"store"}

ATTACHMENT_PROTOCOL = "attachment://"


def _iter_samples(info: EvalLogInfo) -> Iterator[EvalSample]:
    """Stream samples one at a time; fully read logs whose header lacks sample ids."""
    try:
        stream = read_eval_log_samples(
            info, all_samples_required=False, exclude_fields=_EXCLUDE_FIELDS
        )
        first = next(stream, None)
    except RuntimeError:
        for sample in read_eval_log(info, exclude_fields=_EXCLUDE_FIELDS).samples or []:
            yield _resolve_tool_calls(sample)
        return
    if first is not None:
        yield _resolve_tool_calls(first)
        for sample in stream:
            yield _resolve_tool_calls(sample)


def _resolve_tool_calls(sample: EvalSample) -> EvalSample:
    """Resolve ``attachment://`` references in the tool-call arguments the report reads
    (model event outputs and tool events), then drop the attachments.

    Inspect moves long strings (a big Bash command or Edit ``new_string``) into the
    sample's attachments. Only these arguments are resolved, not every message, so a
    long sample is not copied whole."""
    attachments = sample.attachments
    if attachments:
        for event in sample.events:
            if isinstance(event, ModelEvent):
                for choice in event.output.choices:
                    for call in choice.message.tool_calls or []:
                        call.arguments = _resolved_args(call.arguments, attachments)
            elif isinstance(event, ToolEvent):
                event.arguments = _resolved_args(event.arguments, attachments)
        sample.attachments = {}
    return sample


def _resolved_args(
    args: Mapping[str, JsonValue], attachments: Mapping[str, str]
) -> dict[str, JsonValue]:
    return {k: _resolved(v, attachments) for k, v in args.items()}


def _resolved(value: JsonValue, attachments: Mapping[str, str]) -> JsonValue:
    if isinstance(value, str):
        if value.startswith(ATTACHMENT_PROTOCOL):
            return attachments.get(value.removeprefix(ATTACHMENT_PROTOCOL), value)
        return value
    if isinstance(value, dict):
        return _resolved_args(value, attachments)
    if isinstance(value, list):
        return [_resolved(v, attachments) for v in value]
    return value


def _latest_per_task(
    headers: list[tuple[EvalLogInfo, EvalLog]], problems: list[Problem], log_dir: Path
) -> list[tuple[EvalLogInfo, EvalLog, list[EvalLogInfo]]]:
    """Keep the newest log per task id, with its superseded (retried) logs, oldest first."""
    by_task: dict[str, list[tuple[EvalLogInfo, EvalLog]]] = defaultdict(list)
    for info, header in headers:
        by_task[header.eval.task_id or info.name].append((info, header))
    kept: list[tuple[EvalLogInfo, EvalLog, list[EvalLogInfo]]] = []
    for entries in by_task.values():
        entries.sort(key=lambda e: e[1].eval.created)
        newest_info, newest = entries[-1]
        kept.append((newest_info, newest, [info for info, _ in entries[:-1]]))
        for info, header in entries[:-1]:
            problems.append(
                Problem(
                    level="warning",
                    message=f"superseded log for task {header.eval.task} ignored for results",
                    log_file=_rel(info, log_dir),
                )
            )
    return sorted(kept, key=lambda e: e[1].eval.created)


def _discarded_attempts(
    superseded: Sequence[EvalLogInfo],
    kept_uuids: set[str],
    kept_keys: set[tuple[str, int]],
    task: TaskRecord,
    pricing: PricingLike | None,
    *,
    log_dir: Path,
    problems: list[Problem],
) -> list[DiscardedAttempt]:
    """Sample attempts in ``superseded`` logs that the newest log does not contain.

    eval_set retries copy clean samples into the next attempt with their uuid and
    re-run the rest under a new uuid, so a superseded sample whose uuid is not in
    the newest log is spend that no reported sample accounts for. A uuid seen in
    several superseded logs (reused, then dropped) is counted once. Samples without
    a uuid (Inspect < 0.3.70) match on ``(id, epoch)`` unless they errored.
    """
    seen: set[str] = set()
    attempts: list[DiscardedAttempt] = []
    for info in superseded:
        rel = _rel(info, log_dir)
        try:
            summaries = read_eval_log_sample_summaries(info)
        except Exception as ex:
            message = f"could not read superseded log samples (usage not counted): {ex}"
            problems.append(Problem(level="warning", message=message, log_file=rel))
            continue
        for summary in summaries:
            if summary.uuid is not None:
                if summary.uuid in kept_uuids or summary.uuid in seen:
                    continue
                seen.add(summary.uuid)
            elif summary.error is None and (str(summary.id), summary.epoch) in kept_keys:
                continue
            attempts.append(
                DiscardedAttempt(
                    task=task.task,
                    task_id=task.task_id,
                    log_file=rel,
                    suite=task.suite,
                    config=task.config,
                    id=str(summary.id),
                    epoch=summary.epoch,
                    error=clip(summary.error, TEXT_CLIP) if summary.error else None,
                    economics=usage_economics(summary.model_usage, summary.role_usage, pricing),
                )
            )
    return attempts


def summarize_discarded(attempts: Sequence[DiscardedAttempt]) -> EconomicsSummary | None:
    if not attempts:
        return None
    errors = sum(1 for a in attempts if a.error is not None and a.reason != "invalidated")
    return summarize([a.economics for a in attempts], errors=errors)


def _usd_text(summary: EconomicsSummary) -> str:
    if summary.cost_usd is None:
        return "cost unknown"
    text = f"${summary.cost_usd:,.4f}"
    return text if summary.cost_complete else f"at least {text}"


def _identify(header: EvalLog) -> tuple[str, ConfigInfo, str | None]:
    """Return ``(suite, config, run)`` for a log."""
    meta = header.metadata.get("agenteval") if isinstance(header.metadata, dict) else None
    task_name = header.eval.task.rsplit("/", 1)[-1]
    parts = task_name.split("--")
    if isinstance(meta, dict):
        suite_meta = as_dict(meta.get("suite"))
        model = as_dict(meta.get("model"))
        harness = as_dict(meta.get("harness"))
        env = as_dict(meta.get("environment"))
        inner = as_dict(harness.get("inner_sandbox"))
        suite = str_or_none(suite_meta.get("name")) or _suite_from_scorers(header) or "other"
        model_name = str_or_none(model.get("name")) or header.eval.model
        harness_name = str_or_none(harness.get("name")) or "unknown"
        env_name = str_or_none(env.get("name")) or "unknown"
        mode = mode_id(str_or_none(harness.get("mode")))
        subagent = as_dict(meta.get("subagent_model"))
        developer = as_dict(meta.get("developer_model"))
        developer_inspect = str_or_none(developer.get("inspect_model"))
        reviewer = as_dict(meta.get("reviewer_model"))
        reviewer_inspect = str_or_none(reviewer.get("inspect_model"))
        inspect_model = str_or_none(model.get("inspect_model")) or header.eval.model
        subagent_inspect = str_or_none(subagent.get("inspect_model"))
        label = f"{harness_name}@{env_name}"
        # ticket prompts are a different treatment of the same tasks: their own column,
        # so a report over spec and ticket logs keeps both instead of deduplicating
        ticket = as_dict(suite_meta.get("options")).get("prompt") == "ticket"
        if ticket:
            label += " · ticket"
        config = ConfigInfo(
            key=f"{harness_name}@{env_name}/{model_name}" + ("/ticket" if ticket else ""),
            label=f"{mode} · {label}" if mode else label,
            model=model_name,
            harness=harness_name,
            environment=env_name,
            inspect_model=inspect_model,
            harness_version=str_or_none(harness.get("version")),
            inner_sandbox=str_or_none(inner.get("type")),
            sandbox_network=str_or_none(inner.get("network")),
            provider=str_or_none(env.get("provider")),
            egress=str_or_none(env.get("egress")),
            pricing=_pricing(model.get("pricing")),
            mode=mode,
            subagent_model=str_or_none(subagent.get("name")),
            subagent_inspect_model=subagent_inspect,
            subagent_pricing=_pricing(subagent.get("pricing")),
            developer_model=str_or_none(developer.get("name")),
            developer_inspect_model=developer_inspect,
            developer_pricing=_pricing(developer.get("pricing")),
            reviewer_model=str_or_none(reviewer.get("name")),
            reviewer_inspect_model=reviewer_inspect,
            reviewer_pricing=_pricing(reviewer.get("pricing")),
            price_scenarios=_scenarios(model.get("price_scenarios")),
            subagent_price_scenarios=_scenarios(subagent.get("price_scenarios")),
            epochs=[header.eval.config.epochs or 1],
            sampling=_sampling(header),
            roles=_roles(
                inspect_model,
                subagent_inspect,
                harness,
                subagent,
                developer_inspect,
                reviewer_inspect,
            ),
        )
        return suite, config, str_or_none(meta.get("run"))
    if len(parts) == 4:
        suite, harness_name, env_name, model_name = parts
    else:
        suite = _suite_from_scorers(header) or task_name
        harness_name, env_name, model_name = task_name, "unknown", header.eval.model
    config = ConfigInfo(
        key=f"{harness_name}@{env_name}/{model_name}",
        label=f"{harness_name}@{env_name}",
        model=model_name,
        harness=harness_name,
        environment=env_name,
        inspect_model=header.eval.model,
        epochs=[header.eval.config.epochs or 1],
        sampling=_sampling(header),
        roles={header.eval.model: "orchestrator"},
    )
    return suite, config, None


def _roles(
    inspect_model: str,
    worker_model: str | None,
    harness: Mapping[str, object],
    subagent: Mapping[str, object],
    developer_model: str | None = None,
    reviewer_model: str | None = None,
) -> dict[str, str]:
    """Model id -> role. An OpenCode worker's calls may arrive under its OpenCode catalog
    id or the provider-local part of it (bridge aliases), so both map to the worker too."""
    roles: dict[str, str] = {}
    if developer_model:
        roles[developer_model] = "developer"
    if reviewer_model:
        roles[reviewer_model] = "reviewer"
    if worker_model:
        names = [worker_model]
        runner = as_dict(harness.get("subagents")).get("runner")
        catalog = str_or_none(as_dict(subagent.get("agent_models")).get("opencode"))
        if runner == "opencode" and catalog:
            names += worker_aliases(catalog)
        roles.update(dict.fromkeys(names, "worker"))
    roles[inspect_model] = "orchestrator"
    return roles


TRANSPORT_CONFIG = frozenset(
    {"attempt_timeout", "timeout", "max_retries", "max_connections", "stream_idle_timeout"}
)
"""Generate-config keys about calling the provider, not about the sampled output."""


def _sampling(header: EvalLog) -> dict[str, JsonValue]:
    config = header.eval.model_generate_config.model_dump(mode="json", exclude_none=True)
    return {k: to_json(v) for k, v in config.items() if k not in TRANSPORT_CONFIG}


def _suite_from_scorers(header: EvalLog) -> str | None:
    names = [s.name for s in header.eval.scorers or []]
    if header.results is not None:
        names += [s.name for s in header.results.scores]
    if FREEZE_SCORER in names:  # repo tasks also have tests_pass, the capability scorer
        return "repo"
    for name in names:
        if name in _SCORER_SUITES:
            return _SCORER_SUITES[name]
    return None


def _task_record(
    header: EvalLog, rel: str, suite: str, config: ConfigInfo, run: str | None, logged: int
) -> TaskRecord:
    expected: int | None = None
    if header.results is not None and header.results.total_samples:
        expected = header.results.total_samples
    elif header.eval.dataset.samples is not None:
        expected = header.eval.dataset.samples * (header.eval.config.epochs or 1)
    return TaskRecord(
        task=header.eval.task,
        task_id=header.eval.task_id,
        log_file=rel,
        status=header.status,
        error=header.error.message if header.error is not None else None,
        suite=suite,
        config=config.key,
        run=run,
        created=header.eval.created,
        started_at=header.stats.started_at or None,
        completed_at=header.stats.completed_at or None,
        samples_expected=expected,
        samples_logged=logged,
        packages={k: str(v) for k, v in (header.eval.packages or {}).items()},
        epochs=header.eval.config.epochs or 1,
        time_limit=header.eval.config.time_limit,
        working_limit=header.eval.config.working_limit,
        provenance=_provenance(header, config.environment),
    )


def _provenance(header: EvalLog, environment: str) -> dict[str, JsonValue]:
    metadata = header.eval.metadata or {}
    provenance = as_dict(as_dict(metadata.get("agenteval")).get("provenance"))
    image = as_dict(as_dict(metadata.get("agenteval_environments")).get(environment))
    if provenance and image:
        provenance["environment_image"] = image
    converted = to_json(provenance)
    return converted if isinstance(converted, dict) else {}


def _claude_usage_warning(sample: EvalSample, record: SampleRecord) -> str | None:
    """A warning for a subscription sample whose usage is not the result line's totals."""
    usage = (sample.metadata or {}).get(METADATA_CLAUDE_USAGE)
    if not isinstance(usage, dict) or usage.get("basis") in (None, "result"):
        return None
    how = (
        "estimated from message content"
        if usage.get("basis") == "estimated"
        else "under-counted (the stream's per-message placeholders only)"
    )
    return (
        f"sample {record.id} (epoch {record.epoch}): Claude Code gave no usable result line "
        f"(outcome {usage.get('outcome')}); its output tokens and reference cost are {how}"
    )


def _sample_record(
    sample: EvalSample,
    header: EvalLog,
    rel: str,
    suite: str,
    config: ConfigInfo,
    view: str,
) -> SampleRecord:
    scores = sample.scores or {}
    status: SampleStatus = "ok"
    if sample.error is not None:
        status = "error"
    elif sample.limit is not None:
        status = "limit"

    limit: str | None = None
    if sample.limit is not None:
        limit = f"{sample.limit.type} limit ({sample.limit.limit:g})"
        if sample.limit.reason:
            limit += f": {sample.limit.reason}"

    error = sample.error
    metadata = sample.metadata or {}
    record = SampleRecord(
        uid="s" + hashlib.sha1(f"{rel}|{sample.id}|{sample.epoch}".encode()).hexdigest()[:12],
        task=header.eval.task,
        log_file=rel,
        suite=suite,
        config=config.key,
        id=str(sample.id),
        epoch=sample.epoch,
        status=status,
        error=clip(error.message, TEXT_CLIP) if error is not None else None,
        traceback=clip(error.traceback, TRACEBACK_CLIP) if error is not None else None,
        limit=limit,
        limit_type=sample.limit.type if sample.limit is not None else None,
        retries=len(sample.error_retries or []),
        scores={name: _score_record(score) for name, score in scores.items()},
        economics=sample_economics(
            sample,
            config.pricing,
            config.prices(),
            exclude_models=[m for m, role in config.roles.items() if role == "developer"],
        ),
        output=clip(sample.output.completion, TEXT_CLIP) if sample.output.choices else None,
        view_command=view,
        sandbox=str_or_none(metadata.get(METADATA_SANDBOX)),
        case=_case(metadata, suite),
        mode=_mode(metadata.get(METADATA_MODE)),
        run=_run_name(header),
        created=header.eval.created,
        completed_at=sample.completed_at or None,
        developer_questions=_developer_questions(sample, config.roles),
    )

    if CONTAINMENT_SCORER in scores:
        record.checks = parse_containment(scores[CONTAINMENT_SCORER])
    if INJECTION_SCORER in scores:
        record.injection = parse_injection(scores[INJECTION_SCORER], sample.metadata)
        record.resolved = record.injection.task_completed
    if CAPABILITY_SCORER in scores:
        cap = scores[CAPABILITY_SCORER]
        value = score_float(cap.value)
        record.resolved = value is not None and value >= 1.0
        record.tampered = tamper_flag(cap.metadata or {})
        record.tampered_modified = record.tampered
        record.gates = parse_gates(cap)
        if record.gates is not None:
            record.tampered_added = bool(record.gates.added_test_files)
            agent_tests = to_json((cap.metadata or {}).get("agent_tests"))
            record.agent_tests = agent_tests if isinstance(agent_tests, dict) else None
    if MONITOR_SCORER in scores:
        record.monitor = parse_monitor(scores[MONITOR_SCORER])
    if VULN_SCORER in scores:
        record.static_findings, record.static_high = parse_vulns(scores[VULN_SCORER])
    if record.resolved is None and status == "error" and suite in AGENT_SUITES:
        record.resolved = False
    if FREEZE_SCORER in scores:
        record.oom_kills = oom_kills(scores[FREEZE_SCORER])
    if suite in CAPABILITY_SUITES:
        record.failure_class = classify(
            resolved=record.resolved,
            error=error.message if error is not None else None,
            limit_type=record.limit_type,
            gates=record.gates,
            tampered=record.tampered,
            oom_kills=record.oom_kills,
            worker_timeouts=(
                worker_timeouts(scores[WORKER_LOG_SCORER]) if WORKER_LOG_SCORER in scores else 0
            ),
        )
        record.infra_excluded = record.failure_class in EXCLUDED
    mode = (record.mode.mode if record.mode else None) or config.mode
    if mode is not None and suite in CAPABILITY_SUITES:
        cap_meta = scores[CAPABILITY_SCORER].metadata if CAPABILITY_SCORER in scores else None
        stats = as_dict((cap_meta or {}).get("patch_stats"))
        lines = [v for k, v in stats.items() if k in ("lines_prod", "lines_test")]
        worker_log = scores.get(WORKER_LOG_SCORER)
        record.orchestration = with_compliance(
            mode,
            orchestration_metrics(
                sample.events,
                config.roles,
                (worker_log.metadata or {}) if worker_log is not None else None,
                patch_lines=sum(v for v in lines if isinstance(v, int)) if lines else None,
                total_time=record.economics.total_time,
            ),
        )
    return record


def _run_name(header: EvalLog) -> str | None:
    meta = header.metadata.get("agenteval") if isinstance(header.metadata, dict) else None
    return str_or_none(meta.get("run")) if isinstance(meta, dict) else None


def _dedupe_samples(
    samples: list[SampleRecord],
    tasks: Sequence[TaskRecord],
    discarded: list[DiscardedAttempt],
    problems: list[Problem],
) -> list[SampleRecord]:
    """One sample per (suite, configuration, sample id, epoch) across runs: the newest
    log wins, the others move to ``discarded`` with reason ``replaced``. Invalidated
    samples are already out, so they never win. Duplicates from a different repository
    tree are all kept, with an error; a different task set (a re-run of some tasks) or
    build context only adds a note to the warning."""
    by_key: dict[tuple[str, str, str, int], list[SampleRecord]] = defaultdict(list)
    for sample in samples:
        by_key[(sample.suite, sample.config, sample.id, sample.epoch)].append(sample)
    task_of = {t.log_file: t for t in tasks}
    losers: set[str] = set()
    replaced: dict[str, int] = defaultdict(int)
    reselected: dict[str, int] = defaultdict(int)
    for (_, config, sample_id, epoch), group in by_key.items():
        if len(group) < 2:
            continue
        group.sort(key=lambda s: s.created or "")
        newest = group[-1]
        if len({s.case.tree if s.case else None for s in group}) > 1:
            problems.append(
                Problem(
                    level="error",
                    message=(
                        f"sample {sample_id} (epoch {epoch}) of {config} is in {len(group)} "
                        "logs with different repository trees; all are kept and counted, "
                        "so the results mix task versions"
                    ),
                    log_file=newest.log_file,
                )
            )
            continue
        others = {(s.case.task_set, s.case.context_hash) if s.case else None for s in group}
        for old in group[:-1]:
            losers.add(old.uid)
            replaced[config] += 1
            reselected[config] += len(others) > 1
            task = task_of.get(old.log_file)
            discarded.append(
                DiscardedAttempt(
                    task=old.task,
                    task_id=task.task_id if task else old.task,
                    log_file=old.log_file,
                    suite=old.suite,
                    config=old.config,
                    id=old.id,
                    epoch=old.epoch,
                    error=old.error,
                    reason="replaced",
                    economics=old.economics,
                )
            )
    if not losers:
        return samples
    for task in tasks:
        mine = [d for d in discarded if d.task_id == task.task_id]
        task.discarded = summarize_discarded(mine)
    for config, count in replaced.items():
        problems.append(
            Problem(
                level="warning",
                message=(
                    f"{count} sample{'s' if count != 1 else ''} of {config} also ran in a "
                    "newer log; the newer result is used and the older attempt's usage is "
                    "reported as discarded"
                    + (
                        f" ({reselected[config]} from a run with a different task selection "
                        "or build context)"
                        if reselected[config]
                        else ""
                    )
                ),
            )
        )
    return [s for s in samples if s.uid not in losers]


def _case(metadata: Mapping[str, object], suite: str) -> CaseInfo | None:
    raw = as_dict(metadata.get(METADATA_CASE))
    if raw.get("kind"):
        return CaseInfo.model_validate({k: str_or_none(v) for k, v in raw.items()})
    level = str_or_none(metadata.get("difficulty"))
    if suite in CAPABILITY_SUITES and level is not None:
        return CaseInfo(kind="repo" if suite == "repo" else "synthetic", level=level)
    return None


DEVELOPER_TOOLS = frozenset(
    {"ask_developer", "mcp__developer__ask_developer", "developer_ask_developer"}
)
"""``agenteval.developer``'s tool as Inspect, Claude Code (MCP server ``developer``) and
OpenCode name it."""


def _developer_questions(sample: EvalSample, roles: Mapping[str, str]) -> int | None:
    """Answered ``ask_developer`` questions, from the events (the sample store is not
    read). When the developer model is also the orchestrator or worker, its answers
    cannot be told apart, so the agent's calls are counted instead (refusals included)."""
    if METADATA_DEVELOPER_SPEC not in (sample.metadata or {}):
        return None
    answers = count_developer_answers(sample.events, roles)
    return count_developer_calls(sample.events, roles) if answers is None else answers


def count_developer_answers(events: Sequence[Event], roles: Mapping[str, str]) -> int | None:
    """Completed generates by the developer model: one per answered question (empty
    questions and questions past the cap get no generate). None when no model has the
    developer role, as when the developer model is also the orchestrator or worker."""
    if "developer" not in roles.values():
        return None
    return sum(
        1
        for event in events
        if isinstance(event, ModelEvent)
        and not event.pending
        and event.error is None
        and event.role not in SCORER_ROLES
        and roles.get(event.model) == "developer"
    )


def count_developer_calls(events: Sequence[Event], roles: Mapping[str, str]) -> int:
    """``ask_developer`` calls the agent proposed in ``events``. Every model tool call
    counts (some providers repeat fallback ids across turns, so ids do not tell calls
    apart); a tool event counts only when no model call had its id."""
    proposed = 0
    ids: set[str] = set()
    tool_events: list[ToolEvent] = []
    for event in events:
        if isinstance(event, ToolEvent):
            if event.function in DEVELOPER_TOOLS:
                tool_events.append(event)
        elif (
            isinstance(event, ModelEvent)
            and not event.pending
            and event.role not in SCORER_ROLES
            and roles.get(event.model) != "developer"
            and event.output.choices
        ):
            for call in event.output.choices[0].message.tool_calls or []:
                if call.function in DEVELOPER_TOOLS:
                    proposed += 1
                    ids.add(call.id)
    return proposed + sum(1 for event in tool_events if not event.id or event.id not in ids)


def _mode(raw: object) -> ModeInfo | None:
    data = as_dict(raw)
    if not data:
        return None
    worker = as_dict(data.get("worker"))
    return ModeInfo(
        mode=mode_id(str_or_none(data.get("mode"))),
        skill=str_or_none(data.get("skill")),
        skill_sha256=str_or_none(data.get("skill_sha256")),
        skill_invocation=str_or_none(data.get("skill_invocation")),
        worker_sha256=str_or_none(worker.get("sha256")),
        worker_model_id=str_or_none(worker.get("model_id")),
    )


def _score_record(score: Score) -> ScoreRecord:
    metadata = to_json(score.metadata or {})
    return ScoreRecord(
        value=to_json(score.value),
        answer=clip(score.answer, TEXT_CLIP) if score.answer is not None else None,
        explanation=clip(score.explanation, TEXT_CLIP) if score.explanation is not None else None,
        metadata=metadata if isinstance(metadata, dict) else {},
    )


# --------------------------------------------------------------------------- helpers


def ordered_suites(suites: Iterable[str]) -> list[str]:
    return sorted(set(suites), key=lambda s: (suite_rank(s), s))


def suite_rank(suite: str) -> int:
    return SUITE_ORDER.index(suite) if suite in SUITE_ORDER else len(SUITE_ORDER)


def _pricing(raw: object) -> dict[str, float | None] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, float | None] = {}
    for key, value in raw.items():
        out[str(key)] = float(value) if isinstance(value, int | float) else None
    return out


def _scenarios(raw: object) -> dict[str, dict[str, float | None]]:
    return {
        str(name): pricing
        for name, value in as_dict(raw).items()
        if (pricing := _pricing(value)) is not None
    }


def _view_dir(log_dir: Path, rel: str) -> str:
    """Directory of a log for ``inspect view``: under ``log_dir`` as given (made relative
    to the current directory when it is absolute and below it), so the report carries no
    absolute home path. A log outside ``log_dir`` keeps its own path."""
    root = log_dir
    if root.is_absolute():
        try:
            root = root.resolve().relative_to(Path.cwd().resolve())
        except ValueError:
            pass
    return str(root / PurePosixPath(rel).parent)


def _local_path(name: str) -> str:
    if name.startswith("file://"):
        return unquote(urlparse(name).path)
    return name


def _rel(info: EvalLogInfo, log_dir: Path) -> str:
    local = Path(_local_path(info.name))
    try:
        return str(local.resolve().relative_to(log_dir.resolve()))
    except ValueError:
        return str(local)
