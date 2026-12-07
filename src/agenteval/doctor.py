"""``agenteval doctor``: check the host, the profiles and the environments' tooling.

Provider-specific checks (tool versions, images, SSH keys, host settings) come from
each provider in ``agenteval.environments``; this module runs them in order and adds
the provider-independent ones.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Sequence
from importlib import metadata
from pathlib import Path

from agenteval.config import (
    SUBSCRIPTION_TOKEN_ENV,
    ConfigError,
    EnvironmentProfile,
    MatrixCell,
    ModelProfile,
    ProfileSet,
    expand_matrix,
    load_profiles,
    load_run,
    missing_env,
)
from agenteval.environments import PROVIDERS
from agenteval.environments.base import (
    CommandRunner,
    DoctorCheck,
    Status,
    first_line,
    run_command,
)
from agenteval.profiles import run_files, table
from agenteval.providers.claude_cli import CLAUDE_BIN_ENV, claude_bin
from agenteval.run.plan import load_dotenv_file, resolve_run_file

__all__ = ["DoctorCheck", "Status", "doctor", "format_checks"]

INSPECT_ENTRY_POINTS = frozenset({"agenteval", "agenteval-providers"})
"""Names under the ``inspect_ai`` entry point group (pyproject.toml): sandboxes, models."""


def _tool_checks(runner: CommandRunner) -> list[DoctorCheck]:
    """Python, uv and the installed packages."""
    checks: list[DoctorCheck] = []
    py = sys.version_info
    checks.append(
        DoctorCheck(
            "python",
            "ok" if py >= (3, 12) else "fail",
            f"{py.major}.{py.minor}.{py.micro} ({sys.executable})",
        )
    )
    if shutil.which("uv"):
        rc, out = runner(["uv", "--version"], 15)
        checks.append(DoctorCheck("uv", "ok" if rc == 0 else "warn", first_line(out)))
    else:
        checks.append(DoctorCheck("uv", "warn", "not on PATH (needed to install/sync the project)"))

    for dist in ("agenteval", "inspect-ai", "inspect-swe", "inspect-evals"):
        try:
            checks.append(DoctorCheck(dist, "ok", metadata.version(dist)))
        except metadata.PackageNotFoundError:
            checks.append(DoctorCheck(dist, "fail", "not installed (run `uv sync`)"))
    names = {ep.name for ep in metadata.entry_points(group="inspect_ai")}
    registered = INSPECT_ENTRY_POINTS <= names
    checks.append(
        DoctorCheck(
            "inspect entry point",
            "ok" if registered else "warn",
            "agenteval sandboxes and model providers registered"
            if registered
            else "agenteval not registered with Inspect (reinstall with `uv sync`)",
        )
    )
    return checks


def _run_checks(config_dir: Path, profiles: ProfileSet) -> list[DoctorCheck]:
    """Every run file expands against the profiles."""
    checks: list[DoctorCheck] = []
    for path in run_files(config_dir):
        try:
            cells = expand_matrix(load_run(path), profiles)
            checks.append(DoctorCheck(f"run {path.stem}", "ok", f"{len(cells)} tasks"))
        except ConfigError as ex:
            checks.append(DoctorCheck(f"run {path.stem}", "fail", str(ex)))
    return checks


def _environment_checks(
    environments: Sequence[EnvironmentProfile],
    profiles: ProfileSet,
    runner: CommandRunner,
    problem: Status,
) -> list[DoctorCheck]:
    """Provider tooling first, then each environment, then host settings."""
    checks: list[DoctorCheck] = []
    used = {e.provider for e in environments}
    providers = [p for name, p in PROVIDERS.items() if name in used]
    available: dict[str, bool] = {}
    for provider in providers:
        available[provider.name], found = provider.tool_checks(runner, problem)
        checks += found
    for env in environments:
        if not available.get(env.provider, False):
            checks.append(
                DoctorCheck(
                    f"env {env.name}", problem, f"{env.provider} unavailable; image not checked"
                )
            )
            continue
        checks += PROVIDERS[env.provider].env_checks(env, runner, problem)
    for provider in providers:
        checks += provider.host_checks(environments, profiles)
    return checks


def _env_var_checks(models: Sequence[ModelProfile], problem: Status) -> list[DoctorCheck]:
    """``.env`` and each model's required variables, by name only."""
    checks: list[DoctorCheck] = []
    dotenv = load_dotenv_file()
    if dotenv is not None:
        checks.append(
            DoctorCheck(".env", "ok", f"loaded {dotenv} (shell variables take precedence)")
        )
    for model in models:
        for var in model.required_env:
            unset = var in missing_env([model])
            checks.append(
                DoctorCheck(
                    f"env var {var}",
                    problem if unset else "ok",
                    f"{'not set' if unset else 'set'} (model {model.name})",
                )
            )
    return checks


HOST_MANAGED_SETTINGS = (
    Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
    Path("/etc/claude-code/managed-settings.json"),
)
"""Claude Code's managed (policy) settings on macOS and Linux: ``claude -p`` applies them
even with ``--setting-sources ""``."""
_PROVIDER_ENV = re.compile(r"ANTHROPIC_\w*|CLAUDE_CODE_USE_\w*|CLAUDE_CODE_OAUTH\w*|\w*_BASE_URL")


def managed_settings_findings(paths: Sequence[Path] | None = None) -> list[str]:
    """Managed-settings entries that could move host ``claude -p`` calls off the
    subscription or send the token elsewhere: provider, endpoint and credential ``env``
    names and an ``apiKeyHelper`` (names only, never values)."""
    found: list[str] = []
    for path in HOST_MANAGED_SETTINGS if paths is None else paths:
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            found.append(f"{path}: not readable ({type(error).__name__})")
            continue
        if not isinstance(data, dict):
            continue
        env = data.get("env")
        env = env if isinstance(env, dict) else {}
        names = sorted(str(k) for k in env if _PROVIDER_ENV.fullmatch(str(k)))
        if names:
            found.append(f"{path}: env {', '.join(names)}")
        if "apiKeyHelper" in data:
            found.append(f"{path}: apiKeyHelper")
    return found


def _subscription_checks(
    models: Sequence[ModelProfile],
    runner: CommandRunner,
    problem: Status,
    sandbox_only: frozenset[str] = frozenset(),
) -> list[DoctorCheck]:
    """Runs on a Claude subscription: the token (by name only), Docker for the token push,
    and Claude Code on the host for ``claude-cli`` models (developer, injection grader),
    except those in ``sandbox_only`` (run by the sample's own Claude Code)."""
    subscription = any(m.access == "subscription" for m in models)
    cli = [m.name for m in models if m.claude_cli]
    host_cli = [name for name in cli if name not in sandbox_only]
    if not subscription and not cli:
        return []
    token_set = not missing_env_names([SUBSCRIPTION_TOKEN_ENV])
    checks = [
        DoctorCheck(
            "subscription token",
            "ok" if token_set else problem,
            f"{SUBSCRIPTION_TOKEN_ENV} {'set (value not shown)' if token_set else 'not set'}",
        )
    ]
    if subscription:
        docker = shutil.which("docker")
        checks.append(
            DoctorCheck(
                "subscription docker",
                "ok" if docker else problem,
                docker or "docker not on PATH (the token is pushed with docker cp)",
            )
        )
    cli = host_cli
    if cli:
        binary = claude_bin()
        path = shutil.which(binary)
        if path is None:
            checks.append(
                DoctorCheck(
                    "claude (host)",
                    problem,
                    f"{binary} not found; install Claude Code on the host or set "
                    f"{CLAUDE_BIN_ENV} (models {', '.join(cli)})",
                )
            )
        else:
            rc, out = runner([path, "--version"], 30)
            checks.append(
                DoctorCheck(
                    "claude (host)",
                    "ok" if rc == 0 else problem,
                    f"{first_line(out)} ({path}; models {', '.join(cli)})",
                )
            )
        findings = managed_settings_findings()
        checks.append(
            DoctorCheck(
                "claude (host) managed settings",
                "warn" if findings else "ok",
                "; ".join(findings)
                + " (claude-cli asks Claude Code to drop provider and credential variables "
                "from settings env; check that the subscription, not another account, is "
                "billed)"
                if findings
                else "no provider, endpoint or credential entries",
            )
        )
    return checks


def missing_env_names(names: Sequence[str]) -> list[str]:
    return [name for name in names if not os.environ.get(name)]


def _run_models(cells: Sequence[MatrixCell]) -> list[ModelProfile]:
    """The cells' models, subagent, developer and grader models, each once."""
    models: dict[str, ModelProfile] = {}
    for cell in cells:
        for model in (cell.model, cell.subagent_model, cell.developer_model, cell.grader_model):
            if model is not None:
                models.setdefault(model.name, model)
    return list(models.values())


def _sandbox_only_cli(cells: Sequence[MatrixCell]) -> frozenset[str]:
    """``claude-cli`` models that only ever serve as the developer or reviewer of a cell
    with Claude Code in the environment, which runs them (``developer.helper_model``)."""
    in_sandbox = {
        m.name
        for c in cells
        if c.claude_in_sandbox
        for m in (c.developer_model, c.reviewer_model)
        if m is not None and m.claude_cli
    }
    on_host = {
        m.name
        for c in cells
        for m in (c.model, c.subagent_model, c.grader_model)
        + (() if c.claude_in_sandbox else (c.developer_model, c.reviewer_model))
        if m is not None
    }
    return frozenset(in_sandbox - on_host)


def _repo_image_checks(cells: Sequence[MatrixCell], runner: CommandRunner) -> list[DoctorCheck]:
    """Whether each selected repo task's image is built (a warning: ``run`` refuses to
    start without it, ``--dry-run`` only warns)."""
    if not any(cell.suite.name == "repo" for cell in cells):
        return []
    from agenteval.suites.repo import cell_repo_tasks, task_image  # loads inspect_ai

    images: dict[str, str] = {}
    try:
        for cell in cells:
            if cell.suite.name == "repo":
                tasks = cell_repo_tasks(cell)
                if not tasks:
                    raise ConfigError(f"{cell.task_name}: the repo suite options select no tasks")
                for task in tasks:
                    images.setdefault(task.id, task_image(task))
    except ValueError as ex:  # ConfigError, or a malformed task.yaml
        return [DoctorCheck("repo tasks", "fail", str(ex))]
    checks: list[DoctorCheck] = []
    for task_id, image in images.items():
        rc, _ = runner(["docker", "image", "inspect", "--format", "{{.Id}}", image], 20)
        checks.append(
            DoctorCheck(
                f"repo image {task_id}",
                "ok" if rc == 0 else "warn",
                f"{image} " + ("present" if rc == 0 else "not built"),
            )
        )
    return checks


def doctor(
    config_dir: Path,
    env_name: str | None = None,
    *,
    run_file: str | None = None,
    runner: CommandRunner = run_command,
) -> list[DoctorCheck]:
    """Check the host. Problems with the selected ``--env`` or ``--run`` are failures,
    others warnings. ``run_file`` narrows the environment and env var checks to that
    run's and adds its repo task images.

    Required env vars are reported by name only; their values are never read out.
    """
    checks = _tool_checks(runner)
    try:
        profiles = load_profiles(config_dir)
    except ConfigError as ex:
        checks.append(DoctorCheck("config", "fail", str(ex)))
        return checks
    checks.append(
        DoctorCheck(
            "config",
            "ok",
            f"{config_dir}: {len(profiles.models)} models, {len(profiles.harnesses)} harnesses, "
            f"{len(profiles.environments)} environments",
        )
    )
    checks += _run_checks(config_dir, profiles)
    cells: list[MatrixCell] | None = None
    if run_file is not None:
        try:
            cells = expand_matrix(load_run(resolve_run_file(run_file, config_dir)), profiles)
        except ConfigError as ex:
            checks.append(DoctorCheck(f"run {run_file}", "fail", str(ex)))
            return checks

    if env_name is not None:
        if env_name not in profiles.environments:
            checks.append(
                DoctorCheck(
                    f"env {env_name}",
                    "fail",
                    f"unknown; available: {sorted(profiles.environments)}",
                )
            )
            return checks
        environments = [profiles.environments[env_name]]
    elif cells is not None:
        environments = list({c.environment.name: c.environment for c in cells}.values())
    else:
        environments = list(profiles.environments.values())
    problem: Status = "fail" if env_name is not None or cells is not None else "warn"
    checks += _environment_checks(environments, profiles, runner, problem)
    if cells is None:
        checks += _env_var_checks(list(profiles.models.values()), "warn")
    else:
        models = _run_models(cells)
        checks += _env_var_checks(models, "fail")
        checks += _subscription_checks(models, runner, "fail", _sandbox_only_cli(cells))
        checks += _repo_image_checks(cells, runner)
    return checks


def format_checks(checks: Sequence[DoctorCheck]) -> str:
    return table(
        ["status", "check", "detail"], [[c.status.upper(), c.name, c.detail] for c in checks]
    )
