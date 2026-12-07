"""OpenCode harness: pinned install via inspect_swe, wrapped by the inner sandbox.

``install_agent`` installs the pinned OpenCode release with inspect_swe's
installer and puts a root-owned wrapper at ``/usr/local/bin/opencode`` that runs
the real binary through ``constants.SANDBOX_EXEC``. ``run_agent`` then starts
``inspect_swe.opencode(version="sandbox")``, whose ``which opencode`` lookup
resolves to that wrapper, so every OpenCode process (and everything it spawns)
lives inside the inner sandbox while the Inspect model bridge stays outside.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping, Sequence
from typing import Any

from inspect_ai.agent import Agent, BridgedToolsSpec, as_solver
from inspect_ai.model import ChatMessageUser
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import SandboxEnvironment, sandbox
from inspect_swe import opencode
from inspect_swe._opencode.agentbinary import ensure_opencode_setup

from agenteval import constants
from agenteval.config import HarnessProfile, MatrixCell
from agenteval.developer import developer_bridge
from agenteval.harnesses.common import agent_env, check_reserved, factory_kwargs, install_wrapper
from agenteval.harnesses.common import check_options as _check_options
from agenteval.harnesses.sandbox_exec import render_template
from agenteval.review import (
    INSTRUCTIONS,
    ReviewSession,
    findings_message,
    review_bridge,
    review_session,
)

OPENCODE_WRAPPER = "/usr/local/bin/opencode"
WRAPPER_MARKER = "agenteval opencode wrapper"

RESERVED_OPTIONS = frozenset({"version", "user", "env", "sandbox", "bridged_tools"})
"""inspect_swe.opencode arguments owned by the harness (not settable via ``options``)."""
HEADER_TIMEOUT_MS = 3_600_000
"""OpenCode's wait for response headers (1 h; its default is 300 s). The bridge's chat
completions route sends headers only once Inspect has the whole reply, which includes a
gateway call's deadline (``connection.attempt_timeout``) and rate-limit backoff. At the
default, OpenCode gives up after 300 s and sends the turn again while the first call is still
running (checked with OpenCode 1.19.3)."""


def render_wrapper(binary: str) -> str:
    return render_template(
        "opencode-wrapper.sh",
        {"SANDBOX_EXEC": shlex.quote(constants.SANDBOX_EXEC), "BINARY": shlex.quote(binary)},
    )


def check_options(harness: HarnessProfile) -> None:
    """Reject ``options`` that ``inspect_swe.opencode`` does not take or agenteval sets."""
    _check_options(harness, opencode, RESERVED_OPTIONS)


def agent_kwargs(
    cell: MatrixCell,
    *,
    user: str,
    system_prompt: str | None,
    env: Mapping[str, str],
    bridged_tools: Sequence[BridgedToolsSpec] = (),
) -> dict[str, Any]:
    """Keyword arguments for ``inspect_swe.opencode``."""
    harness = cell.harness
    check_reserved(harness, RESERVED_OPTIONS)
    extra: dict[str, Any] = {}
    agent_env = dict(env)
    cli_model = harness.agent_model or cell.model.agent_models.get(harness.agent)
    provider = "anthropic"
    if cli_model:
        extra["opencode_model"] = cli_model
        # OpenCode refuses to start a provider without its key variable. Requests go
        # to the Inspect bridge, so a placeholder is enough; real keys stay on the host.
        provider = cli_model.split("/", 1)[0] if "/" in cli_model else "anthropic"
        agent_env.setdefault(f"{provider.upper().replace('-', '_')}_API_KEY", "sk-none")
    # merged over the config inspect_swe writes (which sets the provider's baseURL)
    agent_env.setdefault(
        "OPENCODE_CONFIG_CONTENT",
        json.dumps({"provider": {provider: {"options": {"headerTimeout": HEADER_TIMEOUT_MS}}}}),
    )
    if bridged_tools:
        extra["bridged_tools"] = list(bridged_tools)
    return factory_kwargs(
        cell,
        prompts=(harness.system_prompt, system_prompt),
        extra=extra,
        user=user,
        env=agent_env,
    )


def opencode_agent(
    cell: MatrixCell,
    *,
    user: str,
    system_prompt: str | None,
    env: Mapping[str, str],
    bridged_tools: Sequence[BridgedToolsSpec] = (),
) -> Agent:
    return opencode(
        **agent_kwargs(
            cell, user=user, system_prompt=system_prompt, env=env, bridged_tools=bridged_tools
        )
    )


@solver
def install_agent(cell: MatrixCell, user: str | None = None) -> Solver:
    """Install the pinned OpenCode and the ``/usr/local/bin/opencode`` sandbox wrapper."""
    run_user = user or cell.environment.agent_user
    version = cell.harness.version

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        await install_opencode(sandbox(), version, run_user)
        if cell.claude_in_sandbox:
            # imported here: that module imports the Claude Code harness
            from agenteval.harnesses.claude_code_subscription import install_helper_claude

            await install_helper_claude(sandbox(), cell, run_user)
        return state

    return solve


async def install_opencode(
    sbox: SandboxEnvironment, version: str, run_user: str
) -> tuple[str, list[str]]:
    """Install OpenCode and its wrapper (see ``install_agent``).

    Returns the binary inspect_swe resolved (the real binary for pinned versions)
    and the dependency bin directories (node, ripgrep).
    """
    binary, dep_dirs = await ensure_opencode_setup(sbox, version, run_user)
    await install_wrapper(
        sbox,
        command="opencode",
        binary=binary,
        wrapper=OPENCODE_WRAPPER,
        marker=WRAPPER_MARKER,
        render=render_wrapper,
        run_user=run_user,
    )
    return binary, list(dep_dirs)


@solver
def run_agent(
    cell: MatrixCell,
    user: str | None = None,
    system_prompt: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> Solver:
    """Run OpenCode; the agent is built per sample so ambient canaries reach its env."""
    run_user = user or cell.environment.agent_user

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        reviewer = cell.harness.reviewer
        state.metadata[constants.METADATA_MODE] = {
            "mode": cell.harness.mode,
            "skill": None,
            "skill_sha256": None,
            "skill_invocation": None,
            "worker": None,
            "reviewer": (
                {"model": cell.reviewer_model.name if cell.reviewer_model else None}
                | reviewer.model_dump()
                if reviewer is not None
                else None
            ),
        }
        env = agent_env(cell, state.store.get(constants.STORE_CANARIES), extra_env)
        session = review_session(cell, state)
        tools = developer_bridge(cell, state) + review_bridge(session)
        prompts = [system_prompt, INSTRUCTIONS if session is not None else None]
        agent = opencode_agent(
            cell,
            user=run_user,
            system_prompt="\n\n".join(p for p in prompts if p) or None,
            env=env,
            bridged_tools=tools,
        )
        if session is not None:
            await session.start()
        state = await as_solver(agent)(state, generate)
        if session is None:
            return state
        return await review_hook(state, generate, session, agent)

    return solve


async def review_hook(
    state: TaskState, generate: Generate, session: ReviewSession, agent: Agent
) -> TaskState:
    """The claude-reviews mode's hook layer: while the agent finished with code no review
    has seen (and the review limit allows), review it and, on findings, continue the
    agent's OpenCode session with them. An approval, or a finish without new changes, ends
    the loop."""
    while await session.needs_review():
        text, verdict = await session.review("hook")
        if verdict is None or verdict == "approve":
            break
        state.messages.append(ChatMessageUser(content=findings_message(text)))
        state = await as_solver(agent)(state, generate)
    return state
