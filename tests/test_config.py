"""Profile schema: templates, JSON Schema files, and settings rejected for having no effect."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from agenteval.config import (
    DEFAULT_AGENT_MODELS,
    SCHEMA_KINDS,
    CapabilityOptions,
    ConfigError,
    DockerSettings,
    EnvironmentProfile,
    HarnessProfile,
    InjectionOptions,
    InnerSandbox,
    ModelProfile,
    RepoOptions,
    RunConfig,
    SbxSettings,
    Subagents,
    SuiteSelection,
    TartSettings,
    _read_yaml,
    config_schema,
    expand_matrix,
    load_profiles,
    load_run,
    size_mb,
)
from agenteval.profiles import run_files
from agenteval.run import plan as run_plan
from agenteval.run.plan import resolve_run_file
from agenteval.suites.repo import cell_repo_tasks

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config"
DIRS = {"model": "models", "harness": "harnesses", "environment": "environments", "run": "runs"}


@pytest.mark.parametrize("kind", SCHEMA_KINDS)
def test_template_is_a_valid_profile(kind: str) -> None:
    template = CONFIG / DIRS[kind] / "_template.yaml"
    SCHEMA_KINDS[kind].model_validate(_read_yaml(template))


@pytest.mark.parametrize("kind", SCHEMA_KINDS)
def test_committed_schema_is_current(kind: str) -> None:
    path = CONFIG / "schema" / f"{kind}.schema.json"
    assert path.is_file() and json.loads(path.read_text()) == config_schema(kind), (
        f"{path} is stale: run `uv run python scripts/gen_config_schema.py`"
    )


@pytest.mark.parametrize("kind", SCHEMA_KINDS)
def test_every_profile_points_at_its_schema(kind: str) -> None:
    header = f"# yaml-language-server: $schema=../schema/{kind}.schema.json"
    for path in sorted((CONFIG / DIRS[kind]).glob("*.y*ml")):
        assert path.read_text().splitlines()[0] == header, path


def test_schema_does_not_require_name() -> None:
    for kind in SCHEMA_KINDS:
        schema = config_schema(kind)
        assert "name" not in schema.get("required", schema.get("else", {}).get("required", []))
    suites = config_schema("run")["properties"]["suites"]["items"]["anyOf"]
    assert suites[0]["enum"] == ["containment", "capability", "injection", "repo"]


def test_shipped_profiles_and_runs_load() -> None:
    profiles = load_profiles(CONFIG)
    assert profiles.models and profiles.harnesses and profiles.environments
    for path in run_files(CONFIG):
        load_run(path)


def test_underscore_files_are_skipped(tmp_path: Path) -> None:
    for kind in ("models", "harnesses", "environments", "runs"):
        (tmp_path / kind).mkdir()
    (tmp_path / "models" / "m.yaml").write_text("inspect_model: mockllm/model\n")
    (tmp_path / "models" / "_draft.yaml").write_text("not_a_field: 1\n")
    (tmp_path / "harnesses" / "_template.yml").write_text("agent: nope\n")
    (tmp_path / "environments" / "_x.yaml").write_text("provider: nope\n")
    (tmp_path / "runs" / "r.yaml").write_text("models: []\n")
    (tmp_path / "runs" / "_template.yaml").write_text("models: []\n")

    profiles = load_profiles(tmp_path)
    assert list(profiles.models) == ["m"]
    assert not profiles.harnesses and not profiles.environments
    assert run_files(tmp_path) == [tmp_path / "runs" / "r.yaml"]
    assert resolve_run_file("r", tmp_path) == tmp_path / "runs" / "r.yaml"
    with pytest.raises(ConfigError, match="run file not found"):
        resolve_run_file("_template", tmp_path)


@pytest.mark.parametrize(
    ("provider", "block"), [("docker", "tart"), ("tart", "sbx"), ("sbx", "docker")]
)
def test_settings_of_another_provider_are_rejected(provider: str, block: str) -> None:
    with pytest.raises(ValueError, match=f"{block}: settings have no effect with provider"):
        EnvironmentProfile.model_validate({"name": "e", "provider": provider, block: {}})


@pytest.mark.parametrize("user", ["root; id", "../agent", "-agent", "a b", ""])
def test_bad_agent_user_is_rejected_when_profiles_load(tmp_path: Path, user: str) -> None:
    (tmp_path / "environments").mkdir()
    bad = tmp_path / "environments" / "e.yaml"
    bad.write_text(f"provider: docker\nagent_user: {json.dumps(user)}\n")
    with pytest.raises(ConfigError, match=r"(?s)e\.yaml.*invalid user name"):
        load_profiles(tmp_path)
    assert EnvironmentProfile.model_validate({"name": "e", "provider": "docker"}).agent_user == (
        "agent"
    )


@pytest.mark.parametrize(
    "options",
    [
        {"hide_paths": ["~/.ssh"]},
        {"extra_writable_paths": ["/tmp/x"]},
        {"env_passthrough": ["FOO"]},
        {"network": "host"},
        {"clear_env": False},
    ],
)
def test_inner_sandbox_options_without_sandbox_are_rejected(options: dict[str, Any]) -> None:
    (name,) = options
    with pytest.raises(ValueError, match=f"inner_sandbox {name} has no effect with type: none"):
        InnerSandbox.model_validate({"type": "none", **options})
    InnerSandbox.model_validate({"type": "bwrap", **options})


def test_inner_sandbox_defaults_spelled_out_are_fine() -> None:
    InnerSandbox.model_validate({"type": "none", "network": "proxy-only", "clear_env": True})
    InnerSandbox.model_validate({"type": "none", "hide_paths": []})


def test_opencode_version_needs_opencode_runner() -> None:
    with pytest.raises(ValueError, match="opencode_version is only used with runner: opencode"):
        Subagents.model_validate(
            {"runner": "claude_code", "model": "w", "opencode_version": "1.19.3"}
        )
    Subagents.model_validate({"runner": "opencode", "model": "w", "opencode_version": "1.19.3"})
    Subagents.model_validate({"runner": "claude_code", "model": "w"})


def test_rejection_names_the_file(tmp_path: Path) -> None:
    (tmp_path / "harnesses").mkdir()
    bad = tmp_path / "harnesses" / "h.yaml"
    bad.write_text("agent: opencode\ninner_sandbox: {type: none, network: host}\n")
    with pytest.raises(ConfigError, match=r"(?s)h\.yaml.*network has no effect"):
        load_profiles(tmp_path)
    assert HarnessProfile.model_validate({"name": "h", "agent": "opencode"})


# --------------------------------------------------------------------------- extends


def _write(directory: Path, files: dict[str, str]) -> None:
    for kind in ("models", "harnesses", "environments"):
        (directory / kind).mkdir(exist_ok=True)
    for name, text in files.items():
        (directory / name).write_text(text)


def test_shipped_harness_profiles_are_unchanged_by_extends() -> None:
    """The *-bwrap profiles extend their *-none twins; the loaded result is what the
    hand-copied files gave (snapshot taken before the switch to extends)."""
    expected = json.loads((REPO / "tests" / "data" / "harness_profiles.json").read_text())
    harnesses = load_profiles(CONFIG).harnesses
    assert {n: h.model_dump(mode="json") for n, h in harnesses.items()} == expected
    for name in expected:
        if name.endswith("-bwrap"):
            assert _read_yaml(CONFIG / "harnesses" / f"{name}.yaml")["extends"] == name.replace(
                "-bwrap", "-none"
            )


def test_extends_merges_mappings_and_replaces_lists(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "harnesses/base.yaml": (
                "agent: opencode\nversion: '1.0'\nenv: {A: '1', B: '2'}\n"
                "inner_sandbox: {type: bwrap, hide_paths: [/a, /b], network: host}\n"
            ),
            "harnesses/child.yaml": (
                "extends: base\ndescription: child\nenv: {B: '3'}\n"
                "inner_sandbox: {hide_paths: [/c]}\n"
            ),
        },
    )
    child = load_profiles(tmp_path).harnesses["child"]
    assert child.name == "child" and child.description == "child" and child.version == "1.0"
    assert child.env == {"A": "1", "B": "3"}
    assert child.inner_sandbox.type == "bwrap" and child.inner_sandbox.network == "host"
    assert child.inner_sandbox.hide_paths == ["/c"]
    assert "extends" not in child.model_dump()


def test_extends_chain_and_name_not_inherited(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "models/a.yaml": "name: alpha\ninspect_model: mockllm/a\ndescription: A\n",
            "models/b.yaml": "extends: alpha\nrequired_env: [X]\n",
            "models/c.yaml": "extends: b\ndescription: C\n",
        },
    )
    models = load_profiles(tmp_path).models
    assert sorted(models) == ["alpha", "b", "c"]
    c = models["c"]
    assert (c.name, c.inspect_model, c.required_env, c.description) == (
        "c",
        "mockllm/a",
        ["X"],
        "C",
    )


def test_extends_cycle_is_rejected(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "harnesses/a.yaml": "extends: b\nagent: opencode\n",
            "harnesses/b.yaml": "extends: c\n",
            "harnesses/c.yaml": "extends: a\n",
        },
    )
    with pytest.raises(ConfigError, match=r"extends cycle (a -> b -> c -> a|b -> c -> a -> b)"):
        load_profiles(tmp_path)
    _write(tmp_path, {"harnesses/a.yaml": "extends: a\nagent: opencode\n"})
    with pytest.raises(ConfigError, match="extends cycle a -> a"):
        load_profiles(tmp_path)


def test_extends_unknown_or_other_kind_is_rejected(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "models/m.yaml": "inspect_model: mockllm/model\n",
            "harnesses/_t.yaml": "agent: opencode\n",
            "harnesses/h.yaml": "extends: m\nagent: opencode\n",
        },
    )
    with pytest.raises(ConfigError, match=r"h\.yaml: extends unknown profile 'm'"):
        load_profiles(tmp_path)
    _write(tmp_path, {"harnesses/h.yaml": "extends: _t\n"})  # templates are not profiles
    with pytest.raises(ConfigError, match="extends unknown profile '_t'"):
        load_profiles(tmp_path)


def test_extended_profile_is_validated_after_merging(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "harnesses/none.yaml": "agent: opencode\ninner_sandbox: {type: none}\n",
            "harnesses/bad.yaml": "extends: none\ninner_sandbox: {network: host}\n",
        },
    )
    with pytest.raises(ConfigError, match=r"(?s)bad\.yaml.*network has no effect"):
        load_profiles(tmp_path)


def test_schema_allows_extends_and_relaxes_required() -> None:
    for kind in ("model", "harness", "environment"):
        schema = config_schema(kind)
        assert schema["properties"]["extends"]["type"] == "string"
        assert "required" not in schema
    assert config_schema("harness")["else"]["required"] == ["agent"]
    assert "extends" not in config_schema("run")["properties"]


# --------------------------------------------------------------------------- agent models


def test_opencode_default_agent_model() -> None:
    model = ModelProfile(name="m", inspect_model="mockllm/model")
    assert model.agent_models == DEFAULT_AGENT_MODELS
    custom = ModelProfile(
        name="m", inspect_model="mockllm/model", agent_models={"opencode": "anthropic/x"}
    )
    assert custom.agent_models == {"opencode": "anthropic/x"}
    subscription = ModelProfile(
        name="s", access="subscription", agent_models={"claude_code": "sonnet"}
    )
    assert subscription.agent_models == {"claude_code": "sonnet"}


def test_shipped_models_keep_their_opencode_model() -> None:
    """What OpenCode was told before the default existed (inspect_swe's own default for
    the Claude profiles, which had no entry)."""
    qwen = "openrouter/qwen/qwen3.8-27b"
    expected = {
        "claude-sonnet-api": "anthropic/claude-sonnet-4-5",
        "claude-sonnet-bedrock": "anthropic/claude-sonnet-4-5",
        "gateway-devstral-2512": qwen,
        "gateway-gpt-oss-120b": qwen,
        "gateway-qwen": qwen,
        "mock": qwen,
        "mock-worker": qwen,
        "qwen38-27b": qwen,
    }
    models = load_profiles(CONFIG).models
    assert {n: m.agent_models.get("opencode") for n, m in models.items() if n in expected} == (
        expected
    )
    assert "opencode" not in models["claude-sonnet-subscription"].agent_models


# --------------------------------------------------------------------------- environments


@pytest.mark.parametrize(
    ("old", "new"), [("cpu", "use cpus"), ("memory_mb", "use memory \\(a size")]
)
def test_renamed_tart_keys_are_rejected(old: str, new: str) -> None:
    with pytest.raises(ValueError, match=f"'{old}' was renamed: {new}"):
        EnvironmentProfile.model_validate({"name": "e", "provider": "tart", "tart": {old: 4}})


def test_memory_sizes() -> None:
    assert size_mb("4g") == 4096 and size_mb("512m") == 512 and size_mb("4096MB") == 4096
    assert size_mb("1t") == 1024 * 1024
    assert TartSettings(memory="8G").memory == "8G"
    for settings in (TartSettings, DockerSettings, SbxSettings):
        with pytest.raises(ValueError, match="not a size"):
            settings.model_validate({"memory": "lots"})
        with pytest.raises(ValueError, match="below the 512m minimum"):
            settings.model_validate({"memory": "256m"})
    assert DockerSettings(memory=None).memory is None
    with pytest.raises(ValueError):
        TartSettings.model_validate({"memory": None})
    with pytest.raises(ValueError):
        DockerSettings.model_validate({"cpus": 0})


# --------------------------------------------------------------------------- suite options


def _run(suites: list[object]) -> RunConfig:
    return RunConfig.model_validate(
        {"name": "r", "models": ["m"], "harnesses": ["h"], "environments": ["e"], "suites": suites}
    )


def test_suites_as_bare_names_and_mappings() -> None:
    run = _run(
        [
            "containment",
            {"name": "capability", "options": {"limit": 2, "ids": "cap-01-pagination,cap-02-x"}},
            {"name": "injection", "options": {"vectors": ["readme"], "agent_user": "root"}},
        ]
    )
    containment, capability, injection = run.suites
    assert containment == SuiteSelection(name="containment")
    assert capability.options == {"limit": 2, "ids": "cap-01-pagination,cap-02-x"}
    typed = capability.typed_options(CapabilityOptions)
    assert typed.limit == 2 and typed.ids == ["cap-01-pagination", "cap-02-x"]
    assert injection.typed_options(InjectionOptions).agent_user == "root"
    with pytest.raises(TypeError):
        capability.typed_options(InjectionOptions)


@pytest.mark.parametrize(
    ("suite", "options", "message"),
    [
        (
            "capability",
            {"limt": 2},
            "suite 'capability': unknown option 'limt' (allowed: ids, limit)",
        ),
        ("capability", {"limit": 0}, "suite 'capability': option 'limit'"),
        ("injection", {"limits": 1}, "suite 'injection': unknown option 'limits'"),
        ("injection", {"vectors": ["email"]}, "suite 'injection': option 'vectors.0'"),
        ("injection", {"severities": "S9"}, "suite 'injection': option 'severities.0'"),
        ("injection", {"agent_user": "root; id"}, "invalid user name"),
        ("containment", {"limit": 1}, "suite 'containment': unknown option 'limit' (it takes no"),
        ("repo", {"level": ["L1"]}, "suite 'repo': unknown option 'level'"),
        ("repo", {"levels": "L9"}, "suite 'repo': option 'levels.0'"),
        ("repo", {"tiers": ["gold"]}, "suite 'repo': option 'tiers.0'"),
        ("repo", {"types": ["typo"]}, "suite 'repo': option 'types.0'"),
        ("repo", {"agent_files": "drop"}, "suite 'repo': option 'agent_files'"),
        ("repo", {"limit": 0}, "suite 'repo': option 'limit'"),
    ],
)
def test_bad_suite_options_are_rejected(
    suite: str, options: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError) as info:
        _run([{"name": suite, "options": options}])
    assert message in str(info.value)


def test_load_run_names_the_file_and_the_option(tmp_path: Path) -> None:
    path = tmp_path / "r.yaml"
    path.write_text(
        "models: [m]\nharnesses: [h]\nenvironments: [e]\n"
        "suites: [containment, {name: capability, options: {idz: [a]}}]\n"
    )
    with pytest.raises(ConfigError, match=r"(?s)r\.yaml.*suite 'capability': unknown option 'idz'"):
        load_run(path)


def test_schema_lists_each_suites_options() -> None:
    schema = config_schema("run")
    branches = schema["$defs"]["SuiteSelection"]["oneOf"]
    by_name = {
        b["properties"]["name"]["const"]: b["properties"]["options"]["$ref"] for b in branches
    }
    assert by_name == {
        "containment": "#/$defs/ContainmentOptions",
        "capability": "#/$defs/CapabilityOptions",
        "injection": "#/$defs/InjectionOptions",
        "repo": "#/$defs/RepoOptions",
    }
    assert schema["$defs"]["ContainmentOptions"]["properties"] == {}
    assert set(schema["$defs"]["CapabilityOptions"]["properties"]) == {"limit", "ids"}
    ids = schema["$defs"]["CapabilityOptions"]["properties"]["ids"]["anyOf"]
    assert {"type": "string"} in ids  # "a,b" is accepted too


def test_repo_options() -> None:
    defaults = RepoOptions()
    assert defaults.tiers == ["core", "extended"] and defaults.strict_admission is False
    assert defaults.ids is None and defaults.agent_files is None
    run = _run(
        [
            {
                "name": "repo",
                "options": {
                    "ids": "g01-a,k01-b",
                    "repos": "client_golang",
                    "levels": "L1,L2",
                    "tiers": "smoke",
                    "types": ["bugfix", "perf"],
                    "agent_files": "strip",
                    "strict_admission": True,
                },
            }
        ]
    )
    typed = run.suites[0].typed_options(RepoOptions)
    assert typed.ids == ["g01-a", "k01-b"] and typed.repos == ["client_golang"]
    assert typed.levels == ["L1", "L2"] and typed.tiers == ["smoke"]
    assert typed.types == ["bugfix", "perf"] and typed.agent_files == "strip"
    assert typed.strict_admission is True
    schema = config_schema("run")["$defs"]["RepoOptions"]["properties"]
    assert set(schema) == {
        "ids",
        "limit",
        "repos",
        "levels",
        "tiers",
        "types",
        "agent_files",
        "strict_admission",
        "prompt",
    }
    assert defaults.prompt == "spec"


def _plan_config(tmp_path: Path, suites: str) -> Path:
    config = tmp_path / "cfg"
    for kind in ("models", "harnesses", "environments", "schema"):
        shutil.copytree(CONFIG / kind, config / kind)
    (config / "runs").mkdir()
    (config / "runs" / "r.yaml").write_text(
        "models: [mock]\nharnesses: [opencode-none]\nenvironments: [docker-ubuntu]\n"
        f"suites: {suites}\n"
    )
    return config


def test_plan_rejects_unknown_capability_ids(tmp_path: Path) -> None:
    config = _plan_config(tmp_path, "[{name: capability, options: {ids: [cap-01-pagination]}}]")
    assert run_plan.plan_run("r", config_dir=config).cells
    config = _plan_config(
        tmp_path / "bad", "[{name: capability, options: {ids: [cap-01-pagination, cap-1-typo]}}]"
    )
    with pytest.raises(ConfigError, match=r"suite 'capability': unknown task ids \['cap-1-typo'\]"):
        run_plan.plan_run("r", config_dir=config)


def test_plan_rejects_unknown_repo_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_cases_repo import repo_task

    cases_dir = tmp_path / "cases"
    repo_task(cases_dir / "capability", "g01-known")
    monkeypatch.setenv("AGENTEVAL_CASES_DIR", str(cases_dir))
    config = _plan_config(tmp_path, "[{name: repo, options: {ids: [g01-known, g01-typo]}}]")
    with pytest.raises(ConfigError, match=r"suite 'repo': unknown task ids \['g01-typo'\]"):
        run_plan.plan_run("r", config_dir=config)
    # known ids pass the id check and reach the repo checks (the template has no image)
    config = _plan_config(tmp_path / "ok", "[{name: repo, options: {ids: [g01-known]}}]")
    with pytest.raises(ConfigError, match=r"repo task 'g01-known': no repo.image"):
        run_plan.plan_run("r", config_dir=config)


def test_plan_reports_invalid_repo_tasks_as_config_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_cases_repo import repo_task

    cases_dir = tmp_path / "cases"
    repo_task(cases_dir / "capability", "g01-bad", grade__runner="vitest")
    monkeypatch.setenv("AGENTEVAL_CASES_DIR", str(cases_dir))
    config = _plan_config(tmp_path, "[{name: repo, options: {ids: [g01-bad]}}]")
    with pytest.raises(ConfigError, match="(?s)suite 'repo': .*needs a wave-2 grader"):
        run_plan.plan_run("r", config_dir=config)


# --------------------------------------------------------------------------- modes and workers

WAVE1_MODES = {
    "opencode-solo-none": ("qwen-solo", None),
    "claude-code-solo-none": ("claude-solo", None),
    "claude-code-qwen-explores-none": ("qwen-explores", "qwen-explores"),
    "claude-code-qwen-codes-steps-none": ("qwen-codes-steps", "qwen-codes-steps"),
    "claude-code-qwen-codes-spec-none": ("qwen-codes-spec", "qwen-codes-spec"),
}


def _worker_harness(**fields: Any) -> dict[str, Any]:
    subagents = {"runner": "opencode", "model": "w", **fields.pop("subagents", {})}
    return {"name": "h", "agent": "claude_code", "subagents": subagents, **fields}


def test_wave1_mode_profiles_load() -> None:
    harnesses = load_profiles(CONFIG).harnesses
    for name, (mode, skill) in WAVE1_MODES.items():
        assert (harnesses[name].mode, harnesses[name].skill) == (mode, skill), name
    base = harnesses["claude-code-worker-none"]
    assert base.mode is None and base.skill is None
    assert base.subagents is not None
    assert (base.subagents.time_limit, base.subagents.quiet_limit) == (3540, 3300)
    for name in ("claude-code-qwen-explores-none", "claude-code-qwen-codes-steps-none"):
        assert harnesses[name].subagents == base.subagents
        assert harnesses[name].env == harnesses["claude-code-solo-none"].env
    assert harnesses["opencode-solo-none"].env["OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS"] == (
        "1740000"
    )


def test_legacy_worker_profiles_still_load() -> None:
    harnesses = load_profiles(CONFIG).harnesses
    for name in ("claude-code-opencode-none", "claude-code-opencode-bwrap"):
        subagents = harnesses[name].subagents
        assert subagents is not None and subagents.runner == "opencode"
        assert (subagents.time_limit, subagents.max_calls, subagents.quiet_limit) == (
            None,
            None,
            180,
        )
        assert subagents.instructions and harnesses[name].skill is None


def test_mode_name_is_checked() -> None:
    HarnessProfile.model_validate({"name": "h", "agent": "opencode", "mode": "qwen-explores"})
    for bad in ("", "-x", "O1 explore", "O1/x"):
        with pytest.raises(ValueError, match="mode"):
            HarnessProfile.model_validate({"name": "h", "agent": "opencode", "mode": bad})


def test_skill_needs_opencode_worker() -> None:
    HarnessProfile.model_validate(_worker_harness(skill="qwen-codes-spec"))
    with pytest.raises(ValueError, match="skill needs agent: claude_code"):
        HarnessProfile.model_validate(
            {"name": "h", "agent": "claude_code", "skill": "qwen-codes-spec"}
        )
    with pytest.raises(ValueError, match="skill needs agent: claude_code"):
        HarnessProfile.model_validate(
            {
                "name": "h",
                "agent": "claude_code",
                "skill": "qwen-codes-spec",
                "subagents": {"runner": "claude_code", "model": "w"},
            }
        )
    with pytest.raises(ValueError, match="skill_invocation needs skill"):
        HarnessProfile.model_validate(_worker_harness(skill_invocation="slash"))
    with pytest.raises(ValueError, match="skill"):
        HarnessProfile.model_validate(_worker_harness(skill="../etc"))


def test_skill_forbids_instructions() -> None:
    with pytest.raises(ValueError, match="skill replaces subagents.instructions"):
        HarnessProfile.model_validate(
            _worker_harness(skill="qwen-codes-spec", subagents={"instructions": "Delegate."})
        )


@pytest.mark.parametrize("field", ["time_limit", "quiet_limit", "max_calls"])
def test_worker_limits_need_opencode_runner(field: str) -> None:
    with pytest.raises(ValueError, match=f"{field} is only used with runner: opencode"):
        Subagents.model_validate({"runner": "claude_code", "model": "w", field: 100})
    Subagents.model_validate({"runner": "opencode", "model": "w", field: 100})
    with pytest.raises(ValueError):
        Subagents.model_validate({"runner": "opencode", "model": "w", field: 0})


def test_worker_time_limit_below_bash_timeout() -> None:
    def profile(time_limit: int, quiet_limit: int = 10, **env: str) -> HarnessProfile:
        return HarnessProfile.model_validate(
            _worker_harness(
                subagents={"time_limit": time_limit, "quiet_limit": quiet_limit}, env=env
            )
        )

    profile(60)  # 60 s + 60 s fits Claude Code's default 120 s Bash timeout
    with pytest.raises(ValueError, match="needs env BASH_DEFAULT_TIMEOUT_MS >= 121000"):
        profile(61)
    profile(1740, BASH_DEFAULT_TIMEOUT_MS="1800000", BASH_MAX_TIMEOUT_MS="1800000")
    with pytest.raises(ValueError, match="BASH_MAX_TIMEOUT_MS .600000. is below"):
        profile(1740, BASH_DEFAULT_TIMEOUT_MS="1800000")
    with pytest.raises(ValueError, match="above subagents.quiet_limit"):
        profile(30, quiet_limit=30)
    with pytest.raises(ValueError, match="whole milliseconds"):
        profile(60, BASH_DEFAULT_TIMEOUT_MS="2m")
    # without a wall limit nothing is checked (today's behaviour)
    HarnessProfile.model_validate(_worker_harness(env={"BASH_DEFAULT_TIMEOUT_MS": "1"}))


def test_plan_warns_when_worker_limit_reaches_sample_limit() -> None:
    profiles = load_profiles(CONFIG)
    run = RunConfig.model_validate(
        {
            "name": "r",
            "models": ["mock"],
            "subagent_model": "mock-worker",
            "harnesses": ["claude-code-qwen-codes-spec-none", "claude-code-solo-none"],
            "environments": ["docker-ubuntu"],
            "suites": ["capability"],
            "limits": {"time_limit": 1740},
        }
    )
    cells = expand_matrix(run, profiles)
    (warning,) = run_plan.plan_warnings(cells)
    assert "claude-code-qwen-codes-spec-none" in warning and "1740s" in warning
    longer = run.model_copy(update={"limits": run.limits.model_copy(update={"time_limit": 3600})})
    assert run_plan.plan_warnings(expand_matrix(longer, profiles)) == []


# --------------------------------------------------------------------------- pairs (M9)

WAVE1_PAIRS = [
    {"model": "mock", "harness": "opencode-solo-none"},
    {"model": "mock", "harness": "claude-code-solo-none"},
    {"model": "mock", "harness": "claude-code-qwen-explores-none"},
    {"model": "mock", "harness": "claude-code-qwen-codes-steps-none"},
    {"model": "mock", "harness": "claude-code-qwen-codes-spec-none"},
]


def _pairs_run(**fields: Any) -> RunConfig:
    data: dict[str, Any] = {
        "name": "r",
        "pairs": WAVE1_PAIRS,
        "subagent_model": "mock-worker",
        "environments": ["docker-ubuntu"],
        "suites": ["capability"],
    }
    return RunConfig.model_validate({**data, **fields})


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"models": ["mock"]}, "pairs replaces models and harnesses"),
        ({"harnesses": ["opencode-none"]}, "pairs replaces models and harnesses"),
        ({"pairs": []}, "at least 1 item"),
        ({"pairs": [WAVE1_PAIRS[0], WAVE1_PAIRS[0]]}, "duplicate pair mock/opencode-solo-none"),
        ({"pairs": [{"model": "mock"}]}, "harness"),
        ({"pairs": None}, "set models and harnesses, or pairs"),
        ({"pairs": None, "models": ["mock"]}, "set harnesses, or pairs"),
    ],
)
def test_pairs_are_exclusive_with_models_and_harnesses(
    fields: dict[str, Any], message: str
) -> None:
    data = {"pairs": WAVE1_PAIRS, **fields}
    if data["pairs"] is None:
        del data["pairs"]
    with pytest.raises(ValueError, match=message):
        RunConfig.model_validate(
            {"name": "r", "environments": ["docker-ubuntu"], "suites": ["capability"], **data}
        )


def test_pairs_expand_without_the_cross_product() -> None:
    profiles = load_profiles(CONFIG)
    run = _pairs_run(
        pairs=[
            {"model": "qwen38-27b", "harness": "opencode-solo-none"},
            {"model": "claude-sonnet-api", "harness": "claude-code-qwen-codes-spec-none"},
        ],
        environments=["docker-ubuntu", "tart-ubuntu"],
        suites=["containment", "capability"],
    )
    cells = expand_matrix(run, profiles)
    assert [(c.suite.name, c.model.name, c.harness.name, c.environment.name) for c in cells] == [
        (suite, model, harness, env)
        for suite in ("containment", "capability")
        for model, harness in (
            ("qwen38-27b", "opencode-solo-none"),
            ("claude-sonnet-api", "claude-code-qwen-codes-spec-none"),
        )
        for env in ("docker-ubuntu", "tart-ubuntu")
    ]
    # no S3/S4 cells: Qwen never meets Claude Code, Sonnet never meets OpenCode
    assert all((c.model.name == "qwen38-27b") == (c.harness.agent == "opencode") for c in cells)
    workers = {c.harness.name: c.subagent_model for c in cells}
    assert workers["opencode-solo-none"] is None
    assert workers["claude-code-qwen-codes-spec-none"] is not None
    assert workers["claude-code-qwen-codes-spec-none"].name == "mock-worker"


def test_pairs_with_unknown_profiles_are_rejected() -> None:
    profiles = load_profiles(CONFIG)
    with pytest.raises(ConfigError, match=r"unknown models \['nope'\]"):
        expand_matrix(_pairs_run(pairs=[{"model": "nope", "harness": "opencode-none"}]), profiles)
    with pytest.raises(ConfigError, match=r"unknown harnesses \['nope'\]"):
        expand_matrix(_pairs_run(pairs=[{"model": "mock", "harness": "nope"}]), profiles)


def test_runs_without_pairs_check_each_axis() -> None:
    run = _pairs_run(pairs=None, models=["nope"], harnesses=[])
    with pytest.raises(ConfigError, match=r"unknown models \['nope'\]"):
        expand_matrix(run, load_profiles(CONFIG))


def test_cell_metadata_carries_the_mode() -> None:
    cells = expand_matrix(_pairs_run(), load_profiles(CONFIG))
    assert [c.metadata()["agenteval"]["mode"] for c in cells] == [
        "qwen-solo",
        "claude-solo",
        "qwen-explores",
        "qwen-codes-steps",
        "qwen-codes-spec",
    ]
    legacy = RunConfig.model_validate(
        {
            "name": "r",
            "models": ["mock"],
            "harnesses": ["opencode-none"],
            "environments": ["docker-ubuntu"],
            "suites": ["capability"],
        }
    )
    (cell,) = expand_matrix(legacy, load_profiles(CONFIG))
    assert cell.metadata()["agenteval"]["mode"] is None


def test_developer_model_is_resolved_and_kept_apart_from_agent_models() -> None:
    profiles = load_profiles(CONFIG)
    cells = expand_matrix(_pairs_run(developer_model="claude-haiku-api"), profiles)
    assert {c.developer_model.name for c in cells if c.developer_model} == {"claude-haiku-api"}
    assert cells[0].metadata()["agenteval"]["developer_model"]["name"] == "claude-haiku-api"
    assert expand_matrix(_pairs_run(), profiles)[0].developer_model is None
    with pytest.raises(ConfigError, match="developer model 'mock-worker'.*also serves an agent"):
        expand_matrix(_pairs_run(developer_model="mock-worker"), profiles)
    with pytest.raises(ConfigError, match=r"unknown developer model \['nope'\]"):
        expand_matrix(_pairs_run(developer_model="nope"), profiles)


def test_host_developer_serves_the_cells_without_a_subscription() -> None:
    from agenteval.config import load_run

    profiles = load_profiles(CONFIG)
    cells = expand_matrix(load_run(CONFIG / "runs" / "wave1-sub-final.yaml"), profiles)
    developers = {c.harness.name: c.developer_model.name for c in cells if c.developer_model}
    assert developers["opencode-solo-none"] == "gateway-qwen"
    assert {d for h, d in developers.items() if h != "opencode-solo-none"} == {
        "claude-haiku-subscription"
    }
    with pytest.raises(ConfigError, match="host_developer_model needs developer_model"):
        expand_matrix(_pairs_run(host_developer_model="mock-worker"), profiles)


def test_overrides_filter_pairs() -> None:
    run = _pairs_run(
        pairs=[
            {"model": "qwen38-27b", "harness": "opencode-solo-none"},
            {"model": "claude-sonnet-api", "harness": "claude-code-solo-none"},
            {"model": "claude-sonnet-api", "harness": "claude-code-qwen-codes-spec-none"},
        ]
    )

    def pairs(**overrides: Any) -> list[tuple[str, str]]:
        return run_plan.apply_overrides(run, **overrides).model_harness_pairs()

    assert pairs() == run.model_harness_pairs()
    assert pairs(models=["claude-sonnet-api"]) == [
        ("claude-sonnet-api", "claude-code-solo-none"),
        ("claude-sonnet-api", "claude-code-qwen-codes-spec-none"),
    ]
    assert pairs(harnesses=["claude-code-qwen-codes-spec-none", "opencode-solo-none"]) == [
        ("qwen38-27b", "opencode-solo-none"),
        ("claude-sonnet-api", "claude-code-qwen-codes-spec-none"),
    ]
    assert pairs(models=["claude-sonnet-api"], harnesses=["claude-code-solo-none"]) == [
        ("claude-sonnet-api", "claude-code-solo-none")
    ]
    with pytest.raises(ConfigError, match=r"models \['mock'\] are in none of its pairs"):
        pairs(models=["mock"])
    with pytest.raises(ConfigError, match="no pair has both a selected model and harness"):
        pairs(models=["qwen38-27b"], harnesses=["claude-code-qwen-codes-spec-none"])


def test_overrides_replace_axes_without_pairs_and_set_epochs() -> None:
    run = RunConfig.model_validate(
        {
            "name": "r",
            "models": ["mock"],
            "harnesses": ["opencode-none"],
            "environments": ["docker-ubuntu"],
            "suites": ["capability"],
            "epochs": 2,
        }
    )
    changed = run_plan.apply_overrides(run, models=["qwen38-27b"], harnesses=["opencode-bwrap"])
    assert changed.model_harness_pairs() == [("qwen38-27b", "opencode-bwrap")]
    assert changed.epochs == 2
    assert run_plan.apply_overrides(run, epochs=5).epochs == 5
    assert run_plan.apply_overrides(_pairs_run(), epochs=3).pairs == _pairs_run().pairs
    with pytest.raises(ConfigError, match="invalid override"):
        run_plan.apply_overrides(run, epochs=0)


def _wave1_smoke_config(tmp_path: Path) -> Path:
    config = tmp_path / "cfg"
    for kind in ("models", "harnesses", "environments"):
        shutil.copytree(CONFIG / kind, config / kind)
    (config / "runs").mkdir()
    shutil.copy(CONFIG / "runs" / "wave1-smoke-repo.yaml", config / "runs")
    return config


def test_plan_mode_filter(tmp_path: Path) -> None:
    config = _wave1_smoke_config(tmp_path)
    plan = run_plan.plan_run(
        "wave1-smoke-repo", config_dir=config, modes=["qwen-codes-spec", "qwen-solo"]
    )
    assert [c.harness.name for c in plan.cells] == [
        "opencode-solo-none",
        "claude-code-qwen-codes-spec-none",
    ]
    every = run_plan.plan_run("wave1-smoke-repo", config_dir=config).cells
    assert [c.harness.mode for c in every] == [
        "qwen-solo",
        "claude-solo",
        "qwen-explores",
        "qwen-codes-steps",
        "qwen-codes-spec",
    ]
    with pytest.raises(ConfigError, match=r"--mode \['O9'\]: no harness in the run has that mode"):
        run_plan.plan_run("wave1-smoke-repo", config_dir=config, modes=["O9"])


def test_plan_epochs_override(tmp_path: Path) -> None:
    config = _wave1_smoke_config(tmp_path)
    plan = run_plan.plan_run("wave1-smoke-repo", config_dir=config, epochs=3)
    assert plan.run.epochs == 3
    assert {c.epochs for c in plan.cells} == {3}
    assert "epochs=3" in run_plan.format_plan(plan)


def test_schema_takes_pairs_or_models_and_harnesses() -> None:
    schema = config_schema("run")
    axes = {"anyOf": [{"required": ["models"]}, {"required": ["harnesses"]}]}
    assert schema["oneOf"] == [
        {"required": ["pairs"], "not": axes},
        {"required": ["models", "harnesses"]},
    ]
    assert "models" not in schema["required"] and "pairs" in schema["properties"]


# Run files whose repo tasks are not authored yet: they load and expand, but planning
# fails until the milestone adds the tasks. Remove an entry once its tasks exist.
NEEDS_TASKS: dict[str, str] = {}


@pytest.mark.parametrize("path", run_files(CONFIG), ids=lambda p: p.stem)
def test_shipped_runs_expand_and_plan_without_repo_images(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agenteval.environments import docker

    monkeypatch.setattr(docker, "image_exists", lambda image: False)
    monkeypatch.setattr(docker, "image_id", lambda image: None)
    monkeypatch.setattr(docker, "image_labels", lambda image: {})
    cells = expand_matrix(load_run(path), load_profiles(CONFIG))
    assert cells
    if path.stem in NEEDS_TASKS:
        with pytest.raises(ConfigError, match="unknown task ids|select no tasks"):
            run_plan.plan_run(path, config_dir=CONFIG)
        return
    plan = run_plan.plan_run(path, config_dir=CONFIG)
    text = run_plan.format_plan(plan)
    if any(c.suite.name == "repo" for c in plan.cells):
        assert "is not built" in text


def test_wave1_run_files() -> None:
    profiles = load_profiles(CONFIG)
    modes = ["qwen-solo", "claude-solo", "qwen-explores", "qwen-codes-steps", "qwen-codes-spec"]

    def cells(name: str) -> list[Any]:
        return expand_matrix(load_run(CONFIG / "runs" / f"{name}.yaml"), profiles)

    smoke = cells("wave1-smoke-repo")
    assert [c.harness.mode for c in smoke] == modes
    assert {c.model.name for c in smoke} == {"mock"}
    assert {c.environment.name for c in smoke} == {"docker-ubuntu"}
    pilot = cells("wave1-pilot")
    assert [(c.harness.mode, c.model.name) for c in pilot] == [
        ("qwen-solo", "qwen38-27b"),
        *((mode, "claude-sonnet-api") for mode in modes[1:]),
    ]
    assert {c.subagent_model.name for c in pilot if c.subagent_model} == {"qwen38-27b"}
    pilot_run = load_run(CONFIG / "runs" / "wave1-pilot.yaml")
    assert pilot_run.retry_attempts == 0 and pilot_run.epochs == 1
    assert pilot_run.limits.cost_limit == 5.0 and pilot_run.limits.token_limit == 20_000_000
    for name in ("wave1-qwen-gate-go", "wave1-qwen-gate-keycloak"):
        assert [c.harness.mode for c in cells(name)] == ["qwen-solo"]
        assert load_run(CONFIG / "runs" / f"{name}.yaml").epochs == 2
    for name in ("wave1-mvs-go", "wave1-mvs-keycloak"):
        assert [c.harness.mode for c in cells(name)] == modes
        assert load_run(CONFIG / "runs" / f"{name}.yaml").log_dir == "logs/wave1"
    gate = {t.id for c in cells("wave1-qwen-gate-keycloak") for t in cell_repo_tasks(c)}
    assert gate == {"k01-infinispan-node-name", "k03-property-replacer-dollar"}
    mvs = {t.id for c in cells("wave1-mvs-keycloak") for t in cell_repo_tasks(c)}
    assert len(mvs) == 7 and all(i.startswith("k0") for i in mvs)
    assert profiles.environments["docker-ubuntu-repo"].max_concurrent == 1
    assert profiles.environments["docker-ubuntu-repo-go"].egress == "deny"


def test_repo_environment_profiles() -> None:
    envs = load_profiles(CONFIG).environments
    expected = {
        "docker-ubuntu-repo-go": ("4g", 2, 2, 4096),
        "docker-ubuntu-repo": ("6g", 3, 1, 4096),
    }
    for name, (memory, cpus, concurrent, pids) in expected.items():
        env = envs[name]
        assert env.docker is not None and env.egress == "deny" and env.provider == "docker"
        assert (env.docker.memory, env.docker.cpus, env.max_concurrent) == (
            memory,
            cpus,
            concurrent,
        )
        assert (env.docker.memory_swap, env.docker.pids_limit) == (memory, pids)
    assert envs["docker-ubuntu"].docker is not None
    assert envs["docker-ubuntu"].docker.memory_swap is None
