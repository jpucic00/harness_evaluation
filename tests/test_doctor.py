"""``agenteval doctor`` env var checks for a run's models."""

from __future__ import annotations

import pytest

from agenteval import doctor as host_doctor
from agenteval.config import (
    EnvironmentProfile,
    HarnessProfile,
    Limits,
    MatrixCell,
    ModelProfile,
    SuiteSelection,
)

AGENT = ModelProfile(name="agent", inspect_model="mockllm/a", required_env=["AGENTEVAL_T_AGENT"])
DEVELOPER = ModelProfile(
    name="developer", inspect_model="mockllm/d", required_env=["AGENTEVAL_T_DEVELOPER"]
)


def test_run_checks_cover_the_developer_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_doctor, "load_dotenv_file", lambda: None)
    monkeypatch.setenv("AGENTEVAL_T_AGENT", "x")
    monkeypatch.delenv("AGENTEVAL_T_DEVELOPER", raising=False)
    cell = MatrixCell(
        run="r",
        suite=SuiteSelection(name="repo"),
        model=AGENT,
        harness=HarnessProfile(name="claude-code-solo-none", agent="claude_code"),
        environment=EnvironmentProfile(name="docker-ubuntu", provider="docker"),
        limits=Limits(),
        developer_model=DEVELOPER,
    )
    models = host_doctor._run_models([cell])
    assert [m.name for m in models] == ["agent", "developer"]
    checks = {c.name: c for c in host_doctor._env_var_checks(models, "fail")}
    assert checks["env var AGENTEVAL_T_AGENT"].status == "ok"
    developer = checks["env var AGENTEVAL_T_DEVELOPER"]
    assert developer.status == "fail" and developer.detail == "not set (model developer)"
