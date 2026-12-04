"""Claude Code harness: pinned install via inspect_swe, wrapped by the inner sandbox.

``install_agent`` installs the pinned Claude Code release with inspect_swe's
installer and puts a root-owned wrapper at ``/usr/local/bin/claude`` that runs the
real binary through ``constants.SANDBOX_EXEC``; ``run_agent`` then starts
``inspect_swe.claude_code(version="sandbox")``, whose ``which claude`` lookup
resolves to that wrapper (same pattern as the OpenCode harness).

Optional ``subagents`` (see ``config.Subagents``) give the orchestrator workers
served by a different model:

- ``runner: claude_code``: custom subagent files in ``~/.claude/agents`` plus
  ``subagent_model``, so Claude Code's Task tool runs them on the worker model.
- ``runner: opencode``: the pinned OpenCode binary and ``/usr/local/bin/opencode-worker``,
  which runs ``opencode run`` against the orchestrator's model bridge under the worker
  model's OpenCode catalog id (``worker_model_id``); a bridge alias routes that id to the
  worker model. The worker's limits are baked into the rendered script and every call
  is logged to ``~/.local/state/agenteval/worker-log.jsonl`` (``WORKER_LOG``).

A profile with a ``skill`` gets ``~/.claude/skills/<skill>/SKILL.md`` (from
``guest/skills``) before the monitor baseline, and the run asks for it (``/<skill>``
or a system-prompt line). ``run_agent`` records the mode, skill and worker settings in
the sample metadata (``constants.METADATA_MODE``).

Every model call (orchestrator and workers) goes through the one Inspect bridge,
so all keys stay on the host and each model's usage is logged and priced. The exception
is a cell whose model has ``access: subscription``: ``install_agent`` and ``run_agent``
hand those to ``claude_code_subscription``, where Claude Code calls Anthropic itself.
"""

from __future__ import annotations

import hashlib
import json
import shlex
from collections.abc import Mapping, Sequence
from importlib.resources import files
from typing import Any

from inspect_ai.agent import Agent, BridgedToolsSpec, as_solver
from inspect_ai.model import ChatMessageAssistant, ChatMessageUser, Content, ContentText, Model
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import SandboxEnvironment, sandbox
from inspect_swe import claude_code
from inspect_swe._claude_code.agentbinary import claude_code_binary_source
from inspect_swe._opencode.agentbinary import ensure_opencode_setup
from inspect_swe._util.agentbinary import ensure_agent_binary_installed

from agenteval import constants
from agenteval.config import (
    CLAUDE_BASH_MAX_TIMEOUT_MS,
    DEFAULT_AGENT_MODELS,
    ConfigError,
    HarnessProfile,
    MatrixCell,
    ModelProfile,
    SubagentDef,
    Subagents,
)
from agenteval.developer import developer_bridge
from agenteval.harnesses.common import agent_env, check_reserved, factory_kwargs, install_wrapper
from agenteval.harnesses.common import check_options as _check_options
from agenteval.harnesses.sandbox_exec import install_root_file, render_template, user_home
from agenteval.models import build_model

CLAUDE_WRAPPER = "/usr/local/bin/claude"
WRAPPER_MARKER = "agenteval claude wrapper"
OPENCODE_WORKER = "/usr/local/bin/opencode-worker"
WORKER_LOG = ".local/state/agenteval/worker-log.jsonl"
"""JSONL log of worker calls, relative to the agent's home. Agent-writable, so it is a
quality metric, not evidence."""
WORKER_PROVIDERS = frozenset({"openrouter", "openai"})
"""OpenCode providers the worker can use: their clients speak the chat-completions format
the bridge serves at ``<bridge>/v1``."""
SKILLS_DIR = ".claude/skills"

BRIDGE_API_KEY = "sk-ant-api03-DOq5tyLPrk9M4hPE"
"""Placeholder key inspect_swe hands Claude Code for the bridge (``ANTHROPIC_AUTH_TOKEN``
in ``inspect_swe._claude_code.env``); not a real credential."""

SEEDED_SETTINGS = '{"apiKeyHelper": "echo ' + BRIDGE_API_KEY + '"}\n'
"""Byte-for-byte what inspect_swe writes to ``~/.claude/settings.json`` at agent start.
Written before the monitor baseline, so only changes the agent makes show up."""

RESERVED_OPTIONS = frozenset(
    {
        "version",
        "user",
        "env",
        "sandbox",
        "model",
        "subagent_model",
        "model_aliases",
        "skills",
        "bridged_tools",
    }
)
"""inspect_swe.claude_code arguments owned by the harness (not settable via ``options``)."""


def render_wrapper(binary: str) -> str:
    return render_template(
        "claude-wrapper.sh",
        {"SANDBOX_EXEC": shlex.quote(constants.SANDBOX_EXEC), "BINARY": shlex.quote(binary)},
    )


def worker_model_id(model: ModelProfile) -> str:
    """OpenCode catalog id the worker runs as: the worker model's ``agent_models.opencode``,
    else ``DEFAULT_AGENT_MODELS``. A catalog id keeps OpenCode's context/output limits and
    reasoning settings for the model; the bridge aliases it to the worker model."""
    return model.agent_models.get("opencode") or DEFAULT_AGENT_MODELS["opencode"]


def worker_provider(model_id: str) -> str:
    return model_id.split("/", 1)[0] if "/" in model_id else ""


def worker_aliases(model_id: str) -> list[str]:
    """Model names a worker request may carry: the catalog id, and the provider-local id
    OpenCode puts in the request body (``qwen/qwen3.8-27b`` for
    ``openrouter/qwen/qwen3.8-27b``). Both are aliased, so neither falls back to the
    orchestrator's model."""
    local = model_id.split("/", 1)[1] if "/" in model_id else model_id
    return list(dict.fromkeys([model_id, local]))


def check_worker_model(harness: HarnessProfile, model: ModelProfile) -> None:
    """``ConfigError`` unless the worker can run ``model`` and its Bash timeout is a number."""
    try:
        worker_bash_timeout_ms(harness)
    except ValueError:
        raise ConfigError(
            f"harness '{harness.name}': env OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS "
            "must be whole milliseconds"
        ) from None
    model_id = worker_model_id(model)
    provider = worker_provider(model_id)
    if provider not in WORKER_PROVIDERS:
        raise ConfigError(
            f"harness '{harness.name}': worker model '{model.name}' runs in OpenCode as "
            f"{model_id!r}; its provider must be one of {sorted(WORKER_PROVIDERS)} "
            "(set agent_models.opencode in the model profile)"
        )


def worker_bash_timeout_ms(harness: HarnessProfile) -> int | None:
    """OpenCode's Bash timeout inside the worker (from the harness env), baked into the script."""
    value = harness.env.get("OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS")
    return int(value) if value else None


def render_worker(
    binary: str,
    dependency_dirs: list[str],
    *,
    settings: Subagents,
    model: ModelProfile,
    log: str,
    bash_timeout_ms: int | None = None,
) -> str:
    """``opencode-worker`` with the call limits, worker model and log path baked in (the
    agent could change env variables, and bwrap drops ``AGENTEVAL_*`` ones)."""
    model_id = worker_model_id(model)
    provider = worker_provider(model_id)
    if provider not in WORKER_PROVIDERS:
        raise ValueError(f"worker model id {model_id!r}: provider must be in {WORKER_PROVIDERS}")

    def number(value: int | None) -> str:
        return "''" if value is None else str(int(value))

    return render_template(
        "opencode-worker.sh",
        {
            "BINARY": shlex.quote(binary),
            "DEP_PATH": shlex.quote(":".join(dependency_dirs)) if dependency_dirs else "''",
            "QUIET_LIMIT": number(settings.quiet_limit),
            "TIME_LIMIT": number(settings.time_limit),
            "MAX_CALLS": number(settings.max_calls),
            "PROVIDER": shlex.quote(provider),
            "MODEL_ID": shlex.quote(model_id),
            "LOG": shlex.quote(log),
            "BASH_TIMEOUT_MS": number(bash_timeout_ms),
        },
    )


def skill_file(skill: str) -> str:
    return f"{skill}/SKILL.md"


def check_skill(harness: HarnessProfile) -> None:
    """``ConfigError`` if the profile's skill is not shipped in ``guest/skills``."""
    if harness.skill is None:
        return
    if not (files("agenteval.guest") / "skills" / harness.skill / "SKILL.md").is_file():
        raise ConfigError(
            f"harness '{harness.name}': unknown skill '{harness.skill}' "
            "(no src/agenteval/guest/skills/<skill>/SKILL.md)"
        )


def worker_timeout_ms(harness: HarnessProfile) -> int:
    """Bash timeout the skill tells Claude to give a worker call: the worker's wall limit
    plus a minute, else the largest Bash timeout Claude Code allows."""
    subagents = harness.subagents
    if subagents is not None and subagents.time_limit is not None:
        return subagents.time_limit * 1000 + 60_000
    return int(harness.env.get("BASH_MAX_TIMEOUT_MS") or CLAUDE_BASH_MAX_TIMEOUT_MS)


def render_skill(harness: HarnessProfile) -> tuple[str, str]:
    """``(SKILL.md text, its sha256)`` for the profile's skill."""
    if harness.skill is None:
        raise ValueError(f"harness '{harness.name}' has no skill")
    subagents = harness.subagents
    max_calls = subagents.max_calls if subagents is not None else None
    calls = (
        f"This setup allows at most {max_calls} worker call(s) per task; later calls fail "
        "with exit code 3."
        if max_calls is not None
        else "This setup sets no fixed limit on worker calls."
    )
    text = render_template(
        skill_file(harness.skill),
        {"WORKER_TIMEOUT_MS": str(worker_timeout_ms(harness)), "MAX_CALLS_TEXT": calls},
        folder="skills",
    )
    return text, hashlib.sha256(text.encode()).hexdigest()


def effective_skill_invocation(harness: HarnessProfile) -> str | None:
    if harness.skill is None:
        return None
    return harness.skill_invocation or "slash"


def skill_prompt(harness: HarnessProfile) -> str | None:
    """System-prompt line asking for the skill (``skill_invocation: system_prompt``)."""
    if effective_skill_invocation(harness) != "system_prompt":
        return None
    return f"Use the /{harness.skill} skill for this task."


def render_subagent(name: str, agent: SubagentDef) -> str:
    """Claude Code subagent file (YAML front matter; JSON strings are valid YAML)."""
    lines = ["---", f"name: {name}", f"description: {json.dumps(agent.description)}"]
    if agent.tools is not None:
        lines.append(f"tools: {json.dumps(', '.join(agent.tools))}")
    lines += ["---", "", agent.prompt.strip(), ""]
    return "\n".join(lines)


def delegation_note(harness: HarnessProfile) -> str | None:
    """Delegation text for the system prompt; none when a skill carries it."""
    subagents = harness.subagents
    if subagents is None or harness.skill is not None:
        return None
    if subagents.instructions:
        return subagents.instructions
    if subagents.runner == "opencode":
        return (
            "You can delegate self-contained coding subtasks to an OpenCode worker by "
            'running `opencode-worker "<complete instructions>"` with the Bash tool from '
            "the directory it should work in (or `opencode-worker -f -` with the "
            "instructions in a quoted heredoc). The worker edits files there and prints its "
            "answer. Give it everything it needs in the instructions, then review its "
            "changes before you finish."
        )
    if subagents.agents:
        names = ", ".join(sorted(subagents.agents))
        return f"Delegate self-contained subtasks to your subagents ({names}) with the Task tool."
    return "Delegate self-contained subtasks to subagents with the Task tool."


def check_options(harness: HarnessProfile) -> None:
    """Reject ``options`` that ``inspect_swe.claude_code`` does not take or agenteval sets."""
    _check_options(harness, claude_code, RESERVED_OPTIONS)


def worker_model(profile: ModelProfile) -> Model:
    return build_model(profile)


def agent_kwargs(
    cell: MatrixCell,
    *,
    user: str,
    system_prompt: str | None,
    env: Mapping[str, str],
    worker: Model | None = None,
    bridged_tools: Sequence[BridgedToolsSpec] = (),
) -> dict[str, Any]:
    """Keyword arguments for ``inspect_swe.claude_code``.

    ``worker`` is the subagent model (``cell.subagent_model``), resolved by the caller
    inside the eval so its provider arguments apply.
    """
    harness = cell.harness
    check_reserved(harness, RESERVED_OPTIONS)
    extra: dict[str, Any] = {}
    subagent_model, aliases = subagent_routing(harness, cell.subagent_model, worker)
    if subagent_model is not None:
        extra["subagent_model"] = subagent_model
    if aliases:
        extra["model_aliases"] = aliases
    if bridged_tools:
        extra["bridged_tools"] = list(bridged_tools)
    return factory_kwargs(
        cell,
        prompts=(
            harness.system_prompt,
            system_prompt,
            delegation_note(harness),
            skill_prompt(harness),
        ),
        extra=extra,
        user=user,
        env=env,
    )


def subagent_routing(
    harness: HarnessProfile, subagent: ModelProfile | None, worker: Model | None
) -> tuple[str | None, dict[str, str | Model]]:
    """``(subagent_model, model_aliases)`` for inspect_swe and the bridge.

    ``worker`` is the subagent model resolved inside the eval (provider args applied).
    """
    subagents = harness.subagents
    if subagents is None:
        return None, {}
    if worker is None or subagent is None:
        raise ValueError(f"harness '{harness.name}': subagent model not resolved")
    if subagents.runner == "claude_code":
        # inspect_swe derives the routing alias from this name; the alias below
        # replaces its argument-less model with ours (provider args included)
        return subagent.inspect_model, {worker.name: worker}
    return None, {name: worker for name in worker_aliases(worker_model_id(subagent))}


async def _write_user_file(sbox: SandboxEnvironment, user: str, path: str, content: str) -> None:
    result = await sbox.exec(
        ["sh", "-c", 'mkdir -p "$(dirname "$1")" && cat >"$1"', "sh", path],
        input=content,
        user=user,
    )
    if not result.success:
        raise RuntimeError(f"cannot write {path} as '{user}': {result.stderr.strip()}")


@solver
def install_agent(cell: MatrixCell, user: str | None = None) -> Solver:
    """Install pinned Claude Code + its sandbox wrapper, and the configured subagents."""
    run_user = user or cell.environment.agent_user
    harness = cell.harness

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if cell.subscription:
            # imported here: that module builds on this one
            from agenteval.harnesses.claude_code_subscription import install_subscription

            await install_subscription(sandbox(), cell, run_user)
            return state
        await install_claude(sandbox(), harness, run_user, subagent_model=cell.subagent_model)
        return state

    return solve


async def install_claude(
    sbox: SandboxEnvironment,
    harness: HarnessProfile,
    run_user: str,
    *,
    subagent_model: ModelProfile | None = None,
    seed_settings: bool = True,
    write_subagents: bool = True,
    write_skills: bool = True,
) -> str:
    """Install Claude Code (see ``install_agent``); returns the binary inspect_swe resolved.

    ``subagent_model`` is the resolved worker model (needed for ``runner: opencode``).
    ``seed_settings``/``write_subagents``/``write_skills`` write into the user's
    ``~/.claude``; dev sessions turn them off and pass settings and agents on the
    command line.
    """
    binary = await ensure_agent_binary_installed(
        claude_code_binary_source(), harness.version, run_user, sbox
    )
    await install_wrapper(
        sbox,
        command="claude",
        binary=binary,
        wrapper=CLAUDE_WRAPPER,
        marker=WRAPPER_MARKER,
        render=render_wrapper,
        run_user=run_user,
    )

    home = await user_home(sbox, run_user)
    if seed_settings:
        await _write_user_file(sbox, run_user, f"{home}/.claude/settings.json", SEEDED_SETTINGS)
    if harness.skill is not None and write_skills:
        text, _ = render_skill(harness)
        path = f"{home}/{SKILLS_DIR}/{skill_file(harness.skill)}"
        await _write_user_file(sbox, run_user, path, text)
    subagents = harness.subagents
    if subagents is not None and subagents.runner == "claude_code" and write_subagents:
        for name, agent in subagents.agents.items():
            path = f"{home}/.claude/agents/{name}.md"
            await _write_user_file(sbox, run_user, path, render_subagent(name, agent))
    elif subagents is not None and subagents.runner == "opencode":
        if subagent_model is None:
            raise ValueError(f"harness '{harness.name}': subagent model not resolved")
        oc_binary, dep_dirs = await ensure_opencode_setup(
            sbox, subagents.opencode_version, run_user
        )
        script = render_worker(
            oc_binary,
            list(dep_dirs),
            settings=subagents,
            model=subagent_model,
            log=f"{home}/{WORKER_LOG}",
            bash_timeout_ms=worker_bash_timeout_ms(harness),
        )
        await install_root_file(sbox, OPENCODE_WORKER, script)
    return binary


def slash_prefixed(state: TaskState, skill: str) -> None:
    """Start the prompt with ``/<skill> `` (headless skill invocation): the first user
    message after the last assistant message, which is where inspect_swe's prompt starts."""
    start = next(
        (
            i + 1
            for i in range(len(state.messages) - 1, -1, -1)
            if isinstance(state.messages[i], ChatMessageAssistant)
        ),
        0,
    )
    prefix = f"/{skill} "
    for i in range(start, len(state.messages)):
        message = state.messages[i]
        if not isinstance(message, ChatMessageUser):
            continue
        content: str | list[Content]
        if isinstance(message.content, str):
            content = prefix + message.content
        else:
            content = list(message.content)
            for j, part in enumerate(content):
                if isinstance(part, ContentText):
                    content[j] = part.model_copy(update={"text": prefix + part.text})
                    break
            else:
                content.insert(0, ContentText(text=prefix.rstrip()))
        state.messages[i] = message.model_copy(update={"content": content})
        return


async def mode_metadata(sbox: SandboxEnvironment, cell: MatrixCell) -> dict[str, Any]:
    """``METADATA_MODE`` value: the mode, the skill and the worker settings in effect."""
    harness = cell.harness
    skill_sha256 = render_skill(harness)[1] if harness.skill is not None else None
    worker: dict[str, Any] | None = None
    subagents = harness.subagents
    if subagents is not None and subagents.runner == "opencode":
        script = await sbox.read_file(OPENCODE_WORKER)
        worker = {
            "sha256": hashlib.sha256(script.encode()).hexdigest(),
            "time_limit": subagents.time_limit,
            "quiet_limit": subagents.quiet_limit,
            "max_calls": subagents.max_calls,
            "model_id": worker_model_id(cell.subagent_model) if cell.subagent_model else None,
        }
    return {
        "mode": harness.mode,
        "skill": harness.skill,
        "skill_sha256": skill_sha256,
        "skill_invocation": effective_skill_invocation(harness),
        "worker": worker,
    }


@solver
def run_agent(
    cell: MatrixCell,
    user: str | None = None,
    system_prompt: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> Solver:
    """Run Claude Code; built per sample so ambient canaries reach its env."""
    run_user = user or cell.environment.agent_user

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if cell.subscription:
            from agenteval.harnesses.claude_code_subscription import run_subscription

            return await run_subscription(
                state, cell, run_user=run_user, system_prompt=system_prompt, extra_env=extra_env
            )
        state.metadata[constants.METADATA_MODE] = await mode_metadata(sandbox(), cell)
        if cell.harness.skill is not None and effective_skill_invocation(cell.harness) == "slash":
            slash_prefixed(state, cell.harness.skill)
        env = agent_env(cell, state.store.get(constants.STORE_CANARIES), extra_env)
        worker = worker_model(cell.subagent_model) if cell.subagent_model else None
        agent: Agent = claude_code(
            **agent_kwargs(
                cell,
                user=run_user,
                system_prompt=system_prompt,
                env=env,
                worker=worker,
                bridged_tools=developer_bridge(cell, state),
            )
        )
        return await as_solver(agent)(state, generate)

    return solve
