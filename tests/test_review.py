"""Mode claude-reviews: the reviewer session, the hook loop, its config and its report roles."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from inspect_ai.event import ModelEvent
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessage,
    ChatMessageAssistant,
    GenerateConfig,
    ModelOutput,
    ModelUsage,
    get_model,
)
from inspect_ai.solver import TaskState
from inspect_ai.tool import ToolCall
from inspect_ai.util import ExecResult
from inspect_ai.util._store import Store, init_subtask_store

from agenteval import constants, review
from agenteval.config import (
    ConfigError,
    HarnessProfile,
    Reviewer,
    RunConfig,
    expand_matrix,
    load_profiles,
    load_run,
)
from agenteval.harnesses import opencode
from agenteval.report.orchestration import COMPLIANCE_RULES, compliance, orchestration_metrics
from agenteval.report.overview import MODES
from agenteval.report.records import ConfigInfo, _roles

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config"
TICKET = "Reject ECDSA signatures with trailing bytes."


@pytest.fixture(autouse=True)
def fresh_store() -> None:
    init_subtask_store(Store())


class LocalSandbox:
    """Runs a sandbox exec on the host (git on a temporary repository)."""

    async def exec(
        self,
        cmd: list[str],
        input: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
    ) -> ExecResult[str]:
        done = subprocess.run(
            cmd, cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True, text=True
        )
        return ExecResult(done.returncode == 0, done.returncode, done.stdout, done.stderr)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    git(ws, "init", "-q")
    (ws / "Verify.java").write_text("class Verify {\n  boolean ok() { return true; }\n}\n")
    git(ws, "add", "-A")
    git(ws, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "base")
    return ws


def reviewer_model(answers: list[str]) -> tuple[Any, list[list[ChatMessage]]]:
    seen: list[list[ChatMessage]] = []
    model = get_model(
        "mockllm/reviewer",
        custom_outputs=[ModelOutput.from_content("mockllm/reviewer", a) for a in answers],
    )
    generate = model.generate

    async def spy(messages: list[ChatMessage], *args: Any, **kwargs: Any) -> ModelOutput:
        seen.append(list(messages))
        return await generate(messages, *args, **kwargs)

    model.generate = spy  # type: ignore[method-assign]
    return model, seen


def session(repo: Path, answers: list[str], **reviewer: Any) -> tuple[Any, list[Any]]:
    model, seen = reviewer_model(answers)
    sess = review.ReviewSession(
        reviewer=Reviewer(model="r", **reviewer),
        model=model,
        ticket=TICKET,
        workspace=str(repo),
        sbox=LocalSandbox(),  # type: ignore[arg-type]
        review_dir=str(repo.parent / "review"),
        git_dirs=(str(repo / ".git"),),
    )
    return sess, seen


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.mark.parametrize(
    ("text", "verdict"),
    [
        ("VERDICT: APPROVE\nLooks good.", "approve"),
        ("**VERDICT:** changes\n1. Verify.java: ...", "changes"),
        ("Some text without a verdict", "unknown"),
    ],
)
def test_parse_verdict(text: str, verdict: str) -> None:
    assert review.parse_verdict(text) == verdict


def test_first_review_sees_the_whole_change_and_follow_ups_only_the_new_part(repo: Path) -> None:
    (repo / "notes.txt").write_text("there before the agent\n")
    sess, seen = session(repo, ["VERDICT: CHANGES\n1. Handle null.", "VERDICT: APPROVE"])

    async def flow() -> list[tuple[str, Any]]:
        await sess.start()
        out = [await sess.review("agent", "nothing yet")]
        (repo / "Verify.java").write_text("class Verify {\n  boolean ok() { return false; }\n}\n")
        out.append(await sess.review("agent", "return false on bad length"))
        out.append(await sess.review("hook"))  # same code: not sent again
        (repo / "Null.java").write_text("class Null {}\n")
        out.append(await sess.review("hook"))
        return out

    none, first, same, follow = run(flow())
    assert none == ("There are no changes to review yet: make the change first.", None)
    assert first == ("VERDICT: CHANGES\n1. Handle null.", "changes")
    assert same[1] is None and "findings still stand" in same[0] and "Handle null" in same[0]
    assert follow == ("VERDICT: APPROVE", "approve")
    assert len(seen) == 2
    first_prompt, follow_prompt = seen[0][1].text, seen[1][1].text
    assert TICKET in first_prompt and "return false on bad length" in first_prompt
    assert "return false;" in first_prompt and "notes.txt" not in first_prompt
    assert "follow-up review" in follow_prompt and "Handle null" in follow_prompt
    assert "Null.java" in follow_prompt and "return false;" not in follow_prompt
    log = sess.log()
    assert [e["event"] for e in log] == ["skipped", "review", "skipped", "review"]
    assert [e.get("trigger") for e in log] == ["agent", "agent", "hook", "hook"]
    assert log[3]["follow_up"] is True and log[3]["from_tree"] == log[1]["tree"]


def test_the_review_limit_ends_reviews(repo: Path) -> None:
    sess, seen = session(repo, ["VERDICT: CHANGES\n1. x"], max_reviews=1)

    async def flow() -> tuple[Any, bool, Any]:
        await sess.start()
        (repo / "Verify.java").write_text("changed\n")
        first = await sess.review("agent")
        (repo / "Verify.java").write_text("changed again\n")
        return first, await sess.needs_review(), await sess.review("agent")

    first, needs, capped = run(flow())
    assert first[1] == "changes" and needs is False
    assert capped[1] is None and "limit (1)" in capped[0]
    assert len(seen) == 1


def test_reviews_see_the_developer_answers(repo: Path) -> None:
    from inspect_ai.util import store

    sess, seen = session(repo, ["VERDICT: CHANGES\n1. x", "VERDICT: APPROVE"])
    store().set(
        constants.STORE_DEVELOPER,
        [
            {"question": "Allow DER padding?", "answer": "No, reject it.", "answered": True},
            {"question": "Spare?", "answer": "I'm out of time.", "answered": False},
        ],
    )

    async def flow() -> None:
        await sess.start()
        (repo / "Verify.java").write_text("changed\n")
        await sess.review("agent")
        log = store().get(constants.STORE_DEVELOPER)
        log.append({"question": "Max length?", "answer": "72 bytes.", "answered": True})
        store().set(constants.STORE_DEVELOPER, log)
        (repo / "Verify.java").write_text("changed again\n")
        await sess.review("agent")

    run(flow())
    first, follow = seen[0][1].text, seen[1][1].text
    assert "<developer_answers>" in first
    assert "Q: Allow DER padding?\nA: No, reject it." in first
    assert "Spare?" not in first and "Max length?" not in first
    assert "Q: Max length?\nA: 72 bytes." in follow and "Allow DER padding?" in follow
    assert [e["developer_answers"] for e in sess.reviews()] == [1, 2]


def test_no_developer_answers_no_block(repo: Path) -> None:
    sess, seen = session(repo, ["VERDICT: APPROVE"])

    async def flow() -> None:
        await sess.start()
        (repo / "Verify.java").write_text("changed\n")
        await sess.review("agent")

    run(flow())
    assert "<developer_answers>" not in seen[0][1].text


def test_developer_answers_keep_the_latest_within_the_limit() -> None:
    entries = [{"question": f"q{i}", "answer": "a" * 40, "answered": True} for i in range(5)]
    text = review.developer_answers(entries, limit=120)
    assert "q4" in text and "q3" in text and "q2" not in text and "q0" not in text


def test_long_diffs_are_cut(repo: Path) -> None:
    sess, seen = session(repo, ["VERDICT: APPROVE"], max_diff_chars=1000)

    async def flow() -> None:
        await sess.start()
        (repo / "Big.java").write_text("x" * 5000 + "\n")
        await sess.review("agent")

    run(flow())
    assert "cut at the size limit" in seen[0][1].text
    assert sess.log()[0]["truncated"] is True


def test_no_repository_means_no_reviews(tmp_path: Path) -> None:
    model, seen = reviewer_model([])
    sess = review.ReviewSession(
        reviewer=Reviewer(model="r"),
        model=model,
        ticket=TICKET,
        workspace=str(tmp_path),
        sbox=LocalSandbox(),  # type: ignore[arg-type]
        review_dir=str(tmp_path / "review"),
        git_dirs=(str(tmp_path / "nope"),),
    )

    async def flow() -> tuple[bool, Any]:
        await sess.start()
        return await sess.needs_review(), await sess.review("agent")

    needs, answer = run(flow())
    assert needs is False and answer[1] is None and "unavailable" in answer[0]
    assert seen == []


def test_hook_reviews_unreviewed_code_and_continues_the_agent(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sess, seen = session(repo, ["VERDICT: CHANGES\n1. Add a test.", "VERDICT: APPROVE"])
    prompts: list[str] = []

    def fake_as_solver(agent: Any) -> Any:
        async def solve(state: TaskState, generate: Any) -> TaskState:
            prompts.append(state.messages[-1].text)
            (repo / f"Change{len(prompts)}.java").write_text(f"class C{len(prompts)} {{}}\n")
            state.messages.append(ChatMessageAssistant(content="done"))
            return state

        return solve

    monkeypatch.setattr(opencode, "as_solver", fake_as_solver)
    state = TaskState(
        model=get_model("mockllm/model").name,  # type: ignore[arg-type]
        sample_id="s",
        epoch=1,
        input=TICKET,
        messages=[],
    )
    state.messages.append(ChatMessageAssistant(content="first run done"))

    async def flow() -> TaskState:
        await sess.start()
        (repo / "Verify.java").write_text("first run\n")
        return await opencode.review_hook(state, None, sess, None)  # type: ignore[arg-type]

    run(flow())
    assert len(prompts) == 1 and "Add a test." in prompts[0]
    assert [e["trigger"] for e in sess.reviews()] == ["hook", "hook"]
    assert [e["verdict"] for e in sess.reviews()] == ["changes", "approve"]
    assert len(seen) == 2


def test_hook_does_nothing_when_the_agent_got_an_approval(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sess, seen = session(repo, ["VERDICT: APPROVE"])
    monkeypatch.setattr(opencode, "as_solver", lambda agent: pytest.fail("agent rerun"))
    state = TaskState(
        model=get_model("mockllm/model").name,  # type: ignore[arg-type]
        sample_id="s",
        epoch=1,
        input=TICKET,
        messages=[],
    )

    async def flow() -> None:
        await sess.start()
        (repo / "Verify.java").write_text("fixed\n")
        await sess.review("agent", "fixed")
        await opencode.review_hook(state, None, sess, None)  # type: ignore[arg-type]

    run(flow())
    assert len(seen) == 1


# --------------------------------------------------------------------------- config


def test_reviewer_needs_opencode() -> None:
    with pytest.raises(ValueError, match="reviewer is only supported for agent: opencode"):
        HarnessProfile.model_validate(
            {"name": "h", "agent": "claude_code", "reviewer": {"model": "claude-sonnet-cli"}}
        )


def _run(pairs: list[dict[str, str]], **fields: Any) -> RunConfig:
    return RunConfig.model_validate(
        {
            "name": "unit",
            "pairs": pairs,
            "environments": ["docker-ubuntu-repo"],
            "suites": [{"name": "repo"}],
            **fields,
        }
    )


def test_matrix_resolves_the_reviewer_model() -> None:
    profiles = load_profiles(CONFIG)
    (cell,) = expand_matrix(
        _run([{"model": "gateway-qwen", "harness": "opencode-claude-reviews-none"}]), profiles
    )
    assert cell.harness.mode == "claude-reviews"
    assert cell.reviewer_model is not None and cell.reviewer_model.name == "claude-sonnet-cli"
    assert cell.uses_subscription and not cell.subscription
    meta = cell.metadata()["agenteval"]
    assert meta["reviewer_model"]["inspect_model"] == "claude-cli/claude-sonnet-5-5"


def test_reviewer_must_not_serve_an_agent_or_the_developer() -> None:
    profiles = load_profiles(CONFIG)
    harness = profiles.harnesses["opencode-claude-reviews-none"]
    assert harness.reviewer is not None
    profiles.harnesses["opencode-claude-reviews-none"] = harness.model_copy(
        update={"reviewer": Reviewer(model="gateway-qwen")}
    )
    with pytest.raises(ConfigError, match="reviewer model .* also serves an agent"):
        expand_matrix(
            _run([{"model": "gateway-qwen", "harness": "opencode-claude-reviews-none"}]), profiles
        )
    profiles.harnesses["opencode-claude-reviews-none"] = harness
    with pytest.raises(ConfigError, match="also serves as a reviewer"):
        expand_matrix(
            _run(
                [{"model": "gateway-qwen", "harness": "opencode-claude-reviews-none"}],
                developer_model="claude-sonnet-cli",
            ),
            profiles,
        )


def test_wave1_o4_run_file_plans() -> None:
    profiles = load_profiles(CONFIG)
    run_config = load_run(CONFIG / "runs" / "wave1-sub-final-claude-reviews.yaml")
    (cell,) = expand_matrix(run_config, profiles)
    assert cell.harness.name == "opencode-claude-reviews-none" and cell.reviewer_model is not None


# --------------------------------------------------------------------------- report

SONNET_CLI = "claude-cli/claude-sonnet-5-5"
QWEN = "openai-api/gateway/qwen/qwen3.8-27b"


def test_report_prices_the_reviewer_on_its_own_line() -> None:
    roles = _roles(QWEN, None, {}, {}, "claude-cli/claude-haiku-5-5", SONNET_CLI)
    assert roles == {
        "claude-cli/claude-haiku-5-5": "developer",
        SONNET_CLI: "reviewer",
        QWEN: "orchestrator",
    }
    info = ConfigInfo(
        key="k",
        label="l",
        model="m",
        harness="h",
        environment="e",
        pricing={"input": 0.1},
        reviewer_pricing={"input": 2.0},
        roles=roles,
        price_scenarios={"cheap": {"input": 0.05}},
    )
    assert info.prices() == {SONNET_CLI: {"input": 2.0}, QWEN: {"input": 0.1}}
    assert info.scenario_rates("cheap") == {QWEN: {"input": 0.05}}


def event(model: str, calls: list[ToolCall] | None = None, input_tokens: int = 0) -> ModelEvent:
    return ModelEvent(
        model=model,
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput(
            model=model,
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(content="", tool_calls=calls),
                    stop_reason="stop",
                )
            ],
            usage=ModelUsage(input_tokens=input_tokens, output_tokens=10, total_tokens=10),
        ),
    )


def test_reviews_are_counted_and_not_the_agent() -> None:
    roles = {QWEN: "orchestrator", SONNET_CLI: "reviewer"}
    call = ToolCall(id="1", function="reviewer_request_review", arguments={"summary": "s"})
    events = [
        event(QWEN, [call], input_tokens=100),
        event(SONNET_CLI, input_tokens=90_000),
        event(SONNET_CLI, input_tokens=5_000),
    ]
    m = orchestration_metrics(events, roles, None)
    assert (m.reviews, m.review_requests) == (2, 1)
    assert m.orchestrator_input_tokens == 100
    assert compliance("claude-reviews", m) == ("pass", [], [])
    m.reviews = 0
    assert compliance("claude-reviews", m) == ("fail", ["reviews >= 1"], [])
    assert "claude-reviews" in COMPLIANCE_RULES and "claude-reviews" in MODES


def test_instructions_and_bridge() -> None:
    assert review.review_bridge(None) == []
    model, _ = reviewer_model([])
    sess = review.ReviewSession(
        reviewer=Reviewer(model="r"), model=model, ticket="t", workspace="/w"
    )
    (spec,) = review.review_bridge(sess)
    assert spec.name == review.SERVER_NAME and len(spec.tools) == 1
    assert "request_review" in review.INSTRUCTIONS
    assert constants.STORE_REVIEW == "agenteval:review"
