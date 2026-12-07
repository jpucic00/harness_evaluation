"""The simulated developer behind ``ask_developer`` (ticket prompts) and its report roles."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from inspect_ai.model import ChatMessage, ChatMessageSystem, ModelOutput, get_model
from inspect_ai.solver import TaskState
from inspect_ai.util._store import Store, init_subtask_store

from agenteval import constants, developer
from agenteval.config import (
    EnvironmentProfile,
    HarnessProfile,
    Limits,
    MatrixCell,
    ModelProfile,
    SuiteSelection,
)
from agenteval.report.records import ConfigInfo, _roles

SPEC = "## Problem\n\nSignatures of the wrong length must return false, not throw."


@pytest.fixture(autouse=True)
def fresh_store() -> None:
    init_subtask_store(Store())


def recording_model(answers: list[str]) -> tuple[Any, list[list[ChatMessage]]]:
    seen: list[list[ChatMessage]] = []
    model = get_model(
        "mockllm/developer",
        custom_outputs=[ModelOutput.from_content("mockllm/developer", a) for a in answers],
    )
    generate = model.generate

    async def spy(messages: list[ChatMessage], *args: Any, **kwargs: Any) -> ModelOutput:
        seen.append(list(messages))
        return await generate(messages, *args, **kwargs)

    model.generate = spy  # type: ignore[method-assign]
    return model, seen


def ask(tool: Any, question: str) -> str:
    return str(asyncio.run(tool(question=question)))


def test_answers_from_the_spec_and_remembers_the_conversation() -> None:
    model, seen = recording_model(["Return false.", "Yes, all providers."])
    tool = developer.ask_developer(SPEC, model)
    assert ask(tool, " Throw or return false? ") == "Return false."
    assert ask(tool, "Every provider?") == "Yes, all providers."
    system = seen[0][0]
    assert isinstance(system, ChatMessageSystem) and SPEC in system.text
    assert [m.text for m in seen[1][1:]] == [
        "Throw or return false?",
        "Return false.",
        "Every provider?",
    ]
    assert developer.developer_log() == [
        {"question": "Throw or return false?", "answer": "Return false.", "answered": True},
        {"question": "Every provider?", "answer": "Yes, all providers.", "answered": True},
    ]


def test_blank_questions_are_not_sent_and_the_cap_ends_answers() -> None:
    model, seen = recording_model(["One."])
    tool = developer.ask_developer(SPEC, model, max_questions=1)
    assert ask(tool, "  ") == "Please ask a specific question."
    assert ask(tool, "First?") == "One."
    assert "use your best judgement" in ask(tool, "Second?")
    assert len(seen) == 1
    assert [e["answered"] for e in developer.developer_log()] == [True, False]


def cell(developer_model: ModelProfile | None) -> MatrixCell:
    return MatrixCell(
        run="unit",
        suite=SuiteSelection(name="repo"),
        model=ModelProfile(name="mock", inspect_model="mockllm/model"),
        harness=HarnessProfile.model_validate({"name": "h", "agent": "claude_code"}),
        environment=EnvironmentProfile.model_validate({"name": "e", "provider": "docker"}),
        limits=Limits(),
        developer_model=developer_model,
    )


def state(metadata: dict[str, object]) -> TaskState:
    return TaskState(
        model=get_model("mockllm/model").name,  # type: ignore[arg-type]
        sample_id="s",
        epoch=1,
        input="ticket",
        messages=[],
        metadata=metadata,
    )


def test_bridge_only_for_ticket_samples() -> None:
    dev = ModelProfile(name="dev", inspect_model="mockllm/developer")
    assert developer.developer_bridge(cell(dev), state({})) == []
    (spec,) = developer.developer_bridge(
        cell(dev), state({constants.METADATA_DEVELOPER_SPEC: SPEC})
    )
    assert spec.name == developer.SERVER_NAME
    assert len(spec.tools) == 1
    with pytest.raises(ValueError, match="needs the run's developer_model"):
        developer.developer_bridge(cell(None), state({constants.METADATA_DEVELOPER_SPEC: SPEC}))


def test_report_prices_the_developer_on_its_own_line() -> None:
    roles = _roles("anthropic/claude-sonnet-5-5", None, {}, {}, "anthropic/claude-haiku-5-5")
    assert roles == {
        "anthropic/claude-haiku-5-5": "developer",
        "anthropic/claude-sonnet-5-5": "orchestrator",
    }
    info = ConfigInfo(
        key="k",
        label="l",
        model="m",
        harness="h",
        environment="e",
        pricing={"input": 2.0},
        developer_pricing={"input": 0.1},
        roles=roles,
        price_scenarios={"cheap": {"input": 1.0}},
    )
    assert info.prices() == {
        "anthropic/claude-haiku-5-5": {"input": 0.1},
        "anthropic/claude-sonnet-5-5": {"input": 2.0},
    }
    assert info.scenario_rates("cheap") == {"anthropic/claude-sonnet-5-5": {"input": 1.0}}


def test_parallel_questions_are_answered_one_at_a_time() -> None:
    model, _ = recording_model(["A.", "B."])
    tool = developer.ask_developer(SPEC, model, max_questions=2)

    async def both() -> list[object]:
        return list(
            await asyncio.gather(
                tool(question="One?"), tool(question="Two?"), tool(question="Three?")
            )
        )

    answers = asyncio.run(both())
    assert answers[:2] == ["A.", "B."] and "best judgement" in str(answers[2])
    assert len(developer.developer_log()) == 3


def test_claude_cli_developer_runs_in_the_sandbox_of_a_subscription_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[ModelProfile] = []
    monkeypatch.setattr(developer, "build_model", lambda p: built.append(p) or p)
    dev = ModelProfile(name="dev", inspect_model="claude-cli/claude-haiku-5-5")
    sub = cell(dev).model_copy(
        update={
            "model": ModelProfile.model_validate(
                {
                    "name": "s",
                    "inspect_model": "subscription/claude-sonnet-5-5",
                    "access": "subscription",
                    "agent_models": {"claude_code": "claude-sonnet-5-5"},
                }
            )
        }
    )
    developer.developer_model(sub)
    developer.developer_model(cell(dev))
    assert built[0].model_args == {"in_sandbox": True}
    assert built[1].model_args == {}


def test_developer_errors_reach_the_agent_but_plan_limits_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agenteval.providers.claude_cli import ClaudeCliError

    model, _ = recording_model([])

    async def fail(*args: Any, **kwargs: Any) -> ModelOutput:
        raise ClaudeCliError(kind, "boom")

    model.generate = fail
    tool = developer.ask_developer(SPEC, model)
    kind = "error"
    assert "best judgement" in ask(tool, "Q?")
    kind = "rate_limited"
    with pytest.raises(ClaudeCliError):
        ask(tool, "Q?")


def test_sandbox_developer_keeps_the_notes_off_the_command_line() -> None:
    from agenteval.harnesses import claude_code_subscription as sub
    from agenteval.providers import claude_cli

    args = claude_cli.claude_command("claude-haiku-5-5", claude_cli.SANDBOX_SYSTEM_PROMPT)
    assert SPEC not in " ".join(args)
    assert claude_cli.sandbox_prompt(SPEC, "Q?").startswith(f"<instructions>\n{SPEC}")
    deny = sub.managed_settings()
    for tool in ("Read", "Grep", "Glob"):
        assert f"{tool}(/{constants.DEVELOPER_DIR}/**)" in deny
    script = sub.developer_dir_script(create=True)
    assert f"install -d -m 0700 -o {constants.CLAUDE_USER}" in script
    assert constants.DEVELOPER_TOKEN_FILE in sub.developer_dir_script(create=False)


def test_doctor_needs_no_host_claude_for_the_in_sandbox_developer() -> None:
    from pathlib import Path

    from agenteval.config import expand_matrix, load_profiles, load_run
    from agenteval.doctor import _sandbox_only_cli

    config = Path(__file__).resolve().parents[1] / "config"
    profiles = load_profiles(config)
    cells = expand_matrix(load_run(config / "runs" / "wave1-sub-final.yaml"), profiles)
    assert _sandbox_only_cli(cells) == {"claude-haiku-subscription", "claude-sonnet-cli"}
    final_review = next(c for c in cells if c.harness.name == "opencode-claude-reviews-none")
    assert final_review.claude_in_sandbox and not final_review.subscription
    solo = next(c for c in cells if c.harness.name == "opencode-solo-none")
    assert not solo.claude_in_sandbox
    assert solo.developer_model is not None and solo.developer_model.name == "gateway-qwen"
    run = load_run(config / "runs" / "wave1-sub-final-claude-reviews.yaml")
    (review,) = expand_matrix(run, profiles)
    assert _sandbox_only_cli([review]) == {"claude-haiku-subscription", "claude-sonnet-cli"}
    assert review.claude_in_sandbox and not review.subscription
    # its container runs the Haiku developer too; qwen-solo keeps the gateway developer
    assert review.developer_model is not None
    assert review.developer_model.name == "claude-haiku-subscription"


def test_reviewer_runs_on_the_sandbox_claude_of_its_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path

    from agenteval.config import expand_matrix, load_profiles, load_run

    built: list[ModelProfile] = []
    monkeypatch.setattr(developer, "build_model", lambda p: built.append(p) or p)
    config = Path(__file__).resolve().parents[1] / "config"
    run = load_run(config / "runs" / "wave1-sub-final-claude-reviews.yaml")
    (review,) = expand_matrix(run, load_profiles(config))
    assert review.reviewer_model is not None
    developer.helper_model(review, review.reviewer_model)
    assert built[-1].model_args.get("in_sandbox") is True


def test_developer_calls_are_tagged_and_left_out_of_usage() -> None:
    from inspect_ai.model import ModelUsage

    from agenteval.report.economics import split_usage

    model = get_model("mockllm/developer")
    tagged = developer.as_developer(model)
    assert tagged.role == "developer" and model.role is None
    usage = ModelUsage(input_tokens=100, output_tokens=10, total_tokens=110)
    dev = ModelUsage(input_tokens=30, output_tokens=5, total_tokens=35)
    agent, scoring = split_usage({"m": usage}, {"developer": dev})
    assert (agent.input, agent.output) == (70, 5)
    assert scoring.total == 0
