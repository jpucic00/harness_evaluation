"""Orchestration metrics and delegation compliance of a sample (pure, from its events).

The orchestrator's tool calls are read from the ``output`` of its model events (Claude Code
runs its tools inside the sandbox, so Inspect logs no ``ToolEvent`` for them); the worker's
calls arrive as model events of the worker model. Which model is which comes from the
configuration's ``roles``: every model not mapped to ``worker`` counts as the orchestrator.

The worker log (``worker_log`` score metadata) is written by agent-side code, so it is a
quality signal only: calls are counted from the transcript (commands that run
``opencode-worker``), capped by the logged invocations when the log is intact, and the log is
checked against the transcript (``log_mismatch``; the call-count rules give ``unknown`` then).

Line attribution is an estimate (the run logs only tree hashes, not the trees). The
orchestrator's and the worker's changed lines are counted from their own edit and write tool
calls on workspace files (paths under ``/tmp`` and ``/dev`` are scratch and skipped): a line
diff of ``old_string`` and ``new_string``; a write is diffed against the file's last content
seen in the transcript, else counts every line. They are divided by the lines of the graded
patch (``tests_pass`` ``patch_stats``), or, without a patch, by the sum of both. Writes through
Bash cannot be counted: when the orchestrator's Bash commands look like writes, its line share
is a lower bound and a compliance rule that needs it gives ``unknown`` unless the bound
already breaks it.
"""

from __future__ import annotations

import difflib
import re
import statistics
from collections.abc import Callable, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Literal

from inspect_ai.event import Event, ModelEvent
from inspect_ai.tool import ToolCall
from pydantic import BaseModel, Field

from agenteval.report.economics import SCORER_ROLES, is_reconciliation

WORKER_COMMAND = "opencode-worker"
REVIEW_TOOLS = frozenset({"request_review", "reviewer_request_review"})
"""The claude-reviews mode's review tool as the agent calls it (Inspect name, OpenCode's
MCP name)."""
EDIT_TOOLS = frozenset({"edit", "multiedit", "write", "notebookedit"})
SUBAGENT_TOOLS = frozenset({"task", "agent"})
SIGNAL_EXITS = frozenset({129, 130, 143})
"""Worker exit codes after HUP, INT or TERM: its ``leftover`` was work still running."""
LINE_SHARE_LIMIT = 0.10
O3_MAX_CALLS = 2

Compliance = Literal["pass", "fail", "unknown"]

SCRATCH_PREFIXES = ("/tmp/", "/var/tmp/", "/private/tmp/", "/dev/")
"""Paths outside the workspace that edits, redirects and file commands may write freely."""

# Bash commands are read after removing heredoc bodies and quoted strings (code and messages
# often contain "->" or ">"), split into simple commands on ; & | ( ) { } ` and newlines.
_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n.*?(?:^[ \t]*\2[ \t]*$|\Z)", re.S | re.M)
_QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
_SEPARATORS = re.compile(r"[;&|(){}`\n]")
# an output redirect (optionally of fd 1 or &) to a file that is not scratch
_REDIRECT = re.compile(r"(?<![<>=-])(?:\d|&)?>>?[ \t]*(?![&>]|/dev/|/tmp/|/var/tmp/)[^\s;&|<>()]")
# a write call in an interpreter script (heredoc or -c/-e)
_INTERPRETER = re.compile(r"\b(?:python3?|node|ruby|perl)\b")
_SCRIPT_WRITE = re.compile(
    r"\bopen\([^)]*,\s*['\"][wax]|\.write_(?:text|bytes)\(|\bwriteFileSync\(|\bwriteFile\("
    r"|\bos\.(?:remove|unlink|rename|replace)\(|\bshutil\.(?:copy\w*|move|rmtree)\("
)
_PREFIX_WORDS = frozenset(
    {
        "sudo",
        "exec",
        "nohup",
        "time",
        "nice",
        "env",
        "xargs",
        "timeout",
        "!",
        "if",
        "elif",
        "then",
        "else",
        "do",
        "while",
        "until",
    }
)
_FILE_COMMANDS = frozenset(
    {"cp", "mv", "rm", "install", "ln", "touch", "truncate", "dd", "tee", "patch", "unlink"}
)
_GIT_WRITES = frozenset(
    {
        "apply",
        "am",
        "checkout",
        "restore",
        "reset",
        "stash",
        "mv",
        "rm",
        "switch",
        "merge",
        "rebase",
        "cherry-pick",
        "revert",
        "pull",
    }
)
_HELP = frozenset({"--help", "-h", "--version"})
_IN_PLACE = re.compile(r"-[nrEsuzpwla0]*i|--in-place")
"""An in-place option of sed or perl (``-i``, ``-i.bak``, ``-ni``, ``-pi``, ``--in-place``)."""


class OrchestrationMetrics(BaseModel):
    """Plan section 2.3 metrics of one sample (``None`` = not measurable)."""

    worker_calls: int = 0
    """``opencode-worker`` invocations in the orchestrator's Bash commands, capped by the
    logged invocations (starts plus refused) when the worker log is ``ok``."""
    builtin_subagent_calls: dict[str, int] = Field(default_factory=dict)
    """Claude Code built-in subagent calls (``Task``/``Agent``) by ``subagent_type``."""
    orchestrator_direct_edits: int = 0
    """Orchestrator edit/write tool calls plus Bash commands that look like writes."""
    orchestrator_bash_writes: int = 0
    orchestrator_lines: int = 0
    worker_lines: int = 0
    """Changed lines in the worker's own edit/write tool calls."""
    patch_lines: int | None = None
    orchestrator_line_share: float | None = None
    worker_line_share: float | None = None
    orchestrator_input_tokens: int = 0
    orchestrator_peak_context: int = 0
    rounds: int = 0
    """Corrective worker calls: calls after the first."""
    worker_log_status: str | None = None
    """``worker_log`` status; ``None`` when the cell has no worker log."""
    worker_log_calls: int | None = None
    worker_refused: int = 0
    worker_failures: int = 0
    worker_timeouts: int = 0
    worker_orphans: int = 0
    """``leftover`` processes of calls that ended normally (not by a limit or a signal)."""
    worker_tree_changes: int | None = None
    """Worker calls whose before and after trees differ (``None``: no trees logged)."""
    readonly_violations: int | None = None
    """``--read-only`` calls that changed the tree (``None``: no trees logged)."""
    worker_wall_s: float | None = None
    worker_wall_share: float | None = None
    log_mismatch: bool = False
    """The log disagrees with the transcript (missing, unreadable or replaced although the
    worker ran, more logged calls than worker invocations, or calls on one side only)."""
    reviews: int = 0
    """Mode claude-reviews: reviews that ran (model calls of the reviewer)."""
    review_requests: int = 0
    """Mode claude-reviews: ``request_review`` calls the agent made (the rest of the reviews
    were run by the hook when it finished unreviewed; a request can also be answered without a
    review: nothing new, or the limit)."""
    compliance: Compliance | None = None
    """``None``: the mode has no compliance rule (qwen-solo, claude-solo, no mode)."""
    failed_rules: list[str] = Field(default_factory=list)
    unknown_rules: list[str] = Field(default_factory=list)


def orchestration_metrics(
    events: Sequence[Event],
    roles: Mapping[str, str],
    worker_log: Mapping[str, object] | None,
    *,
    patch_lines: int | None = None,
    total_time: float | None = None,
    scorer_roles: frozenset[str] = SCORER_ROLES,
) -> OrchestrationMetrics:
    """Metrics from the sample's model events, the model ``roles`` and the ``worker_log``
    score metadata (``None`` when the cell has none)."""
    m = OrchestrationMetrics(patch_lines=patch_lines)
    subagents: dict[str, int] = {}
    files: dict[str, str] = {}
    for event in events:
        if not isinstance(event, ModelEvent) or event.pending or event.role in scorer_roles:
            continue
        role = roles.get(event.model)
        if role == "developer" or event.role == "developer":  # the simulated developer
            continue
        if role == "reviewer":  # mode claude-reviews: one model call per review
            if not is_reconciliation(event):
                m.reviews += 1
            continue
        worker = roles.get(event.model) == "worker"
        usage = event.output.usage
        if not worker and usage is not None:
            context = (
                usage.input_tokens
                + (usage.input_tokens_cache_read or 0)
                + (usage.input_tokens_cache_write or 0)
            )
            m.orchestrator_input_tokens += context
            if not is_reconciliation(event):  # a remainder over many calls, not one context
                m.orchestrator_peak_context = max(m.orchestrator_peak_context, context)
        calls = event.output.choices[0].message.tool_calls if event.output.choices else None
        for call in calls or []:
            name = call.function.lower()
            if name in EDIT_TOOLS:
                if _is_scratch(_edit_path(call)):
                    continue
                lines = edit_lines(call, files)
                if worker:
                    m.worker_lines += lines
                else:
                    m.orchestrator_direct_edits += 1
                    m.orchestrator_lines += lines
            elif worker:
                continue
            elif name in SUBAGENT_TOOLS:
                kind = str(call.arguments.get("subagent_type") or "general-purpose")
                subagents[kind] = subagents.get(kind, 0) + 1
            elif name in REVIEW_TOOLS:
                m.review_requests += 1
            elif name == "bash":
                invocations, writes = bash_effects(str(call.arguments.get("command") or ""))
                m.worker_calls += invocations
                if writes:
                    m.orchestrator_bash_writes += 1
                    m.orchestrator_direct_edits += 1
    m.builtin_subagent_calls = dict(sorted(subagents.items()))
    denominator = patch_lines if patch_lines else (m.orchestrator_lines + m.worker_lines) or None
    if denominator:
        m.orchestrator_line_share = min(1.0, m.orchestrator_lines / denominator)
        m.worker_line_share = min(1.0, m.worker_lines / denominator)
    if worker_log is not None:
        _read_worker_log(m, worker_log, total_time)
    m.rounds = max(0, m.worker_calls - 1)
    return m


def edit_lines(call: ToolCall, files: dict[str, str] | None = None) -> int:
    """Changed lines (added plus deleted) in an edit or write tool call; Claude Code and
    OpenCode argument names. ``files`` (path -> last content seen) lets a write that
    replaces a file count only its diff; it is updated with the call's result."""
    args = call.arguments
    path = _edit_path(call)
    known = files.get(path) if files is not None and path else None
    edits = args.get("edits")
    pairs: list[tuple[str, str]] = []
    if isinstance(edits, list):
        pairs = [(_old(e), _new(e)) for e in edits]
    else:
        for key in ("content", "new_source"):
            content = args.get(key)
            if isinstance(content, str):
                if files is not None and path:
                    files[path] = content
                if known is None:
                    return len(content.splitlines())
                return _diff_lines(known, content)
        pairs = [(_old(args), _new(args))]
    if known is not None and files is not None and path:
        for old, new in pairs:
            if not old or old not in known:
                files.pop(path)
                break
            known = known.replace(old, new, 1)
        else:
            files[path] = known
    return sum(_diff_lines(old, new) for old, new in pairs)


def _old(data: object) -> str:
    return _text(data, "old_string") or _text(data, "oldString")


def _new(data: object) -> str:
    return _text(data, "new_string") or _text(data, "newString")


def _edit_path(call: ToolCall) -> str:
    for key in ("file_path", "filePath", "notebook_path", "path"):
        value = _text(call.arguments, key)
        if value:
            return value
    return ""


def _is_scratch(path: str) -> bool:
    return path.startswith(SCRATCH_PREFIXES)


def _text(data: object, key: str) -> str:
    value = data.get(key) if isinstance(data, Mapping) else None
    return value if isinstance(value, str) else ""


def bash_effects(command: str) -> tuple[int, bool]:
    """``(opencode-worker invocations, looks like a workspace write)`` of a Bash command.
    An invocation is ``opencode-worker`` in command position (not ``--help``); mentions
    such as ``which opencode-worker`` are not. Writes are output redirects, file commands
    (``cp``, ``mv``, ``rm``, ``tee``, ...) and ``git`` commands that change the tree,
    in-place ``sed``/``perl`` and interpreter scripts with write calls, unless every
    target is scratch (``/tmp``, ``/dev``)."""
    writes = bool(_INTERPRETER.search(command) and _SCRIPT_WRITE.search(command))
    text = _QUOTED.sub("_", _HEREDOC.sub(r"<<_\3", command))
    writes = writes or bool(_REDIRECT.search(text))
    invocations = 0
    for segment in _SEPARATORS.split(text):
        argv = _argv(segment.split())
        if not argv:
            continue
        name = PurePosixPath(argv[0]).name
        args = argv[1:]
        if name == WORKER_COMMAND:
            invocations += not _HELP.intersection(args)
        elif name in _FILE_COMMANDS:
            targets = [a.split("=", 1)[-1] for a in args if a[0] not in "-<>" and ">" not in a]
            if name in ("cp", "install", "ln"):
                targets = targets[-1:]  # the destination
            writes = (
                writes
                or (name == "patch" and not targets)
                or not all(_is_scratch(t) for t in targets)
            )
        elif name in ("sed", "perl"):
            writes = writes or any(_IN_PLACE.match(a) for a in args)
        elif name == "git":
            writes = writes or _git_writes(args)
        elif name in ("gofmt", "goimports"):
            writes = writes or "-w" in args
    return invocations, writes


def _argv(tokens: list[str]) -> list[str]:
    """The simple command's words without leading prefix words (``sudo``, ``timeout 60``,
    ``env X=1``, shell keywords) and variable assignments."""
    i = 0
    while i < len(tokens):
        word = tokens[i]
        if word not in _PREFIX_WORDS and not re.match(r"^\w+=", word):
            break
        i += 1
        while i < len(tokens) and tokens[i].startswith("-"):
            i += 1
        if word == "timeout" and i < len(tokens):
            i += 1
    return tokens[i:]


def _git_writes(args: list[str]) -> bool:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c") else 1
    rest = args[i + 1 :]
    if i >= len(args) or args[i] not in _GIT_WRITES:
        return False
    return not (args[i] == "stash" and rest and rest[0] in ("list", "show"))


def _diff_lines(old: str, new: str) -> int:
    a, b = old.splitlines(), new.splitlines()
    changed = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            changed += (i2 - i1) + (j2 - j1)
    return changed


def _read_worker_log(
    m: OrchestrationMetrics, worker_log: Mapping[str, object], total_time: float | None
) -> None:
    status = worker_log.get("status")
    m.worker_log_status = str(status) if status is not None else None
    raw = worker_log.get("records")
    records = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
    starts = {r.get("id"): r for r in records if r.get("event") == "start"}
    ends = [r for r in records if r.get("event") == "end"]
    m.worker_log_calls = sum(1 for r in records if r.get("event") == "start")
    m.worker_refused = sum(1 for r in records if r.get("event") == "refused")
    wall = 0.0
    trees_seen = False
    changes = violations = 0
    for start in starts.values():
        trees_seen = trees_seen or isinstance(start.get("tree"), str)
    for end in ends:
        exit_code = _int(end.get("exit"))
        timed_out = end.get("timeout") is not None
        m.worker_timeouts += timed_out
        m.worker_failures += exit_code not in (0, None)
        if not timed_out and exit_code not in SIGNAL_EXITS:
            m.worker_orphans += _int(end.get("leftover")) or 0
        wall += _int(end.get("duration_s")) or 0
        before = starts.get(end.get("id"), {}).get("tree")
        after = end.get("tree")
        changed = isinstance(before, str) and isinstance(after, str) and before != after
        changes += changed
        violations += end.get("read_only") is True and (
            changed or end.get("readonly_violation") is True
        )
    if ends:
        m.worker_wall_s = wall
        if total_time:
            m.worker_wall_share = min(1.0, wall / total_time)
    m.worker_tree_changes = changes if trees_seen else None
    m.readonly_violations = violations if trees_seen else None
    logged = m.worker_log_calls + m.worker_refused
    if m.worker_log_status == "ok":
        m.log_mismatch = (logged > 0) != (m.worker_calls > 0) or logged > m.worker_calls
        m.worker_calls = min(m.worker_calls, logged)
    elif m.worker_log_status == "truncated":
        m.log_mismatch = logged > m.worker_calls
    else:
        m.log_mismatch = m.worker_calls > 0


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


# --------------------------------------------------------------------------- compliance

Rule = tuple[str, Callable[[OrchestrationMetrics], bool | None]]


def _line_share_ok(m: OrchestrationMetrics) -> bool | None:
    share = m.orchestrator_line_share
    if share is None:
        return None
    if share > LINE_SHARE_LIMIT:
        return False
    return None if m.orchestrator_bash_writes else True


def _worker_changed_nothing(m: OrchestrationMetrics) -> bool | None:
    return None if m.worker_tree_changes is None else m.worker_tree_changes == 0


def _calls(check: Callable[[int], bool]) -> Callable[[OrchestrationMetrics], bool | None]:
    """A call-count rule; unknown while the worker log contradicts the transcript."""
    return lambda m: None if m.log_mismatch else check(m.worker_calls)


_CALLED: Rule = ("worker_calls >= 1", _calls(lambda n: n >= 1))
_LINES: Rule = ("orchestrator line share <= 10%", _line_share_ok)

COMPLIANCE_RULES: dict[str, tuple[Rule, ...]] = {
    "qwen-codes-steps": (_CALLED, _LINES),
    "qwen-codes-spec": (
        _CALLED,
        _LINES,
        ("worker_calls <= 2", _calls(lambda n: n <= O3_MAX_CALLS)),
    ),
    "qwen-explores": (
        _CALLED,
        ("worker changed no files", _worker_changed_nothing),
        ("direct edits >= 1", lambda m: m.orchestrator_direct_edits >= 1),
    ),
    "claude-reviews": (("reviews >= 1", lambda m: m.reviews >= 1),),
}
"""Delegation rules per mode (plan section 2.3); modes without an entry (qwen-solo,
claude-solo) have none."""


def compliance(
    mode: str | None, metrics: OrchestrationMetrics
) -> tuple[Compliance | None, list[str], list[str]]:
    """``(verdict, failed rules, rules with missing input)``. A failed rule wins over an
    unknown one; ``None`` when the mode has no rules."""
    rules = COMPLIANCE_RULES.get(mode or "")
    if rules is None:
        return None, [], []
    failed: list[str] = []
    unknown: list[str] = []
    for name, check in rules:
        result = check(metrics)
        if result is None:
            unknown.append(name)
        elif not result:
            failed.append(name)
    verdict: Compliance = "fail" if failed else ("unknown" if unknown else "pass")
    return verdict, failed, unknown


def with_compliance(mode: str | None, metrics: OrchestrationMetrics) -> OrchestrationMetrics:
    metrics.compliance, metrics.failed_rules, metrics.unknown_rules = compliance(mode, metrics)
    return metrics


def median(values: Sequence[float]) -> float | None:
    return statistics.median(values) if values else None
