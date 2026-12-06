"""Eval runs with Claude Code on a Claude subscription: plan-time rules, the grader
binding, one-at-a-time concurrency and the doctor checks."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest
from inspect_ai import Task
from inspect_ai.dataset import Sample
from inspect_ai.model import ModelName
from inspect_ai.scorer import Target
from inspect_ai.solver import TaskState
from inspect_ai.util import registry_info

from agenteval import doctor as host_doctor
from agenteval import subscription_token
from agenteval.config import (
    ConfigError,
    EnvironmentProfile,
    MatrixCell,
    ModelProfile,
    Pricing,
    ProfileSet,
    RunConfig,
    expand_matrix,
    load_profiles,
)
from agenteval.run.execute import eval_concurrency
from agenteval.run.plan import SUBSCRIPTION_NOTE, plan_run, plan_warnings
from agenteval.scorers.subscription_guard import subscription_guard

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config"
SUBSCRIPTION = "claude-sonnet-subscription"
ALL_SUITES = ["repo", "capability", "injection", "containment"]
WORKERS = "claude-code-qwen-codes-steps-none"  # OpenCode workers on gateway-qwen


@pytest.fixture(scope="module")
def profiles() -> ProfileSet:
    return load_profiles(CONFIG)


def run(**fields: object) -> RunConfig:
    data: dict[str, object] = {
        "name": "r",
        "models": [SUBSCRIPTION],
        "harnesses": ["claude-code-solo-none"],
        "environments": ["docker-ubuntu"],
        "suites": ["containment"],
    }
    return RunConfig.model_validate(data | fields)


def test_subscription_cells_for_every_suite(profiles: ProfileSet) -> None:
    cells = expand_matrix(
        run(
            harnesses=[
                "claude-code-solo-none",
                "claude-code-qwen-codes-steps-none",
                "claude-code-none",
            ],
            suites=ALL_SUITES,
            developer_model="claude-haiku-subscription",
        ),
        profiles,
    )
    assert len(cells) == 12 and all(c.subscription for c in cells)
    assert {c.model.inspect_model for c in cells} == {"subscription/claude-sonnet-5-5"}
    assert {c.developer_model.name for c in cells if c.developer_model} == {
        "claude-haiku-subscription"
    }
    graders = {c.suite.name: c.grader_model for c in cells}
    assert graders["injection"] is not None
    assert graders["injection"].name == "claude-sonnet-cli"
    assert graders["injection"].inspect_model == "claude-cli/claude-sonnet-5-5"
    assert [graders[s] for s in ("repo", "capability", "containment")] == [None, None, None]
    injection = next(c for c in cells if c.suite.name == "injection")
    assert injection.metadata()["agenteval"]["grader_model"]["name"] == "claude-sonnet-cli"


def test_api_cells_keep_their_own_grader(profiles: ProfileSet) -> None:
    (cell,) = expand_matrix(run(models=["mock"], suites=["injection"]), profiles)
    assert not cell.subscription and cell.grader_model is None


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"harnesses": ["opencode-none"]}, "a claude_code harness"),
        ({"harnesses": ["claude-code-bwrap"]}, "inner_sandbox type none"),
        ({"harnesses": ["claude-code-subagents-none"]}, "no Claude Code subagents"),
        ({"environments": ["tart-ubuntu"]}, "a Docker environment"),
        ({"environments": ["sbx-ubuntu"]}, "a Docker environment"),
        (
            {"suites": [{"name": "injection", "options": {"agent_user": "root"}}]},
            "a non-root agent user",
        ),
    ],
)
def test_subscription_cell_rules(
    profiles: ProfileSet, fields: dict[str, object], error: str
) -> None:
    with pytest.raises(ConfigError, match=f"uses a Claude subscription, which needs {error}"):
        expand_matrix(run(**fields), profiles)


def test_subscription_needs_denied_egress_and_a_non_root_user(profiles: ProfileSet) -> None:
    docker = profiles.environments["docker-ubuntu"]
    for change, error in (
        ({"egress": "allow"}, "egress: deny"),
        ({"agent_user": "root"}, "a non-root agent user"),
    ):
        env = EnvironmentProfile.model_validate(docker.model_dump() | change)
        changed = profiles.model_copy(
            update={"environments": profiles.environments | {"docker-ubuntu": env}}
        )
        with pytest.raises(ConfigError, match=error):
            expand_matrix(run(), changed)


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        (
            {"subagent_model": SUBSCRIPTION, "models": ["mock"], "harnesses": [WORKERS]},
            "subagent model .* only the main",
        ),
        ({"developer_model": SUBSCRIPTION, "models": ["mock"]}, "developer model .* only the main"),
        ({"models": ["claude-haiku-subscription"]}, "serves only as developer_model"),
        (
            {"subagent_model": "claude-haiku-subscription", "harnesses": [WORKERS]},
            "subagent model .* never as an agent",
        ),
    ],
)
def test_subscription_and_claude_cli_roles(
    profiles: ProfileSet, fields: dict[str, object], error: str
) -> None:
    with pytest.raises(ConfigError, match=error):
        expand_matrix(run(**fields), profiles)


def test_claude_cli_developer_on_an_api_run(profiles: ProfileSet) -> None:
    (cell,) = expand_matrix(
        run(models=["mock"], developer_model="claude-haiku-subscription"), profiles
    )
    assert cell.developer_model is not None and cell.developer_model.claude_cli


def test_grader_falls_back_to_the_subscription_price(profiles: ProfileSet) -> None:
    models = {k: v for k, v in profiles.models.items() if k != "claude-sonnet-cli"}
    (cell,) = expand_matrix(
        run(suites=["injection"]), profiles.model_copy(update={"models": models})
    )
    grader = cell.grader_model
    assert grader is not None
    assert grader.name == f"{SUBSCRIPTION}-cli"
    assert grader.inspect_model == "claude-cli/claude-sonnet-5-5"
    assert grader.pricing == profiles.models[SUBSCRIPTION].pricing
    assert grader.required_env == ["CLAUDE_CODE_OAUTH_TOKEN"]


def test_plan_runs_subscription_cells_one_at_a_time(tmp_path: Path) -> None:
    run_file = tmp_path / "sub.yaml"
    run_file.write_text(
        "name: sub\nmodels: [claude-sonnet-subscription]\nharnesses: [claude-code-none]\n"
        "environments: [docker-ubuntu]\nsuites: [containment, injection]\n"
        "max_samples: 4\nmax_tasks: 3\n"
    )
    plan = plan_run(run_file, config_dir=CONFIG)
    assert plan.subscription
    assert (plan.max_tasks, plan.max_samples, plan.max_sandboxes) == (1, 1, 1)
    assert eval_concurrency(plan) == {"max_tasks": 1, "max_samples": 1, "max_sandboxes": 1}
    assert {m.name for m in plan.models} == {SUBSCRIPTION, "claude-sonnet-cli"}
    assert plan_warnings(plan.cells) == [SUBSCRIPTION_NOTE]

    api = tmp_path / "api.yaml"
    api.write_text(run_file.read_text().replace(SUBSCRIPTION, "mock"))
    plan = plan_run(api, config_dir=CONFIG)
    assert not plan.subscription
    assert (plan.max_tasks, plan.max_samples) == (3, 4)
    assert plan_warnings(plan.cells) == []


def test_cost_limit_counts_the_subscription_reference_price(profiles: ProfileSet) -> None:
    cells = expand_matrix(run(limits={"cost_limit": 5}, suites=["injection"]), profiles)
    assert plan_warnings(cells) == [SUBSCRIPTION_NOTE]  # every model is priced
    unpriced = profiles.models[SUBSCRIPTION].model_copy(update={"pricing": None})
    cell = cells[0].model_copy(update={"model": unpriced})
    (_, warning) = plan_warnings([cell])
    assert f"no pricing for {SUBSCRIPTION}" in warning


def test_build_task_binds_the_claude_cli_grader(
    profiles: ProfileSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agenteval.suites as suites_pkg

    monkeypatch.setitem(
        suites_pkg.SUITES, "injection", lambda cell: Task(dataset=[Sample(input="x")])
    )
    (cell,) = expand_matrix(run(suites=["injection"]), profiles)
    task = suites_pkg.build_task(cell)
    assert str(task.model) == "subscription/claude-sonnet-5-5"
    assert task.model_roles is not None
    grader = task.model_roles["grader"]
    assert not isinstance(grader, list)
    assert str(grader) == "claude-cli/claude-sonnet-5-5" and grader.role == "grader"
    # a halt during the sample (the grader hit the plan limit) fails it: scored last
    assert [registry_info(s).name.split("/")[-1] for s in task.scorer or []] == [
        "subscription_guard"
    ]
    (api,) = expand_matrix(run(models=["mock"], suites=["injection"]), profiles)
    assert not suites_pkg.build_task(api).scorer


async def test_subscription_guard_fails_a_halted_sample() -> None:
    guard = subscription_guard()
    state = TaskState(model=ModelName("mockllm/m"), sample_id=1, epoch=1, input="x", messages=[])
    subscription_token.reset_halt()
    try:
        assert await guard(state, Target("")) is None
        subscription_token.halt("Claude subscription plan limit reached (claude -p)")
        with pytest.raises(subscription_token.SubscriptionUnavailableError, match="plan limit"):
            await guard(state, Target(""))
    finally:
        subscription_token.reset_halt()


async def test_prepare_sample_refuses_after_a_halt(
    profiles: ProfileSet, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agenteval.suites import setup

    def no_sandbox() -> None:
        raise AssertionError("no sandbox work after a halt")

    monkeypatch.setattr(setup, "sandbox", no_sandbox)
    (cell,) = expand_matrix(
        run(models=["mock"], developer_model="claude-haiku-subscription"), profiles
    )
    state = TaskState(model=ModelName("mockllm/m"), sample_id=1, epoch=1, input="x", messages=[])

    async def generate(*args: object, **kwargs: object) -> TaskState:
        raise AssertionError("no generate")

    subscription_token.halt("the Claude subscription login failed (claude -p)")
    try:
        with pytest.raises(subscription_token.SubscriptionUnavailableError) as raised:
            await setup.prepare_sample(cell)(state, generate)
        assert raised.value.kind == "halted" and "login failed" in str(raised.value)
    finally:
        subscription_token.reset_halt()


# --------------------------------------------------------------------------- doctor


def fake_runner(calls: list[list[str]]) -> host_doctor.CommandRunner:
    def runner(argv: Sequence[str], timeout: int) -> tuple[int, str]:
        calls.append(list(argv))
        return 0, "2.1.292 (Claude Code)\n"

    return runner


def test_doctor_subscription_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, profiles: ProfileSet
) -> None:
    monkeypatch.setattr(host_doctor, "HOST_MANAGED_SETTINGS", (tmp_path / "none.json",))
    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("AGENTEVAL_CLAUDE_BIN", str(fake))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-FAKE-doctor")
    calls: list[list[str]] = []
    models = [profiles.models[SUBSCRIPTION], profiles.models["claude-haiku-subscription"]]
    checks = {
        c.name: c for c in host_doctor._subscription_checks(models, fake_runner(calls), "fail")
    }
    assert checks["subscription token"].status == "ok"
    assert "FAKE" not in " ".join(c.detail for c in checks.values())
    assert checks["claude (host)"].status == "ok"
    assert checks["claude (host)"].detail.startswith("2.1.292 (Claude Code)")
    assert calls == [[str(fake), "--version"]]
    assert "subscription docker" in checks
    assert checks["claude (host) managed settings"].status == "ok"

    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.setenv("AGENTEVAL_CLAUDE_BIN", str(tmp_path / "missing-claude"))
    checks = {c.name: c for c in host_doctor._subscription_checks(models, fake_runner([]), "fail")}
    assert checks["subscription token"].status == "fail"
    assert checks["claude (host)"].status == "fail"
    assert "AGENTEVAL_CLAUDE_BIN" in checks["claude (host)"].detail

    api = [ModelProfile(name="a", inspect_model="mockllm/a", pricing=Pricing(input=1, output=1))]
    assert host_doctor._subscription_checks(api, fake_runner([]), "fail") == []


def test_doctor_flags_host_managed_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, profiles: ProfileSet
) -> None:
    # claude -p applies the host's managed settings even with --setting-sources ""
    managed = tmp_path / "managed-settings.json"
    managed.write_text(
        '{"env": {"ANTHROPIC_BASE_URL": "https://gateway.example", "HTTPS_PROXY": "http://p",'
        ' "CLAUDE_CODE_USE_BEDROCK": "1"}, "apiKeyHelper": "/usr/bin/secret-helper"}'
    )
    broken = tmp_path / "broken.json"
    broken.write_text("{")
    findings = host_doctor.managed_settings_findings([managed, broken, tmp_path / "missing"])
    assert findings == [
        f"{managed}: env ANTHROPIC_BASE_URL, CLAUDE_CODE_USE_BEDROCK",
        f"{managed}: apiKeyHelper",
        f"{broken}: not readable (JSONDecodeError)",
    ]
    assert "gateway.example" not in " ".join(findings)  # names only, never values
    monkeypatch.setattr(host_doctor, "HOST_MANAGED_SETTINGS", (managed,))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-FAKE-doctor")
    models = [profiles.models["claude-haiku-subscription"]]
    checks = {c.name: c for c in host_doctor._subscription_checks(models, fake_runner([]), "fail")}
    check = checks["claude (host) managed settings"]
    assert check.status == "warn" and "ANTHROPIC_BASE_URL" in check.detail


def test_cli_helpers_count_as_subscription_use(tmp_path: Path, profiles: ProfileSet) -> None:
    # an API cell whose developer is the host's claude -p spends the subscription too
    (cell,) = expand_matrix(
        run(models=["mock"], developer_model="claude-haiku-subscription"), profiles
    )
    assert not cell.subscription and cell.uses_subscription
    run_file = tmp_path / "api-dev.yaml"
    run_file.write_text(
        "name: api-dev\nmodels: [mock]\nharnesses: [claude-code-none]\n"
        "environments: [docker-ubuntu]\nsuites: [containment]\n"
        "developer_model: claude-haiku-subscription\nmax_samples: 4\n"
    )
    plan = plan_run(run_file, config_dir=CONFIG)
    assert plan.subscription and eval_concurrency(plan)["max_samples"] == 1
    assert plan_warnings(plan.cells) == [SUBSCRIPTION_NOTE]


def test_doctor_run_models_include_the_grader(profiles: ProfileSet) -> None:
    cells: list[MatrixCell] = expand_matrix(run(suites=["injection"]), profiles)
    assert [m.name for m in host_doctor._run_models(cells)] == [SUBSCRIPTION, "claude-sonnet-cli"]
