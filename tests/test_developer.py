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
