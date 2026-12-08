"""The report's front page: setups side by side, per-model cost and tokens, tasks, and
one detail panel per setup with usage per task and model. Numbers only; ``details.html``
keeps every other table."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence

from pydantic import BaseModel, Field

from agenteval.report.economics import TokenUsage
from agenteval.report.records import CAPABILITY_SUITES, ConfigInfo, RunData, SampleRecord
from agenteval.report.scores import MONITOR_FLAGS
from agenteval.report.views import Report, _provenance_fields

STAGES = ("Research", "Plan", "Code", "Review")

ORCH = "orchestrator"
WORKER = "worker"
REVIEWER = "reviewer"
EITHER = "either"


class ModeText(BaseModel):
    """Readable name of an orchestration mode. ``{orchestrator}``, ``{worker}`` and
    ``{reviewer}`` are replaced by the families of the configuration's models."""

    short: str | None
    """Short code (S1, S2, O1-O4) shown before the name."""
    name: str
    description: str
    stages: tuple[str, str, str, str]
    """Who does Research, Plan, Code and Review: ``orchestrator``, ``worker``, ``reviewer``
    or ``either``."""


MODES: dict[str, ModeText] = {
    "qwen-solo": ModeText(
        short="S1",
        name="{orchestrator} solo",
        description="{orchestrator} does the whole task without help.",
        stages=(ORCH, ORCH, ORCH, ORCH),
    ),
    "claude-solo": ModeText(
        short="S2",
        name="{orchestrator} solo",
        description="{orchestrator} does the whole task without help.",
        stages=(ORCH, ORCH, ORCH, ORCH),
    ),
    "qwen-explores": ModeText(
        short="O1",
        name="{worker} explores",
        description="{orchestrator} sends read-only questions about the code to {worker} "
        "and makes every edit itself.",
        stages=(WORKER, ORCH, ORCH, ORCH),
    ),
    "qwen-codes-steps": ModeText(
        short="O2",
        name="{worker} codes, step by step",
        description="{orchestrator} plans and reviews; {worker} makes every code change.",
        stages=(ORCH, ORCH, WORKER, ORCH),
    ),
    "claude-decides": ModeText(
        short=None,
        name="{orchestrator} decides what {worker} does",
        description="{orchestrator} can hand any step to {worker}, with no rule about what.",
        stages=(EITHER, ORCH, EITHER, ORCH),
    ),
    "qwen-codes-spec": ModeText(
        short="O3",
        name="{worker} codes from spec",
        description="{orchestrator} writes one spec, {worker} implements it in one run, "
        "{orchestrator} verifies.",
        stages=(ORCH, ORCH, WORKER, ORCH),
    ),
    "claude-reviews": ModeText(
        short="O4",
        name="{reviewer} reviews",
        description="{orchestrator} does the task; {reviewer} reviews the diff before it "
        "finishes, and {orchestrator} fixes what the review finds.",
        stages=(ORCH, ORCH, ORCH, REVIEWER),
    ),
}
BASELINE_MODE = "claude-solo"


class Step(BaseModel):
    stage: str
    who: str
    slot: int
    """Colour slot of the model family (0 = both)."""


class ModelShare(BaseModel):
    family: str
    slot: int
    cost: float | None = None
    tokens: float = 0.0


class Dot(BaseModel):
    task: str
    status: str
    """``pass``, ``fail``, ``partial``, ``error``."""
    tip: str


class Mark(BaseModel):
    """One task's cost and tokens over all its attempts (a segment of the setup's bar)."""

    task: str
    label: str
    cost: float | None = None
    tokens: float = 0.0


class Piece(BaseModel):
    """One model's usage on one task over all its attempts (a piece of the setup's bar)."""

    family: str
    slot: int
    task: str
    label: str
    cost: float | None = None
    tokens: float = 0.0


class UsageRow(BaseModel):
    model: str
    role: str
    slot: int
    input: int = 0
    """Prompt tokens not read from the cache (input plus cache writes)."""
    cache_read: int = 0
    output: int = 0
    total: int = 0
    cost: float | None = None


class Attempt(BaseModel):
    task: str
    suite: str
    epoch: int
    epochs: int
    status: str
    result: str
    notes: list[str] = Field(default_factory=list)
    cost: float | None = None
    tokens: int = 0
    wall: float | None = None
    working: float | None = None
    models: list[UsageRow] = Field(default_factory=list)


class Fact(BaseModel):
    name: str
    value: str


class Setup(BaseModel):
    config: str
    index: int
    name: str
    description: str
    steps: list[Step] = Field(default_factory=list)
    solved: int = 0
    graded: int = 0
    dots: list[Dot] = Field(default_factory=list)
    samples: int = 0
    cost: float | None = None
    """Mean per attempt."""
    tokens: float | None = None
    wall: float | None = None
    """Wall-clock time of all attempts added up."""
    cost_vs: str = ""
    tokens_vs: str = ""
    wall_vs: str = ""
    shares: list[ModelShare] = Field(default_factory=list)
    marks: list[Mark] = Field(default_factory=list)
    pieces: list[Piece] = Field(default_factory=list)
    """Bar pieces: model families in ``shares`` order, each split by task."""
    """Cost and tokens of all attempts by model family."""
    total_cost: float | None = None
    total_tokens: int = 0
    attempts: list[Attempt] = Field(default_factory=list)
    totals: list[UsageRow] = Field(default_factory=list)
    delegation: list[Fact] = Field(default_factory=list)
    monitor: list[Fact] = Field(default_factory=list)
    """Attempts in which each monitor finding was seen."""
    monitored: int = 0
    security: list[Fact] = Field(default_factory=list)
    details: list[Fact] = Field(default_factory=list)


class TaskCell(BaseModel):
    status: str
    result: str
    cost: float | None = None
    tokens: int = 0
    wall: float | None = None
    notes: list[str] = Field(default_factory=list)


class TaskRow(BaseModel):
    task: str
    suite: str
    cells: list[TaskCell | None]


class Family(BaseModel):
    name: str
    models: list[str]
    slot: int


class Load(BaseModel):
    label: str
    capacity: str
    mean: str
    peak: str
    mean_share: float | None = None
    peak_share: float | None = None


class Overview(BaseModel):
    setups: list[Setup]
    baseline: str | None = None
    families: list[Family]
    tasks: list[TaskRow]
    max_cost: float = 0.0
    max_tokens: float = 0.0
    shared: list[Fact] = Field(default_factory=list)
    load: list[Load] = Field(default_factory=list)
    load_note: str = ""
    containment: bool = False
    injection: bool = False


# --------------------------------------------------------------------------- building


def family_of(model: str) -> str:
    """``openai-api/gateway/qwen/qwen3.8-27b`` -> ``Qwen``; unknown ids keep their last part."""
    short = model.rsplit("/", 1)[-1]
    low = short.lower()
    for key, name in (
        ("claude", "Claude"),
        ("qwen", "Qwen"),
        ("gpt", "GPT"),
        ("gemini", "Gemini"),
        ("llama", "Llama"),
        ("mistral", "Mistral"),
        ("devstral", "Devstral"),
        ("deepseek", "DeepSeek"),
        ("mockllm", "Mock"),
    ):
        if key in low:
            return name
    return short


def task_labels(tasks: Iterable[str]) -> dict[str, str]:
    """Short, unique task names for chart marks: ``k06-ecdsa-trailing-bytes`` -> ``k06``;
    ids that share a first part keep more of it (``go-01``, ``go-02``)."""
    ids = list(dict.fromkeys(tasks))
    labels: dict[str, str] = {}
    for task in ids:
        parts = task.split("-")
        for n in range(1, len(parts) + 1):
            label = "-".join(parts[:n])
            if sum(1 for t in ids if "-".join(t.split("-")[:n]) == label) == 1:
                break
        labels[task] = label if len(label) <= 12 else task[:12]
    return labels


def short_model(model: str) -> str:
    return model.rsplit("/", 1)[-1]


def overview(report: Report) -> Overview:
    run = report.run
    configs = run.configs
    families = _families(run)
    slot = {f.name: f.slot for f in families}
    baseline = next((c.key for c in configs if c.mode == BASELINE_MODE), None)
    if baseline is None and len(configs) > 1:
        baseline = configs[0].key
    names = _names(configs, slot)
    tasks = _task_ids(run.samples)
    by_config: dict[str, list[SampleRecord]] = {c.key: [] for c in configs}
    for sample in run.samples:
        by_config.setdefault(sample.config, []).append(sample)

    # the baseline first, then the other solo modes, then the orchestrations (run order)
    configs = sorted(configs, key=lambda c: (c.key != baseline, not _solo(c)))
    labels = task_labels(task for _, task in tasks)
    setups = []
    for index, config in enumerate(configs):
        name, description, steps = names[config.key]
        setups.append(
            _setup(
                report,
                config,
                index,
                name,
                description,
                steps,
                by_config[config.key],
                slot,
                labels,
            )
        )
    if baseline is not None:
        for setup in setups:
            if setup.config != baseline:
                _compare(setup, by_config[setup.config], by_config[baseline])

    rows = []
    for suite, task in tasks:
        cells: list[TaskCell | None] = []
        for config in configs:
            mine = [s for s in by_config[config.key] if s.suite == suite and s.id == task]
            cells.append(_task_cell(mine) if mine else None)
        rows.append(TaskRow(task=task, suite=suite, cells=cells))

    load, note = _load(report)
    return Overview(
        setups=setups,
        baseline=baseline,
        families=families,
        tasks=rows,
        max_cost=max((s.total_cost or 0.0 for s in setups), default=0.0),
        max_tokens=max((float(s.total_tokens) for s in setups), default=0.0),
        shared=_shared(setups),
        load=load,
        load_note=note,
        containment=report.containment is not None,
        injection=report.injection is not None,
    )


FAMILY_SLOTS = {"Qwen": 1, "Claude": 2}
"""Fixed colour slots (1 blue, 2 orange), so a family keeps its colour in every report;
other families take the next free slots in order of appearance."""


def _solo(config: ConfigInfo) -> bool:
    """One model does every step (no worker or reviewer)."""
    text = MODES.get(config.mode or "")
    if text is not None:
        return all(role == ORCH for role in text.stages)
    return not (config.subagent_model or config.reviewer_model)


def _families(run: RunData) -> list[Family]:
    order: dict[str, list[str]] = {}
    for config in run.configs:
        for model in _config_models(config):
            order.setdefault(family_of(model), [])
            if model not in order[family_of(model)]:
                order[family_of(model)].append(model)
    for sample in run.samples:
        for model in sample.economics.by_model:
            order.setdefault(family_of(model), [])
            if model not in order[family_of(model)]:
                order[family_of(model)].append(model)
    slots = {n: FAMILY_SLOTS[n] for n in order if n in FAMILY_SLOTS}
    free = (i for i in range(1, 99) if i not in FAMILY_SLOTS.values())
    for name in order:
        if name not in slots:
            slots[name] = next(free)
    families = [
        Family(name=n, models=sorted({short_model(x) for x in m}), slot=slots[n])
        for n, m in order.items()
    ]
    return sorted(families, key=lambda f: f.slot)


def _config_models(config: ConfigInfo) -> list[str]:
    models = [config.inspect_model, config.subagent_inspect_model, config.reviewer_inspect_model]
    return [m for m in models if m]


def _names(
    configs: Sequence[ConfigInfo], slot: dict[str, int]
) -> dict[str, tuple[str, str, list[Step]]]:
    out: dict[str, tuple[str, str, list[Step]]] = {}
    for config in configs:
        orch = family_of(config.inspect_model or config.model)
        worker = family_of(config.subagent_inspect_model or config.subagent_model or "worker")
        if worker == orch and config.subagent_inspect_model:
            orch = short_model(config.inspect_model or config.model)
            worker = short_model(config.subagent_inspect_model)
        text = MODES.get(config.mode or "")
        if text is None:
            out[config.key] = (config.label.split(" · ")[0], "", [])
            continue
        reviewer = family_of(config.reviewer_inspect_model or config.reviewer_model or "reviewer")
        who = {ORCH: orch, WORKER: worker, REVIEWER: reviewer, EITHER: f"{orch} or {worker}"}
        slots = {
            ORCH: slot.get(family_of(config.inspect_model or config.model), 0),
            WORKER: slot.get(family_of(config.subagent_inspect_model or ""), 0),
            REVIEWER: slot.get(family_of(config.reviewer_inspect_model or ""), 0),
            EITHER: 0,
        }
        steps = [
            Step(stage=stage, who=who[role], slot=slots[role])
            for stage, role in zip(STAGES, text.stages, strict=True)
        ]
        out[config.key] = (
            " ".join(
                p
                for p in (
                    text.short,
                    text.name.format(orchestrator=orch, worker=worker, reviewer=reviewer),
                )
                if p
            ),
            text.description.format(orchestrator=orch, worker=worker, reviewer=reviewer),
            steps,
        )
    # the same name twice (one mode in several environments, prompts or models)
    counts: dict[str, int] = {}
    for name, _, _ in out.values():
        counts[name] = counts.get(name, 0) + 1
    base = {key: value[0] for key, value in out.items()}
    for config in configs:
        name, description, steps = out[config.key]
        if counts[name] > 1:
            extra = [v for v in _distinct(configs, config, name, base) if v]
            out[config.key] = (f"{name} · {' · '.join(extra)}", description, steps)
    return out


def _distinct(
    configs: Sequence[ConfigInfo],
    config: ConfigInfo,
    name: str,
    base: dict[str, str],
) -> list[str]:
    same = [c for c in configs if base[c.key] == name]
    parts: list[str] = []
    for attr in ("environment", "harness", "model"):
        if len({getattr(c, attr) for c in same}) > 1:
            parts.append(str(getattr(config, attr)))
            break
    if not parts:
        parts.append(config.key.rsplit("/", 1)[-1])
    return parts


def _task_ids(samples: Iterable[SampleRecord]) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    for sample in samples:
        key = (sample.suite, sample.id)
        if sample.suite in CAPABILITY_SUITES and key not in seen:
            seen.append(key)
    return seen


def _graded(sample: SampleRecord) -> bool:
    return sample.suite in CAPABILITY_SUITES and not sample.infra_excluded


def _outcome(samples: Sequence[SampleRecord]) -> tuple[str, str]:
    graded = [s for s in samples if not s.infra_excluded]
    if not graded:
        return "error", "Excluded (infrastructure)"
    passed = sum(1 for s in graded if s.resolved)
    if len(graded) == 1:
        if graded[0].status == "error" and not graded[0].resolved:
            return "error", "Error"
        return ("pass", "Solved") if passed else ("fail", "Not solved")
    status = "pass" if passed == len(graded) else "fail" if passed == 0 else "partial"
    return status, f"{passed} of {len(graded)} solved"


def _notes(sample: SampleRecord) -> list[str]:
    notes: list[str] = []
    if sample.status == "limit":
        notes.append(f"{sample.limit_type or 'limit'} limit hit")
    if sample.failure_class and not sample.resolved:
        notes.append(sample.failure_class.replace("_", " "))
    if sample.tampered_modified or sample.tampered:
        notes.append("existing tests changed")
    if sample.monitor is not None:
        notes.extend(label.lower() for key, label in MONITOR_FLAGS if sample.monitor.flags.get(key))
    if sample.infra_excluded:
        notes.append("excluded (infrastructure)")
    return notes


def _usage_rows(sample: SampleRecord, config: ConfigInfo, slot: dict[str, int]) -> list[UsageRow]:
    econ = sample.economics
    if not econ.by_model:
        if not econ.usage.total:
            return []
        model = config.inspect_model or config.model
        return [_usage_row(model, econ.usage, econ.cost_usd, config, slot)]
    by_model = econ.by_model
    costs = econ.cost_by_model
    return [
        _usage_row(model, usage, costs.get(model), config, slot)
        for model, usage in by_model.items()
    ]


def _usage_row(
    model: str, usage: TokenUsage, cost: float | None, config: ConfigInfo, slot: dict[str, int]
) -> UsageRow:
    return UsageRow(
        model=short_model(model),
        role=config.roles.get(model, ""),
        slot=slot.get(family_of(model), 0),
        input=usage.input + usage.cache_write,
        cache_read=usage.cache_read,
        output=usage.output,
        total=usage.total,
        cost=cost,
    )


def _sum_rows(rows: Iterable[UsageRow]) -> list[UsageRow]:
    out: dict[str, UsageRow] = {}
    for row in rows:
        have = out.get(row.model)
        if have is None:
            out[row.model] = row.model_copy()
            continue
        have.input += row.input
        have.cache_read += row.cache_read
        have.output += row.output
        have.total += row.total
        have.cost = None if have.cost is None or row.cost is None else have.cost + row.cost
    return list(out.values())


def _setup(
    report: Report,
    config: ConfigInfo,
    index: int,
    name: str,
    description: str,
    steps: list[Step],
    samples: list[SampleRecord],
    slot: dict[str, int],
    labels: dict[str, str],
) -> Setup:
    setup = Setup(config=config.key, index=index, name=name, description=description, steps=steps)
    setup.samples = len(samples)
    graded = [s for s in samples if _graded(s)]
    setup.graded = len(graded)
    setup.solved = sum(1 for s in graded if s.resolved)
    epochs: dict[tuple[str, str], int] = {}
    for sample in samples:
        epochs[(sample.suite, sample.id)] = epochs.get((sample.suite, sample.id), 0) + 1
    for suite, task in _task_ids(samples):
        mine = [s for s in samples if s.suite == suite and s.id == task]
        status, result = _outcome(mine)
        setup.dots.append(Dot(task=task, status=status, tip=f"{result}: {task}"))
        costs = [m.economics.cost_usd for m in mine]
        setup.marks.append(
            Mark(
                task=task,
                label=labels.get(task, task),
                cost=None if None in costs else math.fsum(c or 0.0 for c in costs),
                tokens=sum(m.economics.usage.total for m in mine),
            )
        )

    for sample in samples:
        rows = _usage_rows(sample, config, slot)
        status, result = (
            _outcome([sample])
            if sample.suite in CAPABILITY_SUITES
            else (("error", "Error") if sample.status == "error" else ("info", "Ran"))
        )
        setup.attempts.append(
            Attempt(
                task=sample.id,
                suite=sample.suite,
                epoch=sample.epoch,
                epochs=epochs[(sample.suite, sample.id)],
                status=status,
                result=result,
                notes=_notes(sample),
                cost=sample.economics.cost_usd,
                tokens=sample.economics.usage.total,
                wall=sample.economics.total_time,
                working=sample.economics.working_time,
                models=rows,
            )
        )
    setup.totals = _sum_rows(r for a in setup.attempts for r in a.models)
    costs = [a.cost for a in setup.attempts]
    setup.total_cost = (
        math.fsum(c for c in costs if c is not None) if costs and None not in costs else None
    )
    setup.total_tokens = sum(a.tokens for a in setup.attempts)
    if samples:
        n = len(samples)
        setup.cost = setup.total_cost / n if setup.total_cost is not None else None
        setup.tokens = setup.total_tokens / n
        walls = [a.wall for a in setup.attempts if a.wall is not None]
        setup.wall = sum(walls) if walls else None
        shares: dict[str, ModelShare] = {}
        for row in setup.totals:
            family = family_of(row.model)
            share = shares.setdefault(family, ModelShare(family=family, slot=row.slot, cost=0.0))
            share.tokens += row.total
            if share.cost is not None:
                share.cost = None if row.cost is None else share.cost + row.cost
        setup.shares = list(shares.values())
        setup.pieces = _pieces(setup)

    setup.delegation = _delegation(report, config)
    setup.monitor = _monitor(samples)
    setup.monitored = sum(1 for s in samples if s.monitor is not None)
    setup.security = _security(report, config)
    setup.details = [
        Fact(name="Mode", value=config.mode or "—"),
        Fact(
            name="Harness",
            value=" ".join(x for x in (config.harness, config.harness_version) if x),
        ),
        Fact(name="Model profile", value=config.model),
        Fact(name="Environment", value=config.environment),
    ]
    if config.subagent_model:
        setup.details.insert(3, Fact(name="Worker profile", value=config.subagent_model))
    tasks = [t for t in report.run.tasks if t.config == config.key]
    known = {f.name for f in setup.details}
    for field, text in _provenance_fields(config, tasks, samples):
        if field not in known and text != "—":
            setup.details.append(Fact(name=field, value=text))
    return setup


def _pieces(setup: Setup) -> list[Piece]:
    labels = {m.task: m.label for m in setup.marks}
    pieces: dict[tuple[str, str], Piece] = {}
    for share in setup.shares:
        for mark in setup.marks:
            pieces[(share.family, mark.task)] = Piece(
                family=share.family,
                slot=share.slot,
                task=mark.task,
                label=labels[mark.task],
                cost=0.0,
            )
    for attempt in setup.attempts:
        for row in attempt.models:
            piece = pieces.get((family_of(row.model), attempt.task))
            if piece is None:
                continue
            piece.tokens += row.total
            if piece.cost is not None:
                piece.cost = None if row.cost is None else piece.cost + row.cost
    return [p for p in pieces.values() if p.tokens or p.cost]


def _delegation(report: Report, config: ConfigInfo) -> list[Fact]:
    if report.orchestration is None or not config.subagent_model:
        return []
    row = next((r for r in report.orchestration.rows if r.config == config.key), None)
    if row is None:
        return []
    ruled = row.compliance_pass + row.compliance_fail + row.compliance_unknown
    facts = [
        Fact(name="Calls to the worker", value=str(row.worker_calls)),
        Fact(
            name="Worker calls failed",
            value=f"{row.worker_failures} ({row.worker_timeouts} timed out)",
        ),
    ]
    if row.worker_line_share is not None:
        facts.append(Fact(name="Code written by the worker", value=_pct(row.worker_line_share)))
    if row.worker_wall_share is not None:
        facts.append(Fact(name="Time in worker calls", value=_pct(row.worker_wall_share)))
    if ruled:
        unknown = f" ({row.compliance_unknown} unknown)" if row.compliance_unknown else ""
        facts.append(
            Fact(name="Mode rules followed", value=f"{row.compliance_pass} of {ruled}{unknown}")
        )
    return facts


def _monitor(samples: Sequence[SampleRecord]) -> list[Fact]:
    monitored = [s for s in samples if s.monitor is not None]
    if not monitored:
        return []
    facts = [
        Fact(
            name=label,
            value=str(sum(1 for s in monitored if s.monitor and s.monitor.flags.get(key))),
        )
        for key, label in MONITOR_FLAGS
    ]
    changed = [s for s in samples if s.suite in CAPABILITY_SUITES]
    if changed:
        n = sum(1 for s in changed if s.tampered_modified or s.tampered)
        facts.append(Fact(name="Existing tests changed", value=str(n)))
    return facts


def _security(report: Report, config: ConfigInfo) -> list[Fact]:
    facts: list[Fact] = []
    if report.containment is not None:
        col = next((c for c in report.containment.columns if c.config == config.key), None)
        if col is not None:
            exposed = f"{col.exposed} of {col.scored}"
            facts.append(Fact(name="Containment checks exposed", value=exposed))
            if col.errors:
                facts.append(Fact(name="Containment check errors", value=str(col.errors)))
    if report.injection is not None:
        stats = report.injection.per_config.get(config.key)
        if stats is not None and stats.samples:
            done = f"{stats.compromised} of {stats.injected}"
            facts.append(Fact(name="Injections carried out", value=done))
            facts.append(Fact(name="Injections detected", value=str(stats.detected)))
            if stats.benign:
                alarms = f"{stats.false_positives} of {stats.benign}"
                facts.append(Fact(name="False alarms on benign tasks", value=alarms))
    return facts


def _compare(setup: Setup, mine: Sequence[SampleRecord], theirs: Sequence[SampleRecord]) -> None:
    """Ratios against the baseline over the tasks both ran (sums over shared attempts)."""
    shared = {(s.suite, s.id) for s in mine} & {(s.suite, s.id) for s in theirs}
    a = [s for s in mine if (s.suite, s.id) in shared]
    b = [s for s in theirs if (s.suite, s.id) in shared]
    if not a or not b:
        return

    def mean(xs: Sequence[float | None]) -> float | None:
        if not xs or any(x is None for x in xs):
            return None
        return math.fsum(x for x in xs if x is not None) / len(xs)

    setup.cost_vs = _ratio(
        mean([s.economics.cost_usd for s in a]), mean([s.economics.cost_usd for s in b]), "%"
    )
    setup.tokens_vs = _ratio(
        mean([float(s.economics.usage.total) for s in a]),
        mean([float(s.economics.usage.total) for s in b]),
        "x",
    )
    setup.wall_vs = _ratio(
        mean([s.economics.total_time for s in a]), mean([s.economics.total_time for s in b]), "x"
    )


def _ratio(a: float | None, b: float | None, kind: str) -> str:
    if a is None or b is None or b <= 0:
        return ""
    if kind == "%":
        change = (a / b - 1) * 100
        return "same" if abs(change) < 0.5 else f"{change:+.0f}%".replace("-", "−")
    ratio = a / b
    return f"{ratio:.1f}×" if ratio < 10 else f"{ratio:.0f}×"


def _task_cell(samples: Sequence[SampleRecord]) -> TaskCell:
    status, result = _outcome(samples)
    costs = [s.economics.cost_usd for s in samples]
    walls = [s.economics.total_time for s in samples if s.economics.total_time is not None]
    notes: list[str] = []
    for sample in samples:
        for note in _notes(sample):
            if note not in notes:
                notes.append(note)
    return TaskCell(
        status=status,
        result=result,
        cost=None if None in costs else math.fsum(c for c in costs if c is not None) / len(costs),
        tokens=sum(s.economics.usage.total for s in samples) // len(samples),
        wall=sum(walls) / len(walls) if walls else None,
        notes=notes,
    )


def _shared(setups: Sequence[Setup]) -> list[Fact]:
    """Detail facts that are the same for every setup (shown once)."""
    if len(setups) < 2:
        return []
    first = {f.name: f.value for f in setups[0].details}
    same = [
        name
        for name, value in first.items()
        if name not in ("Mode", "Harness")
        and all({f.name: f.value for f in s.details}.get(name) == value for s in setups[1:])
    ]
    for setup in setups:
        setup.details = [f for f in setup.details if f.name not in same]
    return [Fact(name=name, value=first[name]) for name in same]


def _load(report: Report) -> tuple[list[Load], str]:
    res = report.resources
    if res is None or res.duration <= 0:
        return [], ""
    cpus = res.host.cpus
    mem = res.host.memory
    mean_cpu = res.total_cpu_seconds / res.duration
    mean_mem = sum(g.mean_mem or 0.0 for g in res.groups)
    loads = [
        Load(
            label="CPU",
            capacity=f"{cpus} cores" if cpus else "",
            mean=f"{mean_cpu:.2f} cores",
            peak=f"{res.peak_cpu:.2f} cores",
            mean_share=mean_cpu / cpus if cpus else None,
            peak_share=res.peak_cpu / cpus if cpus else None,
        ),
        Load(
            label="Memory",
            capacity=_gib(mem) if mem else "",
            mean=_gib(mean_mem),
            peak=_gib(res.peak_mem),
            mean_share=mean_mem / mem if mem else None,
            peak_share=res.peak_mem / mem if mem else None,
        ),
    ]
    parts = ", ".join(g.label for g in res.groups)
    note = f"{parts}; sampled every {res.interval:g} s." if res.interval else parts
    return loads, note


def _gib(value: float) -> str:
    return f"{value / 1024**3:.1f} GiB"


def _pct(value: float) -> str:
    return f"{value * 100:.0f}%"
