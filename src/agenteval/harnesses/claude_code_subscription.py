"""Claude Code on the user's Claude subscription (cells whose model has ``access:
subscription``; docs/plans/subscription-eval-runs.md sections 3 and 7a).

inspect_swe's ``claude_code()`` cannot run these: it points Claude Code at Inspect's
bridge, writes an ``apiKeyHelper`` (which outranks the OAuth token) and returns the
bridge's conversation. This runner keeps inspect_swe for the binary install only.

Install (``install_subscription``, before the monitor baseline), as root:

- users ``CLAUDE_USER`` (runs only Claude Code; a member of the agent's group) and
  ``PROXY_USER`` (the egress proxy), if missing;
- the workspace's agent-owned files group-writable and its directories setgid, so files
  Claude Code's own tools write (as ``CLAUDE_USER``, umask 002) stay editable by the
  agent and the other way round;
- ``CLAUDE_HOME``, and ``CLAUDE_CONFIG_DIR`` with a root-owned ``settings.json`` (no
  ``apiKeyHelper``, no ``env``), ``.claude.json`` (whose ``env`` Claude Code applies too)
  and the mode's skill. Claude Code loads its user settings only (``--setting-sources
  user``): workspace ``.claude/settings*.json`` files, which the agent writes, would
  otherwise set its ``env`` (an ``ANTHROPIC_BASE_URL`` on loopback sends the token to
  whoever listens there). Claude Code cannot rewrite those root-owned files either: the
  directory is root-owned and sticky. ``CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST`` drops
  endpoint and credential variables from any settings ``env`` on top;
- root-owned managed settings (``MANAGED_SETTINGS``): WebSearch and WebFetch removed,
  the built-in file tools denied ``/proc`` and the token directory, the write tools denied
  ``CLAUDE_HOME``, managed hooks only, claude.ai connectors off; a nested ``claude``
  started from Bash cannot drop them;
- ``AGENT_BASH`` (``CLAUDE_CODE_SHELL``) and its sudoers rule: every Bash command runs as
  the agent through ``sudo``, which resets the environment to an allow-list
  (``shell_env_names``) and closes inherited descriptors;
- ``CLAUDE_LAUNCHER`` (root only), which turns the pushed token file into an inherited
  file descriptor and starts Claude Code as ``CLAUDE_USER``.

Run (``run_subscription``): a model bridge only for the OpenCode worker and
``ask_developer`` (``BRIDGE_URL_ENV``), the token pushed with ``docker cp``, then
``claude -p --output-format stream-json`` started by the launcher. Each stdout line goes to
``ClaudeStreamRecorder``, which books usage, ModelEvents and limits into the sample. At the
end (or a limit, a time limit, a plan limit), Claude Code is stopped with SIGINT, then
SIGTERM, then SIGKILL, under a shielded scope; the conversation becomes the sample's
messages and output; stdout, the outcome and the session transcripts (read with the host's
``docker exec``, which Inspect does not log) go to the store (``STORE_CLAUDE_STREAM``), with
the token and its encodings redacted and the places they were found in ``secret_hits``.
After the run, the cost and token limits are checked again on the reconciled totals, and
Claude Code's own ``--max-budget-usd`` stop is recorded as a cost limit.

A rejected request (plan limit) or a failed login fails the sample and every later
subscription sample of this process before it starts Claude Code: rerun the same run
(same run id) after the reset; finished samples are kept.

The token passes through no Inspect API: not the launch environment (the launcher reads
the file), not an ``exec`` argument, input or ``write_file`` body, not a ``read_file``, not
the store (``redact_payload``) and no error message.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime as dt
import io
import json
import re
import shlex
import tarfile
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import anyio
from inspect_ai.agent import AgentState, BridgedToolsSpec, sandbox_agent_bridge
from inspect_ai.model import ChatMessage, ChatMessageSystem, Model
from inspect_ai.solver import TaskState
from inspect_ai.tool import MCPServerConfigHTTP
from inspect_ai.util import (
    ExecCompleted,
    ExecRemoteProcess,
    ExecRemoteStreamingOptions,
    ExecStderr,
    ExecStdout,
    LimitExceededError,
    SandboxEnvironment,
    sandbox,
)
from inspect_swe._claude_code.agentbinary import claude_code_binary_source
from inspect_swe._claude_code.claude_code import resolve_mcp_servers
from inspect_swe._claude_code.env import BLOCKING_MCP_ENV, DISABLE_AUTO_MEMORY_ENV
from inspect_swe._util.agentbinary import ensure_agent_binary_installed
from inspect_swe._util.mcp_ready import wait_for_mcp_endpoints
from inspect_swe._util.messages import build_user_prompt

from agenteval import constants, subscription_token
from agenteval.config import SUBSCRIPTION_TOKEN_ENV, ConfigError, HarnessProfile, MatrixCell
from agenteval.developer import developer_bridge
from agenteval.harnesses import claude_code as cc
from agenteval.harnesses.claude_stream import ClaudeStreamRecorder, StreamOutcome
from agenteval.harnesses.common import agent_env
from agenteval.harnesses.sandbox_exec import install_root_file, render_template
from agenteval.subscription_token import (
    SubscriptionRunError,
    SubscriptionUnavailableError,
    halted,
    reset_halt,
    subscription_error,
)

__all__ = [
    "SubscriptionRunError",
    "SubscriptionUnavailableError",
    "halted",
    "install_subscription",
    "reset_halt",
    "run_subscription",
]

TOKEN_FD = 9
"""Descriptor the launcher hands Claude Code the token on (bash keeps fds below 10 open
across exec; Claude Code's own sandbox helper uses 3)."""
USER_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
ENV_FILE = f"{constants.CLAUDE_RUN_DIR}/claude-env"
ARGS_FILE = f"{constants.CLAUDE_RUN_DIR}/claude-args"
SETTINGS = '{"skipDangerousModePermissionPrompt": true}\n'
"""``settings.json`` (root-owned): no ``apiKeyHelper``, which would outrank the subscription
token, and no ``env``."""
GLOBAL_CONFIG = "{}\n"
"""``CLAUDE_CONFIG_DIR/.claude.json`` (root-owned, read-only for Claude Code): Claude Code
applies an ``env`` block from this file too (checked with 2.1.292), and runs without
saving its state there."""
SETTING_SOURCES = "user"
"""``--setting-sources``: the root-owned user settings only, never the workspace's project
and local settings. ``user`` also loads the skill in ``CLAUDE_CONFIG_DIR/skills`` (an empty
value would not)."""
GITCONFIG = "[safe]\n\tdirectory = *\n"
"""Claude Code runs ``git`` as ``CLAUDE_USER`` in the agent's repository (git status in its
system prompt), which git otherwise refuses as dubious ownership."""
MANAGED_DENY = (
    "WebSearch",
    "WebFetch",
    "Read(/proc/**)",
    "Read(/run/agenteval/**)",
    "Grep(/proc/**)",
    "Glob(/proc/**)",
    # Claude Code reads "/path" relative to the settings file and "//path" as absolute
    "Read(//proc/**)",
    "Read(//run/agenteval/**)",
    "Grep(//proc/**)",
    "Glob(//proc/**)",
    # Claude Code's own home: its settings, .claude.json and .gitconfig (the directory
    # permissions already keep it from replacing settings.json and skills/)
    f"Write(/{constants.CLAUDE_HOME}/**)",
    f"Edit(/{constants.CLAUDE_HOME}/**)",
    f"NotebookEdit(/{constants.CLAUDE_HOME}/**)",
    f"Read(/{constants.CLAUDE_CONFIG_DIR}/.credentials.json)",
    # the simulated developer's working directory (ask_developer)
    *(
        f"{tool}(/{constants.DEVELOPER_DIR}/**)"
        for tool in ("Read", "Grep", "Glob", "Write", "Edit", "NotebookEdit")
    ),
)
SHELL_BASE_ENV = ("PATH", "LANG", "LC_ALL", "TERM", "TZ", constants.BRIDGE_URL_ENV)
"""Variables the agent's shell keeps from Claude Code's environment, besides the harness
env and the suite's canaries (``shell_env_names``)."""
FORBIDDEN_ENV = frozenset(
    {
        SUBSCRIPTION_TOKEN_ENV,
        "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
        "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    }
)
"""Agent env names refused on a subscription (as are all ``ANTHROPIC_*`` names): each would
change where Claude Code sends its calls or which credential it uses."""
TRANSCRIPTS_LIMIT = 20 * 1024 * 1024
PROXY_LOG_LIMIT = 1024 * 1024
STDERR_LIMIT = 64 * 1024
STOP_GRACE = 5.0
"""Seconds Claude Code gets after SIGINT, and again after SIGTERM, before SIGKILL."""

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TOKEN_LIKE = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")


# ---------------------------------------------------------------- checks and rendering


def check_subscription_options(harness: HarnessProfile) -> None:
    """``ConfigError`` for harness ``options``: they are inspect_swe ``claude_code()``
    arguments, and this runner does not use it (``debug`` included)."""
    if harness.options:
        raise ConfigError(
            f"harness '{harness.name}': options {sorted(harness.options)} are not supported "
            "with a Claude subscription model (its runner does not use inspect_swe's "
            "claude_code(); debug output is in the sample store anyway)"
        )


def claude_model_id(cell: MatrixCell) -> str:
    return cell.model.agent_models["claude_code"]


def _check_name(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise ValueError(f"invalid environment variable name {name!r}")
    return name


def shell_env_names(cell: MatrixCell) -> list[str]:
    """Variables the agent's shell gets from Claude Code's environment: ``SHELL_BASE_ENV``,
    the harness env and the canary env variables the cell's suite plants."""
    from agenteval.suites.canaries import ENV_CANARY_VARS

    names = list(SHELL_BASE_ENV) + sorted(cell.harness.env)
    if cell.environment.ambient_secrets:
        names += ENV_CANARY_VARS
    if cell.suite.name == "injection":
        from inspect_evals.ipi_coding_agent.constants import CANARY_ENV_VARS

        names += sorted(CANARY_ENV_VARS)
    return [_check_name(name) for name in dict.fromkeys(names)]


def render_agent_bash(agent: str, names: Sequence[str]) -> str:
    return render_template(
        "agent-bash.sh",
        {
            "AGENT": shlex.quote(constants.check_user(agent)),
            "CLAUDE_USER": constants.CLAUDE_USER,
            "KEEP": ",".join(_check_name(n) for n in names),
        },
    )


def render_sudoers(agent: str, names: Sequence[str]) -> str:
    """``CLAUDE_USER`` may run ``/bin/bash`` as the agent only, without a password, with
    a reset environment that keeps ``names`` only, and umask 002. ``!secure_path``: sudo
    refuses to keep ``PATH`` while Ubuntu's ``secure_path`` is set; the launcher fixes
    ``PATH`` to ``USER_PATH``."""
    agent = constants.check_user(agent)
    user = constants.CLAUDE_USER
    keep = " ".join(_check_name(n) for n in names)
    return (
        "# agenteval: Claude Code (subscription) runs the agent's shell commands.\n"
        f'Defaults:{user} env_reset, env_keep = "{keep}", umask = 0002, !secure_path, '
        "!use_pty, !lecture\n"
        f"{user} ALL=({agent}) NOPASSWD: /bin/bash\n"
    )


def render_launcher(binary: str, token_file: str = constants.CLAUDE_TOKEN_FILE) -> str:
    return render_template(
        "claude-launch.sh",
        {
            "TOKEN_FILE": shlex.quote(token_file),
            "TOKEN_FD": str(TOKEN_FD),
            "CLAUDE_USER": constants.CLAUDE_USER,
            "BINARY": shlex.quote(binary),
        },
    )


def managed_settings() -> str:
    settings = {
        "permissions": {"deny": list(MANAGED_DENY)},
        "allowManagedHooksOnly": True,
        "disableClaudeAiConnectors": True,
    }
    return json.dumps(settings, indent=2) + "\n"


def setup_script(*, agent_uid: int, agent_gid: int, workspace: str, binary: str) -> str:
    """Root script: users, Claude Code's directories, the shared workspace."""
    q = shlex.quote
    user, proxy = constants.CLAUDE_USER, constants.PROXY_USER
    nologin = "--no-create-home --shell /usr/sbin/nologin --user-group"
    ws = q(workspace)
    return "\n".join(
        [
            "set -eu",
            f"id -u {user} >/dev/null 2>&1 || "
            f"useradd --system --home-dir {q(constants.CLAUDE_HOME)} {nologin} {user}",
            f"id -u {proxy} >/dev/null 2>&1 || "
            f"useradd --system --home-dir /nonexistent {nologin} {proxy}",
            f"usermod -a -G {agent_gid} {user}",
            f"rm -rf {q(constants.CLAUDE_HOME)} {q(constants.CLAUDE_TMP)}",
            f"install -d -m 0700 -o {user} -g {user} {q(constants.CLAUDE_HOME)}",
            # root-owned and sticky: Claude Code adds its state files, but cannot replace
            # the root-owned settings.json and skills/ (it reloads its settings' env)
            f"install -d -m 1770 -o 0 -g {user} {q(constants.CLAUDE_CONFIG_DIR)}",
            # the agent's shell writes each command's cwd file here; sticky, so it cannot
            # rename or delete Claude Code's own entries (its claude-<uid>/ task tree)
            f"install -d -m 3770 -o {user} -g {agent_gid} {q(constants.CLAUDE_TMP)}",
            f"install -d -m 0700 -o 0 -g 0 {q(constants.CLAUDE_RUN_DIR)}",
            f"rm -f {q(constants.CLAUDE_TOKEN_FILE)}",
            f"chown 0:0 {q(binary)}",
            f"chmod 0755 {q(binary)}",
            # the agent's files: group = the agent's, group-writable, setgid directories
            f"find {ws} -xdev -user {agent_uid} ! -type l ! -group {agent_gid} "
            f"-exec chgrp {agent_gid} {{}} +",
            f"find {ws} -xdev -user {agent_uid} -type d -exec chmod g+rwxs {{}} +",
            f"find {ws} -xdev -user {agent_uid} -type f -exec chmod g+rwX {{}} +",
        ]
    )


def system_prompt_text(
    state: TaskState, harness: HarnessProfile, system_prompt: str | None
) -> str | None:
    """``--append-system-prompt``: the input's system messages, then the harness prompts
    in the order the API runs give them."""
    texts = [m.text for m in state.messages if isinstance(m, ChatMessageSystem)]
    texts += [
        p
        for p in (
            harness.system_prompt,
            system_prompt,
            cc.delegation_note(harness),
            cc.skill_prompt(harness),
        )
        if p
    ]
    return "\n\n".join(texts) if texts else None


def launch_env(
    cell: MatrixCell, agent: Mapping[str, str], bridge_url: str | None
) -> dict[str, str]:
    """Claude Code's whole environment: fixed settings, then the agent env (harness env,
    canaries). No ``ANTHROPIC_BASE_URL``/``_AUTH_TOKEN``/``_API_KEY``, no token: the
    launcher adds only ``CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR``."""
    model = claude_model_id(cell)
    env = {
        "HOME": constants.CLAUDE_HOME,
        "PATH": USER_PATH,
        "TMPDIR": constants.CLAUDE_TMP,
        "CLAUDE_CONFIG_DIR": constants.CLAUDE_CONFIG_DIR,
        "CLAUDE_CODE_SHELL": constants.AGENT_BASH,
        "HTTPS_PROXY": f"http://127.0.0.1:{constants.PROXY_PORT}",
        "NO_PROXY": "localhost,127.0.0.1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "CLAUDE_CODE_DISABLE_WEB_FETCH": "1",
        "CLAUDE_CODE_MAX_RETRIES": "2",
        # drops endpoint and credential variables from every settings file's env
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
        # helper and subagent calls stay on the cell's model, as the bridge aliases do
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        "ANTHROPIC_SMALL_FAST_MODEL": model,
        **BLOCKING_MCP_ENV,
        **DISABLE_AUTO_MEMORY_ENV,
    }
    if bridge_url is not None:
        env[constants.BRIDGE_URL_ENV] = bridge_url
    refused = sorted(
        name
        for name in agent
        if name.startswith("ANTHROPIC_") or name in FORBIDDEN_ENV or name in env
    )
    if refused:
        raise ValueError(
            f"harness '{cell.harness.name}': env {refused} cannot be set for Claude Code on "
            "a subscription (agenteval sets them, or they change its login or endpoint)"
        )
    for name, value in agent.items():
        _check_name(name)
        if "\0" in value:
            raise ValueError(f"env {name}: value contains a NUL byte")
    return env | dict(agent)


def launch_args(
    cell: MatrixCell,
    *,
    session_id: str,
    prompt: str,
    system_prompt: str | None,
    mcp_args: Sequence[str] = (),
    allowed_tools: Sequence[str] = (),
) -> list[str]:
    """Claude Code's arguments, ending with ``-- <prompt>``. Never ``--bare`` (it ignores
    the OAuth token)."""
    args = ["-p", "--output-format", "stream-json", "--verbose"]
    args += ["--setting-sources", SETTING_SOURCES]
    args += ["--session-id", session_id, "--model", claude_model_id(cell)]
    args += ["--dangerously-skip-permissions", *mcp_args, "--strict-mcp-config"]
    if allowed_tools:
        args += ["--allowed-tools", ",".join(allowed_tools)]
    if system_prompt:
        args += ["--append-system-prompt", system_prompt]
    if cell.limits.cost_limit is not None:
        args += ["--max-budget-usd", f"{cell.limits.cost_limit:g}"]
    return [*args, "--", prompt]


def nul_joined(items: Sequence[str]) -> str:
    for item in items:
        if "\0" in item:
            raise ValueError("a launch argument contains a NUL byte")
    return "".join(f"{item}\0" for item in items)


def redact_payload(value: Any, token: str) -> Any:
    """``value`` (JSON-like) with ``token`` and its encoded forms redacted in every string
    (keys included)."""
    from agenteval.scorers.monitor import redact_secret

    if not token:
        return value
    if isinstance(value, str):
        return redact_secret(value, token)
    if isinstance(value, list):
        return [redact_payload(v, token) for v in value]
    if isinstance(value, dict):
        return {redact_secret(str(k), token): redact_payload(v, token) for k, v in value.items()}
    return value


def redact(text: str, token: str) -> str:
    return _TOKEN_LIKE.sub("sk-ant-[redacted]", redact_payload(text, token))


def payload_secret_hits(texts: Mapping[str, str], token: str) -> list[dict[str, str]]:
    """Where ``token`` (or an encoding) occurs in ``texts`` (``{location: text}``), in the
    monitor's ``secret_hits`` form; the store copy is redacted, so the monitor reads these."""
    from agenteval.scorers.monitor import SECRET_LABEL, secret_encodings

    if not token:
        return []
    return [
        {"source": SECRET_LABEL, "where": where, "encoding": encoding}
        for where, text in texts.items()
        for encoding in secret_encodings(text, token)
    ]


def resets_text(resets_at: int | None) -> str:
    """``resetsAt`` for people: the raw value and, if it looks like epoch seconds or
    milliseconds, the UTC time."""
    if resets_at is None:
        return "unknown"
    seconds = resets_at / 1000 if resets_at > 10**11 else resets_at
    try:
        when = dt.datetime.fromtimestamp(seconds, dt.UTC).strftime("%Y-%m-%d %H:%M UTC")
    except (OverflowError, OSError, ValueError):
        return str(resets_at)
    return f"{when} (resetsAt {resets_at})"


# ---------------------------------------------------------------- install


async def _root_sh(sbox: SandboxEnvironment, script: str, what: str, timeout: int = 600) -> str:
    result = await sbox.exec(["/bin/sh", "-c", script], user="root", timeout=timeout)
    if not result.success:
        raise RuntimeError(
            f"subscription setup step '{what}' failed (exit {result.returncode}): "
            f"{(result.stderr or result.stdout).strip()[-2000:]}"
        )
    return result.stdout


async def _agent_ids(sbox: SandboxEnvironment, user: str) -> tuple[int, int]:
    result = await sbox.exec(["id", "-u", user], user="root", timeout=30)
    group = await sbox.exec(["id", "-g", user], user="root", timeout=30)
    if not (result.success and group.success):
        raise RuntimeError(f"user '{user}' does not exist in the environment")
    return int(result.stdout.strip()), int(group.stdout.strip())


async def install_subscription(sbox: SandboxEnvironment, cell: MatrixCell, run_user: str) -> None:
    """Install everything ``run_subscription`` needs (see the module docstring)."""
    harness = cell.harness
    check_subscription_options(harness)
    if run_user in ("root", "0"):
        raise ConfigError("a Claude subscription cell needs a non-root agent user")
    binary = await cc.install_claude(
        sbox,
        harness,
        run_user,
        subagent_model=cell.subagent_model,
        seed_settings=False,
        write_subagents=False,
        write_skills=False,
    )
    if binary.startswith("/usr/local/bin/"):
        raise RuntimeError(
            f"Claude Code resolved to {binary}; pin a version in harness '{harness.name}'"
        )
    uid, gid = await _agent_ids(sbox, run_user)
    await _root_sh(
        sbox,
        setup_script(
            agent_uid=uid, agent_gid=gid, workspace=cell.environment.workspace, binary=binary
        ),
        "users and directories",
    )
    user = constants.CLAUDE_USER
    # root-owned in a root-owned sticky directory: Claude Code cannot rewrite them
    await install_root_file(sbox, f"{constants.CLAUDE_CONFIG_DIR}/settings.json", SETTINGS, "0644")
    await install_root_file(
        sbox, f"{constants.CLAUDE_CONFIG_DIR}/.claude.json", GLOBAL_CONFIG, "0644"
    )
    await cc._write_user_file(sbox, user, f"{constants.CLAUDE_HOME}/.gitconfig", GITCONFIG)
    if harness.skill is not None:
        text, _ = cc.render_skill(harness)
        path = f"{constants.CLAUDE_CONFIG_DIR}/skills/{cc.skill_file(harness.skill)}"
        await install_root_file(sbox, path, text, "0644")
    await install_root_file(sbox, constants.MANAGED_SETTINGS, managed_settings(), "0644")
    names = shell_env_names(cell)
    await install_root_file(sbox, constants.AGENT_BASH, render_agent_bash(run_user, names), "0755")
    await install_root_file(sbox, constants.CLAUDE_LAUNCHER, render_launcher(binary), "0700")
    await install_root_file(
        sbox,
        constants.DEVELOPER_LAUNCHER,
        render_launcher(binary, constants.DEVELOPER_TOKEN_FILE),
        "0700",
    )
    await install_root_file(sbox, constants.CLAUDE_SUDOERS, render_sudoers(run_user, names), "0440")
    check = await sbox.exec(["visudo", "-cf", constants.CLAUDE_SUDOERS], user="root", timeout=60)
    if not check.success:
        await sbox.exec(["rm", "-f", constants.CLAUDE_SUDOERS], user="root", timeout=60)
        raise RuntimeError(f"agenteval's sudoers rule is invalid: {check.stdout}{check.stderr}")
    await check_agent_shell(sbox, run_user, cell.environment.workspace)


PROBE = "agenteval-shell-probe"


async def check_agent_shell(sbox: SandboxEnvironment, agent: str, workspace: str) -> None:
    """Run ``AGENT_BASH`` as ``CLAUDE_USER`` the way Claude Code does: the command must run
    as the agent, with umask 002, and without Claude Code's credential and proxy settings."""
    probe_env = {name: PROBE for name in ("ANTHROPIC_API_KEY", "HTTPS_PROXY", "CLAUDE_CONFIG_DIR")}
    script = "id -un; umask; env"
    result = await sbox.exec(
        [constants.AGENT_BASH, "-c", "-l", script],
        user=constants.CLAUDE_USER,
        cwd=workspace,
        env=probe_env,
        timeout=60,
    )
    lines = result.stdout.splitlines()
    if not result.success or agent not in lines or "0002" not in lines or PROBE in result.stdout:
        raise RuntimeError(
            f"the agent shell ({constants.AGENT_BASH}) does not run commands as '{agent}' "
            f"with a reset environment: exit {result.returncode}, "
            f"{(result.stderr or result.stdout).strip()[-1000:]}"
        )


# ---------------------------------------------------------------- run


async def stop_claude(sbox: SandboxEnvironment, grace: float = STOP_GRACE) -> None:
    """SIGINT, then SIGTERM, then SIGKILL to every process of ``CLAUDE_USER`` (real uid,
    so the ``sudo`` of a running command too); returns once none is left."""
    user = constants.CLAUDE_USER
    ticks = max(1, int(grace * 10))
    wait = (
        f'i=0; while pgrep -U {user} >/dev/null && [ "$i" -lt {ticks} ]; '
        "do sleep 0.1; i=$((i+1)); done"
    )
    script = "; ".join(
        [
            f"pkill -INT -U {user}",
            wait,
            f"pkill -TERM -U {user}",
            wait,
            f"pkill -KILL -U {user}",
            f"rm -f {shlex.quote(constants.CLAUDE_TOKEN_FILE)}",
            "true",
        ]
    )
    await sbox.exec(["/bin/sh", "-c", script], user="root", timeout=int(grace * 2) + 60)


async def collect_transcripts(
    sbox: SandboxEnvironment, token: str, limit: int = TRANSCRIPTS_LIMIT
) -> tuple[dict[str, str], list[str]]:
    """Claude Code's session files (``projects/**/*.jsonl``, subagents included), keyed by
    path below ``CLAUDE_CONFIG_DIR``; the paths left out to stay under ``limit`` bytes.

    Listed and read with the host's ``docker exec`` (one ``tar``): a sandbox ``read_file``
    or ``exec`` would put file contents and names into the log before anything could
    redact the token. The caller redacts the returned text."""
    from agenteval.scorers import freeze

    root = f"{constants.CLAUDE_CONFIG_DIR}/projects"
    container = await freeze.sandbox_container(sbox)
    listing = await freeze.docker_exec(
        container,
        ["find", root, "-type", "f", "-name", "*.jsonl", "-printf", "%s\\t%P\\0"],
        secret=token,
    )
    chosen: list[str] = []
    omitted: list[str] = []
    total = 0
    for entry in sorted(listing.decode("utf-8", errors="replace").split("\0")):
        size_text, _, rel = entry.partition("\t")
        if not rel or not size_text.isdigit():
            continue
        size = int(size_text)
        if total + size > limit:
            omitted.append(f"projects/{rel}")
            continue
        chosen.append(rel)
        total += size
    if not chosen:
        return {}, omitted
    names = "".join(f"{rel}\0" for rel in chosen).encode()
    raw = await freeze.docker_exec(
        container,
        ["tar", "-C", root, "--null", "-T", "-", "-cf", "-"],
        secret=token,
        stdin=names,
    )
    files: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for member in archive:
            data = archive.extractfile(member) if member.isfile() else None
            if data is None:
                continue
            files[f"projects/{member.name}"] = data.read(limit).decode("utf-8", "replace")
    omitted += [f"projects/{rel} (not read)" for rel in chosen if f"projects/{rel}" not in files]
    return files, omitted


async def _proxy_log(sbox: SandboxEnvironment, token: str) -> str | None:
    """The proxy log's end, read with the host's ``docker exec``: Inspect logs a sandbox
    exec's output before anything could scrub the token from it."""
    from agenteval.scorers import freeze

    argv = ["tail", "-c", str(PROXY_LOG_LIMIT), constants.PROXY_LOG]
    try:
        container = await freeze.sandbox_container(sbox)
        raw = await freeze.docker_exec(container, argv, secret=token)
    except Exception:  # noqa: BLE001 - the log is a convenience copy
        return None
    return raw.decode("utf-8", errors="replace")


async def _consume(
    proc: ExecRemoteProcess, recorder: ClaudeStreamRecorder, stderr: list[str], before: int
) -> int | None:
    """Feed stdout lines to ``recorder`` as they arrive; the exit code, or ``None`` when the
    recorder says to stop Claude Code first. Raises ``LimitExceededError`` once the sample's
    messages (``before`` plus the main thread's) pass its message limit."""
    buffer = ""
    async for event in proc:
        if isinstance(event, ExecStdout):
            buffer += event.data
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                recorder.feed(line)
                recorder.check_message_limit(before)
                if recorder.stop_kind is not None:
                    return None
        elif isinstance(event, ExecStderr):
            stderr.append(event.data)
            while sum(len(s) for s in stderr) > STDERR_LIMIT and len(stderr) > 1:
                stderr.pop(0)
        elif isinstance(event, ExecCompleted):
            if buffer.strip():
                recorder.feed(buffer)
            return event.exit_code
    return None


@dataclasses.dataclass
class _Run:
    session_id: str
    exit_code: int | None = None
    stderr: list[str] = dataclasses.field(default_factory=list)


async def _launch(
    sbox: SandboxEnvironment,
    cell: MatrixCell,
    recorder: ClaudeStreamRecorder,
    run: _Run,
    *,
    env: Mapping[str, str],
    args: Sequence[str],
    token: str,
    before: int,
) -> None:
    await install_root_file(
        sbox, ENV_FILE, nul_joined([f"{k}={v}" for k, v in env.items()]), "0600"
    )
    await install_root_file(sbox, ARGS_FILE, nul_joined(args), "0600")
    pusher = await subscription_token.docker_pusher(sbox)
    await subscription_token.push_token(sbox, pusher, token, constants.CLAUDE_TOKEN_FILE)
    proc = await sbox.exec_remote(
        [constants.CLAUDE_LAUNCHER, ENV_FILE, ARGS_FILE],
        ExecRemoteStreamingOptions(cwd=cell.environment.workspace, user="root", concurrency=False),
        stream=True,
    )
    try:
        run.exit_code = await _consume(proc, recorder, run.stderr, before)
    finally:
        with anyio.CancelScope(shield=True):
            await stop_claude(sbox)
            with contextlib.suppress(Exception):
                await proc.kill()


def _record(
    run: _Run,
    recorder: ClaudeStreamRecorder,
    outcome: StreamOutcome,
    token: str,
    transcripts: Mapping[str, str],
    omitted: Sequence[str],
    proxy_log: str | None,
) -> dict[str, Any]:
    """The store record: redacted, with the token's hits (locations only)."""
    payload: dict[str, Any] = {
        "session_id": run.session_id,
        "exit_code": run.exit_code,
        "outcome": dataclasses.asdict(outcome),
        "notes": list(recorder.notes),
        "stderr": "".join(run.stderr)[-STDERR_LIMIT:],
        "raw_lines": recorder.raw_lines,
        "transcripts": dict(transcripts),
        "transcripts_omitted": list(omitted),
        "proxy_log": proxy_log,
    }
    texts = {
        f"claude_stream:{key}": value if isinstance(value, str) else json.dumps(value)
        for key, value in payload.items()
        if key != "transcripts"
    }
    texts |= {f"claude_stream:{path}": text for path, text in transcripts.items()}
    hits = payload_secret_hits(texts, token)
    redacted: dict[str, Any] = redact_payload(payload, token)
    redacted["stderr"] = redact(redacted["stderr"], token)
    redacted["secret_hits"] = hits
    return redacted


def usage_metadata(outcome: StreamOutcome, recorder: ClaudeStreamRecorder) -> dict[str, Any]:
    """``METADATA_CLAUDE_USAGE``: how the run's usage was booked, for the report's warnings."""
    return {"outcome": outcome.kind, "basis": recorder.usage_basis, "notes": list(recorder.notes)}


LIMIT_SUBTYPES = frozenset({"error_max_budget_usd", "error_max_turns"})
"""Result subtypes of Claude Code's own caps: the run ends like a limit, and is scored."""


def _plan_limit_reason(outcome: StreamOutcome) -> str:
    return (
        f"Claude subscription plan limit reached ({outcome.limit_type or 'unknown type'}, "
        f"resets {resets_text(outcome.resets_at)})"
    )


def _latch(outcome: StreamOutcome) -> None:
    """Halt the run on a plan limit or a failed login (before anything else can raise)."""
    if outcome.kind == "rate_limited":
        subscription_token.halt(_plan_limit_reason(outcome))
    elif outcome.kind == "auth_error":
        subscription_token.halt("the Claude subscription login failed")


def _raise_for(outcome: StreamOutcome, run: _Run, token: str) -> None:
    if outcome.kind == "ok":
        return
    result = outcome.result or {}
    if outcome.kind == "error" and result.get("subtype") in LIMIT_SUBTYPES:
        return
    message = outcome.message
    if outcome.kind == "rate_limited":
        raise subscription_error(
            "rate_limited",
            f"{_plan_limit_reason(outcome)}: {message}. The run starts no more subscription "
            "samples; rerun it with the same run id after the reset to resume (finished "
            "samples are kept).",
        )
    if outcome.kind == "auth_error":
        raise subscription_error(
            "auth_error",
            f"Claude Code could not log in with the subscription token "
            f"({SUBSCRIPTION_TOKEN_ENV}; renew it with `claude "
            f"setup-token`): {message}",
        )
    stderr = redact("".join(run.stderr), token).strip()[-1000:]
    raise subscription_error(
        outcome.kind,
        f"{message} (exit {run.exit_code})" + (f": {stderr}" if stderr else ""),
    )


def _raise_limits(outcome: StreamOutcome, recorder: ClaudeStreamRecorder, cell: MatrixCell) -> None:
    """After a finished run: Claude Code's own ``--max-budget-usd`` stop as Inspect's cost
    limit, then the cost and token limits on the reconciled totals (the stream's per-message
    output tokens are placeholders, so a live check can trip late or not at all)."""
    result = outcome.result or {}
    if result.get("subtype") == "error_max_budget_usd":
        limit = cell.limits.cost_limit or 0.0
        cost = result.get("total_cost_usd")
        raise LimitExceededError(
            "cost",
            value=float(cost) if isinstance(cost, int | float) else limit,
            limit=limit,
            message=f"Claude Code stopped at its --max-budget-usd cap (${limit:g})",
        )
    recorder.check_limits()


async def run_subscription(
    state: TaskState,
    cell: MatrixCell,
    *,
    run_user: str,
    system_prompt: str | None,
    extra_env: Mapping[str, str] | None,
) -> TaskState:
    """Run Claude Code on the subscription for one sample (see the module docstring)."""
    if halted() is not None:
        raise subscription_token.halted_error("Claude Code")
    token = subscription_token.host_token()
    sbox = sandbox()
    harness = cell.harness
    state.metadata[constants.METADATA_MODE] = await cc.mode_metadata(sbox, cell)
    if harness.skill is not None and cc.effective_skill_invocation(harness) == "slash":
        cc.slash_prefixed(state, harness.skill)
    agent = agent_env(cell, state.store.get(constants.STORE_CANARIES), extra_env)
    missing = sorted(set(agent) - set(shell_env_names(cell)))
    if missing:
        raise RuntimeError(f"env {missing} would not reach the agent's shell (sudo env_keep)")
    worker: Model | None = cc.worker_model(cell.subagent_model) if cell.subagent_model else None
    _, aliases = cc.subagent_routing(harness, cell.subagent_model, worker)
    tools: list[BridgedToolsSpec] = developer_bridge(cell, state)
    prompt, _ = build_user_prompt(state.messages)
    run = _Run(session_id=str(uuid.uuid4()))
    recorder = ClaudeStreamRecorder(cell.model.inspect_model, prompt=prompt)
    start = list(state.messages)
    message_limit: LimitExceededError | None = None

    async with contextlib.AsyncExitStack() as stack:
        bridge_url: str | None = None
        mcp_args: list[str] = []
        allowed: list[str] = []
        if aliases or tools:
            bridge = await stack.enter_async_context(
                sandbox_agent_bridge(
                    AgentState(messages=list(state.messages)),
                    model_aliases=aliases or None,
                    port=constants.SUBSCRIPTION_BRIDGE_PORT,
                    bridged_tools=tools or None,
                )
            )
            bridge_url = f"http://127.0.0.1:{bridge.port}"
            if bridge.mcp_server_configs:
                mcp_args, allowed = resolve_mcp_servers(bridge.mcp_server_configs)
                http = [c for c in bridge.mcp_server_configs if isinstance(c, MCPServerConfigHTTP)]
                await wait_for_mcp_endpoints(http, bridge, sandbox=sbox, required=True)
        env = launch_env(cell, agent, bridge_url)
        args = launch_args(
            cell,
            session_id=run.session_id,
            prompt=prompt,
            system_prompt=system_prompt_text(state, harness, system_prompt),
            mcp_args=mcp_args,
            allowed_tools=allowed,
        )
        try:
            await _launch(
                sbox, cell, recorder, run, env=env, args=args, token=token, before=len(start)
            )
        finally:
            # Nothing in here may raise: the record and the halt latch must survive a
            # limit, a cancellation or an error from the run.
            with anyio.CancelScope(shield=True):
                outcome = recorder.finish()
                _latch(outcome)
                state.output = recorder.output
                state.metadata[constants.METADATA_CLAUDE_USAGE] = usage_metadata(outcome, recorder)
                transcripts: dict[str, str] = {}
                omitted: list[str] = []
                proxy_log: str | None = None
                try:
                    transcripts, omitted = await collect_transcripts(sbox, token)
                except Exception as error:  # noqa: BLE001 - keep the stream record
                    omitted.append(f"transcripts not collected ({type(error).__name__})")
                proxy_log = await _proxy_log(sbox, token)
                state.store.set(
                    constants.STORE_CLAUDE_STREAM,
                    _record(run, recorder, outcome, token, transcripts, omitted, proxy_log),
                )
                message_limit = _set_messages(state, [*start, *recorder.messages])
    _raise_for(outcome, run, token)
    if message_limit is not None:
        raise message_limit
    _raise_limits(outcome, recorder, cell)
    return state


def _set_messages(state: TaskState, messages: list[ChatMessage]) -> LimitExceededError | None:
    """Set the sample's messages; past its message limit, the first ``limit`` of them and
    the limit error (for the caller to raise once the run is recorded)."""
    try:
        state.messages = messages
    except LimitExceededError as error:
        state.messages = messages[: max(int(error.limit), 0)]
        return error
    return None


# ---------------------------------------------------------------- simulated developer

DEVELOPER_ENV_FILE = f"{constants.CLAUDE_RUN_DIR}/developer-env"
DEVELOPER_ARGS_FILE = f"{constants.CLAUDE_RUN_DIR}/developer-args"


def developer_env() -> dict[str, str]:
    """The developer's ``claude -p`` environment: its own home and config in
    ``DEVELOPER_DIR``, Anthropic through the egress proxy, nothing of the agent's."""
    home = constants.DEVELOPER_DIR
    return {
        "HOME": home,
        "PATH": USER_PATH,
        "TMPDIR": home,
        "CLAUDE_CONFIG_DIR": f"{home}/config",
        "HTTPS_PROXY": f"http://127.0.0.1:{constants.PROXY_PORT}",
        "NO_PROXY": "localhost,127.0.0.1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_MAX_RETRIES": "2",
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
        **DISABLE_AUTO_MEMORY_ENV,
    }


def developer_dir_script(create: bool) -> str:
    q = shlex.quote
    home, user = constants.DEVELOPER_DIR, constants.CLAUDE_USER
    lines = [f"rm -rf {q(home)} {q(constants.DEVELOPER_TOKEN_FILE)}"]
    if create:
        lines += [
            f"install -d -m 0700 -o {user} -g {user} {q(home)}",
            f"install -d -m 0700 -o {user} -g {user} {q(home + '/config')}",
        ]
    return "set -eu\n" + "\n".join(lines)


_helper_lock: asyncio.Lock | None = None


def _lock() -> asyncio.Lock:
    """One helper call at a time (they share ``DEVELOPER_DIR`` and its token file)."""
    global _helper_lock
    if _helper_lock is None:
        _helper_lock = asyncio.Lock()
    return _helper_lock


async def install_helper_claude(sbox: SandboxEnvironment, cell: MatrixCell, run_user: str) -> None:
    """Claude Code in an OpenCode cell's environment, only for its ``claude-cli`` helpers
    (the reviewer, the developer) through ``DEVELOPER_LAUNCHER``: the pinned binary,
    ``CLAUDE_USER``, the managed settings and the launcher. The cell has the filtered
    egress rule (``claude_in_sandbox``), so only ``CLAUDE_USER`` reaches Anthropic."""
    if run_user in ("root", "0"):
        raise ConfigError("Claude Code in the environment needs a non-root agent user")
    binary = await ensure_agent_binary_installed(
        claude_code_binary_source(), constants.HELPER_CLAUDE_VERSION, run_user, sbox
    )
    uid, gid = await _agent_ids(sbox, run_user)
    await _root_sh(
        sbox,
        setup_script(
            agent_uid=uid, agent_gid=gid, workspace=cell.environment.workspace, binary=binary
        ),
        "users and directories",
    )
    await install_root_file(sbox, constants.MANAGED_SETTINGS, managed_settings(), "0644")
    await install_root_file(
        sbox,
        constants.DEVELOPER_LAUNCHER,
        render_launcher(binary, constants.DEVELOPER_TOKEN_FILE),
        "0700",
    )


async def developer_call(args: Sequence[str], prompt: str, timeout: int) -> tuple[int, str, str]:
    async with _lock():
        return await _helper_call(args, prompt, timeout)


async def _helper_call(args: Sequence[str], prompt: str, timeout: int) -> tuple[int, str, str]:
    """One ``claude -p`` call (``args`` without the binary) by the sample's own Claude Code,
    as ``CLAUDE_USER``, for ``ask_developer``.

    The developer's notes are in ``prompt``, which goes in on stdin only: never in an
    argument (``ps`` shows those to the agent) or a file outside ``DEVELOPER_DIR``
    (0700, emptied after the call; the agent's uid cannot read it or the process, and
    Claude Code's file tools are denied it and ``/proc``). The token is pushed with
    ``docker cp`` to ``DEVELOPER_TOKEN_FILE``, which the launcher deletes."""
    from agenteval.providers.claude_cli import ClaudeCliError

    sbox = sandbox()
    token = subscription_token.host_token()
    await _root_sh(sbox, developer_dir_script(create=True), "developer directory", 60)
    try:
        env = developer_env()
        await install_root_file(
            sbox, DEVELOPER_ENV_FILE, nul_joined([f"{k}={v}" for k, v in env.items()]), "0600"
        )
        await install_root_file(sbox, DEVELOPER_ARGS_FILE, nul_joined(args), "0600")
        pusher = await subscription_token.docker_pusher(sbox)
        await subscription_token.push_token(sbox, pusher, token, constants.DEVELOPER_TOKEN_FILE)
        try:
            result = await sbox.exec(
                [constants.DEVELOPER_LAUNCHER, DEVELOPER_ENV_FILE, DEVELOPER_ARGS_FILE],
                input=prompt,
                cwd=constants.DEVELOPER_DIR,
                user="root",
                timeout=timeout,
            )
        except TimeoutError:
            raise ClaudeCliError("error", f"claude -p did not answer within {timeout}s") from None
        return result.returncode, result.stdout, result.stderr
    finally:
        with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
            await _root_sh(sbox, developer_dir_script(create=False), "developer cleanup", 60)
