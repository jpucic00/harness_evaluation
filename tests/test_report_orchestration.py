"""Orchestration metrics and delegation compliance (report.orchestration)."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from inspect_ai.event import ModelEvent
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessageAssistant,
    GenerateConfig,
    ModelOutput,
    ModelUsage,
)
from inspect_ai.tool import ToolCall

from agenteval.report.orchestration import (
    COMPLIANCE_RULES,
    OrchestrationMetrics,
    bash_effects,
    compliance,
    edit_lines,
    orchestration_metrics,
    with_compliance,
)

CLAUDE = "anthropic/claude-sonnet-5-5"
QWEN = "openrouter/qwen/qwen3.8-27b"
ROLES = {CLAUDE: "orchestrator", QWEN: "worker", "qwen/qwen3.8-27b": "worker"}


def event(
    model: str,
    calls: Sequence[ToolCall] = (),
    *,
    input_tokens: int = 0,
    cache_read: int = 0,
    role: str | None = None,
) -> ModelEvent:
    message = ChatMessageAssistant(content="", tool_calls=list(calls) or None)
    return ModelEvent(
        model=model,
        role=role,
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput(
            model=model,
            choices=[ChatCompletionChoice(message=message, stop_reason="stop")],
            usage=ModelUsage(
                input_tokens=input_tokens,
                output_tokens=10,
                total_tokens=input_tokens + cache_read + 10,
                input_tokens_cache_read=cache_read or None,
            ),
        ),
    )


def bash(command: str) -> ToolCall:
    return ToolCall(id=command[:8], function="Bash", arguments={"command": command})


def edit(old: str, new: str, path: str = "a.go") -> ToolCall:
    return ToolCall(
        id="e",
        function="Edit",
        arguments={"file_path": path, "old_string": old, "new_string": new},
    )


def write(path: str, content: str) -> ToolCall:
    return ToolCall(id="w", function="Write", arguments={"file_path": path, "content": content})


def log(*calls: tuple[str | None, str | None, dict[str, object]]) -> dict[str, object]:
    """A worker log: one (before tree, after tree, extra end fields) per call."""
    records: list[dict[str, object]] = []
    for i, (before, after, extra) in enumerate(calls, start=1):
        records.append({"v": 1, "event": "start", "id": f"c{i}", "tree": before})
        records.append(
            {
                "v": 1,
                "event": "end",
                "id": f"c{i}",
                "exit": 0,
                "timeout": None,
                "leftover": 0,
                "duration_s": 30,
                "tree": after,
                **extra,
            }
        )
    return {"status": "ok", "records": records}


def test_per_role_counts() -> None:
    events = [
        event(
            CLAUDE,
            [bash("opencode-worker -f /tmp/spec.md"), bash("go test ./...")],
            input_tokens=900,
            cache_read=100,
        ),
        event(
            CLAUDE,
            [
                ToolCall(id="t", function="Task", arguments={"subagent_type": "Explore"}),
                ToolCall(id="t2", function="Agent", arguments={}),
                edit("a\nb\nc", "a\nB\nc"),
            ],
            input_tokens=2_000,
        ),
        event(
            QWEN,
            [
                ToolCall(
                    id="w",
                    function="write",
                    arguments={"filePath": "x.go", "content": "1\n2\n3\n4"},
                )
            ],
        ),
        event(
            "qwen/qwen3.8-27b",
            [
                ToolCall(
                    id="w2",
                    function="edit",
                    arguments={"filePath": "x.go", "oldString": "1", "newString": "one"},
                )
            ],
        ),
        event(CLAUDE, [bash("cat out.txt > /tmp/notes; echo ok 2>&1 >/dev/null")], role="grader"),
    ]
    m = orchestration_metrics(events, ROLES, None, patch_lines=20, total_time=100.0)
    assert m.worker_calls == 1 and m.rounds == 0
    assert m.builtin_subagent_calls == {"Explore": 1, "general-purpose": 1}
    assert m.orchestrator_direct_edits == 1 and m.orchestrator_bash_writes == 0
    assert m.orchestrator_lines == 2  # one line replaced: 1 deleted + 1 added
    assert m.worker_lines == 4 + 2  # the alias counts as the worker
    assert m.orchestrator_line_share == pytest.approx(2 / 20)
    assert m.worker_line_share == pytest.approx(6 / 20)
    assert m.orchestrator_input_tokens == 3_000 and m.orchestrator_peak_context == 2_000
    assert m.worker_log_status is None and not m.log_mismatch  # scorer role ignored


BASH_WRITES = [
    "sed -i 's/a/b/' x.go",
    "sed -e 's/a/b/' -i x.go",
    "sed --in-place 's/a/b/' x.go",
    "perl -pi -e 's/a/b/' x.go",
    "cat <<EOF > main.go\npackage main\nEOF",
    "echo x >> a.txt",
    "go run gen.go 1>out.go",
    "echo hi>a.txt",
    "go build &> build.log",
    "git apply p.diff",
    "git -C repo checkout -- x.go",
    "git restore x.go",
    "git stash",
    "tee f.go",
    "go test ./... | tee out.txt",
    "cp a.go b.go",
    "mv a.go b.go",
    "rm x.go",
    "touch new.go",
    "patch -p1 < fix.diff",
    "cat fix.diff | patch -p1",
    "python3 - <<EOF\nopen('a.go', 'w').write('x')\nEOF",
    "python3 -c \"import pathlib; pathlib.Path('a.go').write_text('x')\"",
    "gofmt -w a.go",
    "cd /repo && sudo rm -f a.go",
]
BASH_READS = [
    "go test ./... 2>&1",
    "ls > /dev/null",
    "cat a > /tmp/x",
    "grep -n foo a.go",
    "go build ./... &> /dev/null",
    "go test ./... | grep -v '=> ok'",
    "grep 'a->b' a.go",
    "git log --patch -1",
    "git format-patch -1 --stdout",
    "git stash list",
    "python3 -c 'print(1 > 0)'",
    "go test ./... | tee /tmp/out",
    "cp a.go /tmp/a.go",
    "rm -rf /tmp/build",
    "perl -Mstrict -ne 'print if /x/' a.go",
    "cat > /tmp/spec.md <<'EOF'\nmake a -> b, keep x > y\nEOF",
    'echo "done > now"',
    "go test ./... 2>&1 | tail -5",
    "gofmt -l .",
]


@pytest.mark.parametrize("command", BASH_WRITES)
def test_bash_writes(command: str) -> None:
    assert bash_effects(command) == (0, True)


@pytest.mark.parametrize("command", BASH_READS)
def test_bash_reads(command: str) -> None:
    assert bash_effects(command) == (0, False)


@pytest.mark.parametrize(
    ("command", "invocations"),
    [
        ("opencode-worker -f /tmp/spec.md", 1),
        ("cd /repo && opencode-worker --read-only 'find the bug'", 1),
        ("timeout 900 opencode-worker -f /tmp/spec.md", 1),
        ("cat /tmp/spec.md | opencode-worker -f -", 1),
        ("opencode-worker -f - <<'EOF'\nnot opencode-worker again\nEOF", 1),
        ("opencode-worker -f a; opencode-worker -f b", 2),
        ("which opencode-worker", 0),
        ("opencode-worker --help", 0),
        ("ls -l $(which opencode-worker)", 0),
        ("cat /usr/local/bin/opencode-worker", 0),
        ("echo 'run opencode-worker next'", 0),
        ("type opencode-worker", 0),
    ],
)
def test_worker_invocations(command: str, invocations: int) -> None:
    assert bash_effects(command) == (invocations, False)


def test_bash_write_counts() -> None:
    commands = [*BASH_WRITES[:5], *BASH_READS[:5]]
    m = orchestration_metrics([event(CLAUDE, [bash(c) for c in commands])], ROLES, None)
    assert m.orchestrator_bash_writes == m.orchestrator_direct_edits == 5


def test_scratch_writes_are_not_edits() -> None:
    """qwen-codes-spec writes its spec to /tmp with the Write tool: not a direct edit, no lines."""
    spec = "\n".join(f"spec line {i}" for i in range(40))
    events = [
        event(CLAUDE, [write("/tmp/spec.md", spec), bash("opencode-worker -f /tmp/spec.md")]),
        event(QWEN, [edit("a\nb", "a\nc\nd")]),
        event(CLAUDE, [edit("x", "y", "/tmp/notes.txt")]),
    ]
    m = with_compliance(
        "qwen-codes-spec", orchestration_metrics(events, ROLES, log(("t0", "t1", {})))
    )
    assert m.orchestrator_direct_edits == 0 and m.orchestrator_lines == 0
    assert m.worker_lines == 3 and m.orchestrator_line_share == 0.0
    assert m.compliance == "pass"


def test_edit_lines() -> None:
    assert edit_lines(edit("a\nb", "a\nc\nd")) == 3
    multi = ToolCall(
        id="m",
        function="MultiEdit",
        arguments={"file_path": "a", "edits": [{"old_string": "x", "new_string": "y"}] * 2},
    )
    assert edit_lines(multi) == 4
    opencode_multi = ToolCall(
        id="m",
        function="multiedit",
        arguments={"filePath": "a", "edits": [{"oldString": "x", "newString": "y\nz"}]},
    )
    assert edit_lines(opencode_multi) == 3
    assert edit_lines(ToolCall(id="w", function="Write", arguments={"content": "a\nb\n"})) == 2


def test_rewrite_counts_the_diff_against_the_last_content() -> None:
    files: dict[str, str] = {}
    assert edit_lines(write("a.go", "1\n2\n3\n4"), files) == 4
    assert edit_lines(edit("2", "two"), files) == 2  # a.go is now 1, two, 3, 4
    assert edit_lines(write("a.go", "1\ntwo\n3\nfour"), files) == 2  # 4 -> four
    assert edit_lines(edit("missing", "x"), files) == 2 and "a.go" not in files
    assert edit_lines(write("a.go", "1\n2"), files) == 2  # content unknown again


def test_worker_log_metrics() -> None:
    worker_log = log(
        ("t0", "t1", {}),
        ("t1", "t1", {"read_only": True}),
        ("t1", "t2", {"read_only": True, "readonly_violation": True, "exit": 1}),
        ("t2", "t2", {"timeout": "wall", "exit": 124, "leftover": 2}),
        ("t2", "t2", {"exit": 0, "leftover": 1}),
        ("t2", "t2", {"exit": 143, "leftover": 3}),
    )
    records = worker_log["records"]
    assert isinstance(records, list)
    records.append({"v": 1, "event": "refused", "id": "c7", "reason": "max_calls"})
    events = [event(CLAUDE, [bash("opencode-worker x")] * 6)]
    m = orchestration_metrics(events, ROLES, worker_log, total_time=360.0)
    assert m.worker_log_calls == 6 and m.worker_refused == 1
    assert m.worker_failures == 3 and m.worker_timeouts == 1
    assert m.worker_orphans == 1  # only after a normal exit (not the limit or the signal)
    assert m.worker_tree_changes == 2 and m.readonly_violations == 1
    assert m.worker_wall_s == 180 and m.worker_wall_share == pytest.approx(0.5)
    assert m.log_mismatch is True  # 7 logged calls (6 + 1 refused) for 6 worker Bash calls


@pytest.mark.parametrize(
    ("status", "records", "calls", "mismatch"),
    [
        ("ok", log(("a", "b", {}))["records"], 1, False),
        ("ok", [], 1, True),  # the worker ran, the log is empty
        ("ok", log(("a", "b", {}))["records"], 0, True),  # logged calls, no worker Bash call
        ("missing", [], 1, True),
        ("missing", [], 0, False),
        ("truncated", log(("a", "b", {}))["records"], 3, False),
        ("unparseable", [], 1, True),
        ("unparseable", [], 0, False),
        ("not_regular_file", [], 1, True),
    ],
)
def test_worker_log_statuses(
    status: str, records: list[dict[str, object]], calls: int, mismatch: bool
) -> None:
    events = [event(CLAUDE, [bash("opencode-worker -f -")] * calls)]
    m = orchestration_metrics(events, ROLES, {"status": status, "records": records})
    assert m.worker_log_status == status and m.log_mismatch is mismatch


def test_logged_invocations_cap_the_transcript_count() -> None:
    """A worker call that never reached the wrapper (a usage error) is not a call."""
    events = [event(CLAUDE, [bash("opencode-worker -x"), bash("opencode-worker -f /tmp/s")])]
    m = orchestration_metrics(events, ROLES, log(("a", "b", {})))
    assert m.worker_calls == 1 and m.rounds == 0 and not m.log_mismatch


def test_call_rules_are_unknown_on_a_log_mismatch() -> None:
    m = metrics(worker_calls=3, orchestrator_line_share=0.0, log_mismatch=True)
    assert compliance("qwen-codes-spec", m) == (
        "unknown",
        [],
        ["worker_calls >= 1", "worker_calls <= 2"],
    )


def test_no_trees_means_unknown_changes() -> None:
    m = orchestration_metrics([], ROLES, log((None, None, {})))
    assert m.worker_tree_changes is None and m.readonly_violations is None


def metrics(**fields: object) -> OrchestrationMetrics:
    return OrchestrationMetrics.model_validate(fields)


@pytest.mark.parametrize(
    ("mode", "fields", "verdict", "failed", "unknown"),
    [
        ("qwen-solo", {}, None, [], []),
        ("claude-solo", {"worker_calls": 3}, None, [], []),
        (None, {}, None, [], []),
        ("qwen-codes-steps", {"worker_calls": 1, "orchestrator_line_share": 0.05}, "pass", [], []),
        (
            "qwen-codes-steps",
            {"worker_calls": 0, "orchestrator_line_share": 0.5},
            "fail",
            ["worker_calls >= 1", "orchestrator line share <= 10%"],
            [],
        ),
        # no patch lines: the share is unknown
        (
            "qwen-codes-steps",
            {"worker_calls": 2},
            "unknown",
            [],
            ["orchestrator line share <= 10%"],
        ),
        # Bash writes: the share is a lower bound, unknown while it is under the limit ...
        (
            "qwen-codes-steps",
            {"worker_calls": 1, "orchestrator_line_share": 0.0, "orchestrator_bash_writes": 1},
            "unknown",
            [],
            ["orchestrator line share <= 10%"],
        ),
        # ... and a failure once it is over it
        (
            "qwen-codes-steps",
            {"worker_calls": 1, "orchestrator_line_share": 0.3, "orchestrator_bash_writes": 1},
            "fail",
            ["orchestrator line share <= 10%"],
            [],
        ),
        ("qwen-codes-spec", {"worker_calls": 2, "orchestrator_line_share": 0.0}, "pass", [], []),
        (
            "qwen-codes-spec",
            {"worker_calls": 3, "orchestrator_line_share": 0.0},
            "fail",
            ["worker_calls <= 2"],
            [],
        ),
        (
            "qwen-explores",
            {"worker_calls": 1, "worker_tree_changes": 0, "orchestrator_direct_edits": 2},
            "pass",
            [],
            [],
        ),
        (
            "qwen-explores",
            {"worker_calls": 1, "worker_tree_changes": 1, "orchestrator_direct_edits": 0},
            "fail",
            ["worker changed no files", "direct edits >= 1"],
            [],
        ),
        (
            "qwen-explores",
            {"worker_calls": 1, "orchestrator_direct_edits": 1},
            "unknown",
            [],
            ["worker changed no files"],
        ),
        # a failed rule wins over an unknown one
        (
            "qwen-explores",
            {"worker_calls": 0},
            "fail",
            ["worker_calls >= 1", "direct edits >= 1"],
            ["worker changed no files"],
        ),
    ],
)
def test_compliance_per_mode(
    mode: str | None,
    fields: dict[str, object],
    verdict: str | None,
    failed: list[str],
    unknown: list[str],
) -> None:
    assert compliance(mode, metrics(**fields)) == (verdict, failed, unknown)


def test_rule_table_covers_the_wave1_modes() -> None:
    assert set(COMPLIANCE_RULES) == {
        "qwen-codes-steps",
        "qwen-codes-spec",
        "qwen-explores",
        "claude-reviews",
    }


def test_reconciliation_record_is_no_context() -> None:
    from agenteval.harnesses.claude_stream import RECONCILIATION_METADATA

    remainder = event(CLAUDE, input_tokens=50_000)
    remainder.metadata = {RECONCILIATION_METADATA: True}
    m = orchestration_metrics([event(CLAUDE, input_tokens=2_000), remainder], ROLES, None)
    assert m.orchestrator_input_tokens == 52_000  # counted as input
    assert m.orchestrator_peak_context == 2_000  # but not as one call's context
