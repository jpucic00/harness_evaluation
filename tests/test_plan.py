"""Plan warnings (``agenteval.run.plan.plan_warnings``)."""

from __future__ import annotations

from agenteval.config import (
    EnvironmentProfile,
    HarnessProfile,
    Limits,
    MatrixCell,
    ModelProfile,
    Pricing,
    SuiteSelection,
)
from agenteval.run.plan import plan_warnings

PRICED = ModelProfile(name="priced", inspect_model="mockllm/a", pricing=Pricing(input=1, output=2))
WORKER = ModelProfile(name="unpriced-worker", inspect_model="mockllm/b")
DEVELOPER = ModelProfile(name="unpriced-developer", inspect_model="mockllm/c")
HARNESS = HarnessProfile.model_validate(
    {
        "name": "claude-code-qwen-codes-steps-none",
        "agent": "claude_code",
        "mode": "qwen-codes-steps",
        "skill": "qwen-codes-steps",
        "subagents": {"runner": "opencode", "model": "unpriced-worker"},
    }
)


def cell(
    cost_limit: float | None,
    *,
    model: ModelProfile = PRICED,
    worker: ModelProfile | None = None,
    developer: ModelProfile | None = None,
) -> MatrixCell:
    return MatrixCell(
        run="r",
        suite=SuiteSelection(name="repo"),
        model=model,
        harness=HARNESS,
        environment=EnvironmentProfile(name="docker-ubuntu", provider="docker"),
        limits=Limits(time_limit=None, cost_limit=cost_limit),
        subagent_model=worker,
        developer_model=developer,
    )


def test_cost_limit_with_an_unpriced_model_warns() -> None:
    (warning,) = plan_warnings([cell(5, worker=WORKER, developer=DEVELOPER)])
    assert "cost_limit $5" in warning
    assert "no pricing for unpriced-worker, unpriced-developer" in warning
    (warning,) = plan_warnings([cell(5, model=WORKER, worker=WORKER)])
    assert "no pricing for unpriced-worker, so" in warning  # named once


def test_no_warning_without_a_cost_limit_or_when_all_are_priced() -> None:
    assert plan_warnings([cell(None, worker=WORKER, developer=DEVELOPER)]) == []
    assert plan_warnings([cell(5, worker=PRICED, developer=PRICED)]) == []
