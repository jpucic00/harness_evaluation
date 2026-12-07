"""The stream-json recorder (``harnesses.claude_stream``) on recorded Claude Code streams.

Fixtures in ``tests/fixtures/claude_stream`` follow Claude Code 2.1.292's ``-p
--output-format stream-json --verbose`` output: one assistant line per content block
(fragments share ``message.id``), placeholder per-message ``output_tokens``, and a final
``result`` line whose ``modelUsage`` has the true totals.
"""

from __future__ import annotations

import contextvars
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import pytest
from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.event import Event, ModelEvent
from inspect_ai.log import Transcript, transcript
from inspect_ai.log._transcript import init_transcript
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    ContentReasoning,
    ModelCost,
    ModelInfo,
    ModelUsage,
)
from inspect_ai.model._model import (
    init_model_usage,
    init_role_usage,
    init_sample_model_data,
    record_and_check_model_usage,
    sample_model_usage,
    sample_role_usage,
)
from inspect_ai.model._model_info import _custom_models, _result_cache
from inspect_ai.solver import Generate, TaskState, solver
from inspect_ai.util import LimitExceededError, cost_limit, token_limit

from agenteval.config import (
    EnvironmentProfile,
    HarnessProfile,
    Limits,
    MatrixCell,
    ModelProfile,
    SuiteSelection,
)
from agenteval.harnesses import claude_stream
from agenteval.harnesses.claude_stream import (
    RECONCILIATION_METADATA,
    ClaudeStreamRecorder,
    StreamOutcome,
)
from agenteval.report import build_report
from agenteval.report.build import DETAILS_FILE
from agenteval.report.economics import count_model_calls, sample_economics

FIXTURES = Path(__file__).parent / "fixtures" / "claude_stream"
MODEL = "subscription/claude-sonnet-5-5"
HAIKU = "subscription/claude-haiku-5-5"
COST = ModelCost(input=2.0, output=10.0, input_cache_read=0.1, input_cache_write=2.5)
FAKE_TOKEN = "sk-ant-oat01-FAKE-0123456789abcdef"


def details_html(page: Path) -> str:
    """The full report written next to the overview ``index.html``."""
    return page.with_name(DETAILS_FILE).read_text()


def lines(name: str) -> list[str]:
    return (FIXTURES / f"{name}.jsonl").read_text().splitlines(keepends=True)


def result_usage(name: str) -> dict[str, dict[str, int]]:
    last = json.loads(lines(name)[-1])
    assert last["type"] == "result"
    usage: dict[str, dict[str, int]] = last["modelUsage"]
    return usage


class Run:
    """What a recorder left in a (simulated) active sample."""

    def __init__(self, recorder: ClaudeStreamRecorder, outcome: StreamOutcome | None) -> None:
        self.recorder = recorder
        self.outcome = outcome
        self.usage: dict[str, ModelUsage] = dict(sample_model_usage())
        self.roles: dict[str, ModelUsage] = dict(sample_role_usage())
        self.events: list[Event] = list(transcript().events)

    @property
    def model_events(self) -> list[ModelEvent]:
        return [e for e in self.events if isinstance(e, ModelEvent)]


def in_sample(body: Callable[[], Run]) -> Run:
    """Run ``body`` with fresh per-sample usage and transcript, as Inspect sets them up for
    a sample, in a copied context so nothing leaks into other tests."""

    def run() -> Run:
        init_sample_model_data()
        init_model_usage({})
        init_role_usage({})
        init_transcript(Transcript())
        return body()

    return contextvars.copy_context().run(run)


def record(name: str | list[str], **kwargs: str) -> Run:
    stream = lines(name) if isinstance(name, str) else name

    def body() -> Run:
        recorder = ClaudeStreamRecorder(MODEL, **kwargs)
        for line in stream:
            recorder.feed(line)
        return Run(recorder, recorder.finish())

    return in_sample(body)


def stream(*items: dict[str, object]) -> list[str]:
    return [json.dumps(item) + "\n" for item in items]


def init_line(model: str = "claude-sonnet-5-5", source: str = "none") -> dict[str, object]:
    return {
        "type": "system",
        "subtype": "init",
        "session_id": "s1",
        "model": model,
        "apiKeySource": source,
    }


@pytest.fixture
def priced(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Register the reference price under the synthetic model, as ``run.execute`` does."""
    monkeypatch.setitem(_custom_models, MODEL, ModelInfo(cost=COST))
    _result_cache.clear()
    yield
    _result_cache.clear()


def tokens(usage: ModelUsage) -> tuple[int, int, int, int]:
    return (
        usage.input_tokens,
        usage.output_tokens,
        usage.input_tokens_cache_read or 0,
        usage.input_tokens_cache_write or 0,
    )


def test_inspect_bookkeeping_is_pinned() -> None:
    # The recorder mirrors inspect_ai's private record_and_check_model_usage (0.3.281). When
    # Inspect's function calls something new, the mirror may be missing a step: re-check
    # ClaudeStreamRecorder._book against it, then update this list.
    assert set(record_and_check_model_usage.__code__.co_names) == {
        "inspect_ai.log._samples",
        "set_active_sample_token_limit_usage",
        "set_active_sample_total_cost",
        "set_active_sample_total_tokens",
        "model_usage_cost",
        "total_cost",
        "set_model_usage",
        "sample_model_usage_context_var",
        "get",
        "model_usage_context_var",
        "record_generate",  # throughput registry for Inspect's display: not mirrored
        "sample_role_usage_context_var",
        "role_usage_context_var",
        "record_model_usage",
        "sample_total_tokens",
        "token_limit_usage",
        "check_token_limit",
        "record_model_cost",
        "sample_total_cost",
        "check_cost_limit",
    }


def test_ok_run_books_result_totals() -> None:
    run = record("ok_tools")
    assert run.outcome is not None
    assert run.outcome.kind == "ok" and not run.outcome.is_error
    assert run.outcome.session_id == "5f0c2a6e-0000-4000-8000-000000000001"
    expected = result_usage("ok_tools")
    sonnet = expected["claude-sonnet-5-5"]
    haiku = expected["claude-haiku-5-5"]
    assert set(run.usage) == {MODEL, HAIKU}
    assert tokens(run.usage[MODEL]) == (
        sonnet["inputTokens"],
        sonnet["outputTokens"],
        sonnet["cacheReadInputTokens"],
        sonnet["cacheCreationInputTokens"],
    )
    assert tokens(run.usage[HAIKU]) == (haiku["inputTokens"], haiku["outputTokens"], 0, 0)
    assert run.usage[MODEL].total_tokens == 19 + 640 + 16800 + 6550
    assert run.roles == {}  # the task model has no role, as in Inspect
    # model events carry the same usage, so the report's per-model split covers it
    by_model: dict[str, ModelUsage] = {}
    for event in run.model_events:
        assert event.output.usage is not None
        by_model[event.model] = by_model.get(event.model, ModelUsage()) + event.output.usage
    assert {m: tokens(u) for m, u in by_model.items()} == {
        m: tokens(u) for m, u in run.usage.items()
    }


def test_events_tool_calls_and_reconciliation() -> None:
    run = record("ok_tools")
    events = run.model_events
    calls = [e for e in events if not (e.metadata or {}).get(RECONCILIATION_METADATA)]
    remainders = [e for e in events if (e.metadata or {}).get(RECONCILIATION_METADATA)]
    assert len(calls) == 6  # 4 main-thread messages, 2 subagent messages
    assert {e.model for e in remainders} == {MODEL, HAIKU}
    assert count_model_calls(events) == 6
    functions = [
        call.function for e in calls for call in e.output.choices[0].message.tool_calls or []
    ]
    assert functions == ["Bash", "Read", "Edit", "Task", "Bash"]
    # the remainder is the true output tokens the per-message placeholders missed
    sonnet_rest = next(e for e in remainders if e.model == MODEL).output.usage
    assert sonnet_rest is not None and tokens(sonnet_rest) == (0, 640 - 23, 0, 0)


def test_fragments_merge_and_inputs() -> None:
    run = record("ok_tools", prompt="Fix a.py")
    first, second, third, sub1, sub2, last = run.model_events[:6]
    message = first.output.choices[0].message
    assert isinstance(message.content, list)
    assert isinstance(message.content[0], ContentReasoning)
    assert message.text == "I'll look."
    assert [c.id for c in message.tool_calls or []] == ["toolu_01", "toolu_02"]
    assert first.output.usage is not None and first.output.usage.output_tokens == 12  # last
    assert [m.text for m in first.input] == ["Fix a.py"]
    assert [m.role for m in second.input] == ["tool", "tool"]
    assert [m.text for m in sub1.input] == ["Run the tests"]
    assert sub1.output.choices[0].message.tool_calls is not None
    assert [m.role for m in sub2.input] == ["tool"]
    assert [m.role for m in last.input] == ["tool"]
    assert third.output.choices[0].message.tool_calls is not None


def test_late_fragment_joins_its_booked_message() -> None:
    def assistant(block: dict[str, object], msg_id: str = "msg_01") -> dict[str, object]:
        usage = {"input_tokens": 10, "output_tokens": 1}
        return {
            "type": "assistant",
            "message": {
                "id": msg_id,
                "model": "claude-sonnet-5-5",
                "content": [block],
                "usage": usage,
            },
        }

    def tool_result(call_id: str) -> dict[str, object]:
        result = {"type": "tool_result", "tool_use_id": call_id, "content": "ok"}
        return {"type": "user", "message": {"content": [result]}}

    run = record(
        stream(
            init_line(),
            assistant({"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "a"}}),
            tool_result("t1"),  # tools run while the response still streams
            assistant({"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "b"}}),
            tool_result("t2"),
            assistant({"type": "text", "text": "done"}, "msg_02"),
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 20, "outputTokens": 2}},
            },
        )
    )
    first, second = run.model_events
    assert [c.id for c in first.output.choices[0].message.tool_calls or []] == ["t1", "t2"]
    assert second.output.completion == "done"
    assert tokens(run.usage[MODEL]) == (20, 2, 0, 0)  # the late fragment is not booked again
    assert [m.role for m in run.recorder.messages] == ["assistant", "tool", "tool", "assistant"]
    assert [getattr(m, "function", None) for m in run.recorder.messages[1:3]] == ["Bash"] * 2


def test_messages_and_output_are_the_main_thread() -> None:
    run = record("ok_tools")
    messages = run.recorder.messages
    assert [m.role for m in messages] == [
        "assistant",
        "tool",
        "tool",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
    ]
    tool = messages[1]
    assert isinstance(tool, ChatMessageTool)
    assert tool.function == "Bash" and tool.tool_call_id == "toolu_01"
    assert run.recorder.output.completion == "Done: fixed a.py."
    assert all(not isinstance(m, ChatMessageUser) for m in messages)  # subagent prompt left out


def test_reference_cost_prices_one_hour_cache_writes(priced: None) -> None:
    run = record("ok_tools")
    first = run.model_events[0].output.usage
    assert first is not None and first.total_cost is not None
    # 5000 one-hour cache writes at 2 / 1.25 of the 5-minute rate
    assert first.total_cost == pytest.approx((3 * 2.0 + 12 * 10.0 + 5000 * 2.5 * 1.6) / 1e6)
    assert run.usage[MODEL].total_cost is not None
    assert run.usage[HAIKU].total_cost is None  # no price registered for the helper model


def test_cost_limit_trips_live(priced: None) -> None:
    stream_lines = lines("ok_tools")

    def body() -> Run:
        recorder = ClaudeStreamRecorder(MODEL)
        with pytest.raises(LimitExceededError) as raised, cost_limit(0.001):
            for line in stream_lines:
                recorder.feed(line)
        assert raised.value.type == "cost"
        # tripped when msg_01 was complete: at its first tool result
        assert '"toolu_01"' in stream_lines[len(recorder.raw_lines) - 1]
        recorder.feed(stream_lines[len(recorder.raw_lines)])  # a line read before the stop
        return Run(recorder, recorder.finish())

    run = in_sample(body)
    assert run.outcome is not None and run.outcome.kind == "no_result"
    calls = [e for e in run.model_events if RECONCILIATION_METADATA not in (e.metadata or {})]
    assert len(calls) == 1


def test_token_limit_trips_live() -> None:
    def body() -> Run:
        recorder = ClaudeStreamRecorder(MODEL)
        with pytest.raises(LimitExceededError) as raised, token_limit(1000):
            for line in lines("ok_tools"):
                recorder.feed(line)
        assert raised.value.type == "token"
        return Run(recorder, None)

    assert len(in_sample(body).model_events) == 1


def test_rate_limited() -> None:
    def body() -> Run:
        recorder = ClaudeStreamRecorder(MODEL)
        stream_lines = lines("rate_limited")
        for line in stream_lines[:2]:
            recorder.feed(line)
        assert recorder.stop_kind is None
        recorder.feed(stream_lines[2])  # api_retry 429: stop instead of retrying
        assert recorder.stop_kind == "rate_limited"
        for line in stream_lines[3:]:
            recorder.feed(line)
        return Run(recorder, recorder.finish())

    run = in_sample(body)
    assert run.outcome is not None
    assert run.outcome.kind == "rate_limited" and run.outcome.is_error
    assert run.outcome.resets_at == 1764900000
    assert run.outcome.limit_type == "five_hour"
    assert "five_hour" in run.outcome.message
    # the <synthetic> error message is no model call; the result's output tokens are booked
    assert len(run.model_events) == 2
    assert tokens(run.usage[MODEL]) == (3, 40, 0, 2000)


def test_rejected_event_alone_is_rate_limited() -> None:
    run = record(
        stream(
            init_line(),
            {
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "status": "rejected",
                    "resetsAt": 5,
                    "rateLimitType": "seven_day",
                },
            },
        )
    )
    assert run.outcome is not None and run.outcome.kind == "rate_limited"
    assert run.outcome.limit_type == "seven_day" and run.outcome.result is None


def test_auth_error() -> None:
    def body() -> Run:
        recorder = ClaudeStreamRecorder(MODEL)
        stream_lines = lines("auth_error")
        recorder.feed(stream_lines[0])
        recorder.feed(stream_lines[1])
        assert recorder.stop_kind == "auth_error"
        recorder.feed(stream_lines[2])
        return Run(recorder, recorder.finish())

    run = in_sample(body)
    assert run.outcome is not None and run.outcome.kind == "auth_error"
    assert run.model_events == [] and run.usage == {}
    assert isinstance(run.recorder.messages[0], ChatMessageAssistant)


def test_not_logged_in_is_auth_error() -> None:
    run = record(
        stream(
            init_line(),
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "result": "Not logged in · Please run /login",
                "modelUsage": {},
            },
        )
    )
    assert run.outcome is not None and run.outcome.kind == "auth_error"


def test_missing_result_estimates_output_tokens() -> None:
    run = record("no_result")
    assert run.outcome is not None
    assert run.outcome.kind == "no_result" and run.outcome.result is None
    event, estimated = run.model_events
    calls = event.output.choices[0].message.tool_calls or []
    assert [c.arguments for c in calls] == [{"command": "sleep 1000"}]
    # the placeholder (9) is topped up to an estimate from the message's content
    message = event.output.choices[0].message
    blocks = json.loads(lines("no_result")[1])["message"]["content"]
    blocks += json.loads(lines("no_result")[2])["message"]["content"]
    chars = sum(len(json.dumps(b)) for b in blocks)
    assert message.tool_calls and chars > 9 * claude_stream.ESTIMATE_CHARS_PER_TOKEN
    assert (estimated.metadata or {})[RECONCILIATION_METADATA] == "estimated"
    assert estimated.output.usage is not None
    assert tokens(estimated.output.usage) == (0, -(-chars // 4) - 9, 0, 0)
    assert tokens(run.usage[MODEL]) == (3, -(-chars // 4), 0, 4000)
    assert run.recorder.usage_basis == "estimated"
    assert any("estimated" in note for note in run.recorder.notes)
    assert run.recorder.output.completion == "Running the build."


def test_usage_basis() -> None:
    assert record("ok_tools").recorder.usage_basis == "result"
    no_usage = stream(init_line(), {"type": "result", "subtype": "success", "is_error": False})
    assert record(no_usage).recorder.usage_basis == "stream"


DATED = "claude-sonnet-5-5-20261001"


def dated_stream(message_model: str, usage_key: str) -> list[str]:
    usage = {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 100}
    assistant = {
        "type": "assistant",
        "message": {
            "id": "msg_01",
            "model": message_model,
            "content": [{"type": "text", "text": "done"}],
            "usage": usage,
        },
    }
    totals = {"inputTokens": 10, "outputTokens": 50, "cacheReadInputTokens": 100}
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "modelUsage": {usage_key: totals},
    }
    return stream(init_line(), assistant, result)


@pytest.mark.parametrize(
    ("message_model", "usage_key"),
    [(DATED, "claude-sonnet-5-5"), ("claude-sonnet-5-5", DATED), (DATED, f"{DATED}[1m]")],
)
def test_snapshot_ids_book_under_one_model(message_model: str, usage_key: str) -> None:
    run = record(dated_stream(message_model, usage_key))
    # one priced name, and the totals are modelUsage's: nothing booked twice
    assert set(run.usage) == {MODEL}
    assert tokens(run.usage[MODEL]) == (10, 50, 100, 0)
    assert run.model_events[0].output.choices[0].message.model == MODEL


def test_dated_init_model_is_the_expected_model() -> None:
    run = record(stream(init_line(model=DATED)))
    assert run.outcome is not None and run.outcome.kind == "no_result"
    assert claude_stream.model_id("claude-haiku-5-5[1m]") == "claude-haiku-5-5"
    assert claude_stream.model_id("claude-sonnet-5-5-1") == "claude-sonnet-5-5-1"


def test_limits_are_checked_on_reconciled_totals(priced: None) -> None:
    stream_lines = lines("ok_tools")

    def body() -> Run:
        recorder = ClaudeStreamRecorder(MODEL)
        with cost_limit(0.03):  # live ~$0.027, reconciled ~$0.033
            for line in stream_lines:
                recorder.feed(line)
            outcome = recorder.finish()
            with pytest.raises(LimitExceededError) as raised:
                recorder.check_limits()
        assert raised.value.type == "cost"
        return Run(recorder, outcome)

    assert in_sample(body).outcome is not None


def test_unknown_lines_do_not_crash() -> None:
    run = record("unknown_lines")
    assert run.outcome is not None and run.outcome.kind == "ok"
    assert "a stdout line is not JSON" in run.recorder.notes
    assert "plan limit warning (seven_day)" in run.recorder.notes
    assert len(run.recorder.raw_lines) == len(lines("unknown_lines"))
    assert tokens(run.usage[MODEL]) == (0, 7, 0, 0)
    calls = run.model_events[0].output.choices[0].message.tool_calls or []
    assert [(c.function, c.arguments) for c in calls] == [("Bash", {})]


def test_wrong_model_or_api_key_stops() -> None:
    no_source = init_line()
    del no_source["apiKeySource"]
    for line in (
        init_line(model="claude-opus-5"),
        init_line(source="ANTHROPIC_API_KEY"),
        init_line(source="/login managed key"),  # not on the allow-list
        no_source,
    ):

        def body(first: dict[str, object] = line) -> Run:
            recorder = ClaudeStreamRecorder(MODEL)
            recorder.feed(json.dumps(first))
            assert recorder.stop_kind == "error"
            return Run(recorder, recorder.finish())

        run = in_sample(body)
        assert run.outcome is not None and run.outcome.kind == "error"


def test_model_call_before_init_stops() -> None:
    assistant = {
        "type": "assistant",
        "message": {"id": "m1", "model": "claude-sonnet-5-5", "content": [], "usage": {}},
    }
    run = record(stream(assistant))
    assert run.outcome is not None and run.outcome.kind == "error"
    assert "before its init line" in run.outcome.message
    # Claude Code's own error text (no API call) before init is classified as usual
    synthetic = {
        "type": "assistant",
        "error": "authentication_failed",
        "message": {"id": "m1", "model": "<synthetic>", "content": []},
    }
    run = record(stream(synthetic))
    assert run.outcome is not None and run.outcome.kind == "auth_error"


def test_api_error_and_redaction() -> None:
    run = record(
        stream(
            init_line(),
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "terminal_reason": "api_error",
                "api_error_status": 500,
                "result": f"API Error: 500 echoed {FAKE_TOKEN}",
                "modelUsage": {},
            },
        )
    )
    assert run.outcome is not None and run.outcome.kind == "api_error"
    assert "api_error_status 500" in run.outcome.message
    assert FAKE_TOKEN not in run.outcome.message and "sk-ant-[redacted]" in run.outcome.message


def test_other_errors() -> None:
    run = record(
        stream(
            init_line(),
            {
                "type": "result",
                "subtype": "error_max_budget_usd",
                "is_error": True,
                "terminal_reason": "budget_exhausted",
                "modelUsage": {},
            },
        )
    )
    assert run.outcome is not None and run.outcome.kind == "error"
    assert "error_max_budget_usd" in run.outcome.message


def test_raw_lines_drop_the_middle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_stream, "RAW_LINES_LIMIT", 100)
    recorder = ClaudeStreamRecorder(MODEL)
    for i in range(50):
        recorder.feed(f"line {i:04d}\n")  # 10 bytes with the newline
    raw = recorder.raw_lines
    marker = json.loads(raw[5])
    assert raw[:5] == [f"line {i:04d}" for i in range(5)]
    assert marker == {"type": "agenteval_truncated", "dropped_lines": 40, "dropped_bytes": 400}
    assert raw[6:] == [f"line {i:04d}" for i in range(45, 50)]


@solver
def replay(name: str) -> Callable[..., object]:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        recorder = ClaudeStreamRecorder(MODEL)
        for line in lines(name):
            recorder.feed(line)
        outcome = recorder.finish()
        state.messages.extend(recorder.messages)
        state.output = recorder.output
        state.metadata["claude_outcome"] = outcome.kind
        return state

    return solve


def test_eval_log_and_report(tmp_path: Path, priced: None) -> None:
    cell = MatrixCell(
        run="sub-run",
        suite=SuiteSelection(name="capability"),
        model=ModelProfile(
            name="claude-sonnet-subscription",
            access="subscription",
            agent_models={"claude_code": "claude-sonnet-5-5"},
        ),
        harness=HarnessProfile(name="claude-code-solo-none", agent="claude_code"),
        environment=EnvironmentProfile(name="docker-ubuntu", provider="docker"),
        limits=Limits(),
    )
    task = Task(
        name=cell.task_name,
        dataset=[Sample(id="k1", input="Fix a.py")],
        solver=replay("ok_tools"),
        metadata=cell.metadata(),
    )
    log_dir = tmp_path / "logs" / "run1"
    (log,) = eval(task, model="mockllm/model", log_dir=str(log_dir), display="none")
    assert log.status == "success" and log.samples
    sample = log.samples[0]
    assert sample.metadata["claude_outcome"] == "ok"
    assert tokens(sample.model_usage[MODEL])[1] == 640
    assert sample.output.completion == "Done: fixed a.py."
    econ = sample_economics(sample, None, {MODEL: {"input": 2.0, "output": 10.0}})
    assert econ.model_calls == 6 and econ.tool_calls == 5
    assert econ.cost_source == "unknown"  # the unpriced helper model leaves it open
    assert econ.by_model[MODEL].total == sample.model_usage[MODEL].total_tokens
    both = {MODEL: {"input": 2.0, "output": 10.0}, HAIKU: {"input": 1.0, "output": 5.0}}
    econ = sample_economics(sample, None, both)
    assert econ.cost_source == "reference" and econ.cost_usd is not None

    out = tmp_path / "reports" / "run1"
    html = details_html(build_report(log_dir, out))
    data = json.loads((out / "data.json").read_text())
    (config,) = data["run"]["configs"]
    assert config["reference_priced"] == [MODEL]
    assert "reference cost" in html  # the model's line in the usage table
    assert "subscription: reference cost" not in html and "not spend" not in html


def test_report_warns_when_usage_is_not_the_result_lines() -> None:
    from types import SimpleNamespace

    from inspect_ai.log import EvalSample

    from agenteval.constants import METADATA_CLAUDE_USAGE
    from agenteval.report.records import SampleRecord, _claude_usage_warning

    record = cast(SampleRecord, SimpleNamespace(id="k1", epoch=1))

    def warning(usage: object) -> str | None:
        sample = EvalSample(id="k1", epoch=1, input="x", target="", metadata={})
        if usage is not None:
            sample.metadata[METADATA_CLAUDE_USAGE] = usage
        return _claude_usage_warning(sample, record)

    assert warning(None) is None
    assert warning({"outcome": "ok", "basis": "result", "notes": []}) is None
    estimated = warning({"outcome": "no_result", "basis": "estimated", "notes": []})
    assert estimated is not None and "estimated from message content" in estimated
    stream_only = warning({"outcome": "error", "basis": "stream", "notes": []})
    assert stream_only is not None and "under-counted" in stream_only
